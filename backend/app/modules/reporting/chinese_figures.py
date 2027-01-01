"""#380: amounts written in Chinese numerals (约三成客户) need a source like any other.

An extra check behind ``numeric_validation``: it reads its own sources and never adds
to the values that digits may match, so it can only refuse more.
"""

import re
from collections import Counter, defaultdict
from collections.abc import Iterable
from decimal import Decimal
from typing import NamedTuple

from app.modules.reporting.numeric_validation import (
    _COUNTS,
    _MAX_ROUNDING_ERROR,
    _RATE_COLUMN,
    _RATIOS,
    _SAME_MEASURE,
    LIST_MARK,
    _candidates,
    _Number,
    _Source,
)
from app.modules.reporting.placeholders import (
    _PLAIN_NUMBER,
    _chinese_value,
    read_quantities,
)

# #408: an answer may count these off by itself (两个区域, 连续三个月). When no source
# gives the number, code must find as many things in the answer or the query results.
_SELF_COUNTED = {_SAME_MEASURE.get(unit, unit) for unit in _COUNTS} | {
    *("年", "季", "月", "个月")
}
_SELF_COUNTED_MAX = 12
_LENGTHS = {"年", "季", "月", "个月", "周", "天", "工作日", "小时", "分钟", "秒"}
# 近两周, 未来三十天: the period looked at
_WINDOW = re.compile(r"(?:[近前后每这]|过去|未来)$")
# 前三家客户 names a selection; 目前三家客户 counts
_TOP = re.compile(r"(?<![目此之以先提当日天月年])前$")
_CLAUSE = re.compile(r"[，。；：！？;:!?\n]|,(?!\d)")
# not 与去年相比, 华东和去年同期比
_AND = re.compile(r"(?<=.)[和与及](?!.*(?:比|同期)).{1,16}$")
# Lists and names are looked for this far from a count, so a long text stays fast.
_NEAR = 2000
_NEAR_WORDS = 40  # 增长 and what governs it stand right before a figure
# 三个区域（A、B、C）, 两个区域均下滑，分别是 A 和 B
_NAMELY = re.compile(r"[：:（(]|分别|依次|包括|即|是|为")
_ITEM_LINE = re.compile(r" ?(?:[-*•]|[（(]?\d{1,2}[.．、）)])")
_ITEM_WORD = re.compile(
    r"[一二三四五六七八九十]是|[第其][一二三四五六七八九十](?=[，,、：:是])"
    r"|[（(]\d{1,2}[）)]|[①-⑫]"
)
_MONTHS = re.compile(r"(\d{1,2})\s*月?份?\s*[-~～–—至到]\s*(\d{1,2})\s*月")
_ROUGHLY = re.compile(r"(?:约|近|接近|大概|平均)$")
_AT_MOST = re.compile(r"(?:不到|不足|不超过|低于|少于|小于|至多|最多)$")
_AT_LEAST = re.compile(r"(?:超过?|逾|高于|多于|大于|突破|至少)$")
# #412: 增长约三成, 降幅达三成 say which way it went; 下降到三成 and 增减三成 do not
_STATED = r"(?:[*\s率了为逾]|幅度?|达到?|大?约|将?近|接近|超过?|不到|不足|至少)*$"
_RISES = re.compile(r"(?:增[长加]?|上升|上涨|提[升高]|[涨升])" + _STATED)
_FALLS = re.compile(
    r"(?:下[降滑跌]|(?<![增加])减少?|(?<![升下])降低?|(?<![涨下])跌|回落|缩减)"
    + _STATED
)
# 亏损增加三成 may stand for -31%, and 并未增长三成 denies it; the word must govern
# the rise or fall itself: 成本下降但收入增长三成 is a rise.
_NO_DIRECTION = re.compile(
    r"(?:亏损额?|[降跌减]幅|缺口|逆差|[不未非]|没有?)"
    r"(?:[*\s能有是曾再]|实现|出现|同比|环比|进一步|继续"
    r"|[较比][上去前同年月季周期度一个]{1,6})*$"
)
# A plus in these columns is a rise; in 降幅, 环比差额 or 变化幅度 it may be a fall.
_CHANGE_COLUMN = re.compile(
    r"环比|同比|变化|变动|增长|[增涨]幅|(?:^|[\s_])(?:growth|change|mom|yoy)(?:$|[\s_])",
    re.IGNORECASE,
)
_UNSIGNED_COLUMN = re.compile(
    r"[降跌减亏负缺差]|流失|幅度|绝对|上[期月年季周]|去年"
    r"|prev|last|abs|decline|decrease|drop|loss",
    re.IGNORECASE,
)
_BARE_CELL = re.compile(r"[-+]?[\d.,]+%?")
_DIGITS = "一二三四五六七八九"
_LEEWAY = Decimal("1.5")


class _Figure(NamedTuple):
    text: str
    measure: str
    value: Decimal | None  # None: 几十万 has none, so it must be copied as written
    low: Decimal
    high: Decimal
    # Where a count the answer may have made itself stands in the text.
    counted: tuple[int, int] | None = None
    rises: bool = False  # a fall in the source is no source for it
    falls: bool = False  # nor a rise for this


def _amount(words: str) -> tuple[Decimal, str] | None:
    """Its value and unit; every share in percent."""
    if words == "一半":
        return Decimal(50), "%"
    if words in ("翻倍", "翻番"):
        return Decimal(1), "倍"
    whole, _, part = words.partition("分之")
    if part:
        whole = f"一{whole}" if whole[0] in "百千万" else whole
        divisor = _chinese_value(whole)
        # 九零亿 is no number: the reader makes it 0
        return (_chinese_value(part) * 100 / divisor, "%") if divisor else None
    found = read_quantities(words)
    if len(found) != 1 or found[0].value is None:
        return None
    value, unit = abs(found[0].value), found[0].unit
    if unit == "折" and value >= 10:  # 八五折
        value /= 10
    return value, "年" if unit == "年数" else _SAME_MEASURE.get(unit, unit)


def _states(direction: re.Pattern[str], before: str) -> bool:
    """Whether the words right before a figure say it rose, or fell."""
    near = before[-_NEAR_WORDS:]
    said = direction.search(near)
    return said is not None and not _NO_DIRECTION.search(near[: said.start()])


def states_fall(text: str, start: int) -> bool:
    """Whether the figure at ``start`` is told as a fall: 下降31.2%, not 下降-31.2%."""
    before = text[max(0, start - _NEAR_WORDS) : start]
    return text[start] not in "-−－负" and _states(_FALLS, before)


def _signed_columns(evidences: list[dict]) -> set[str]:
    """The columns where a plus is a rise and a minus a fall."""
    results = [_cells_by_column(evidence) for evidence in evidences]
    # A cell that reads 下降31% gives a plus too, so such a column shows no direction.
    return {
        column
        for result in results
        for column in result
        if _CHANGE_COLUMN.search(column) and not _UNSIGNED_COLUMN.search(column)
    } - {
        column
        for result in results
        for column, column_cells in result.items()
        if not all(_BARE_CELL.fullmatch(cell.strip()) for cell in column_cells)
    }


def without_rises(sources: list[_Source], evidences: list[dict]) -> list[_Source]:
    """What may back a fall: no plus from a column where a plus is a rise."""
    signed = _signed_columns(evidences)
    return [
        item for item in sources if item.value <= 0 or item.column.strip() not in signed
    ]


def told_as_falls(sources: list[_Source], evidences: list[dict]) -> list[_Source]:
    """The falls of such columns as words tell them: -31.2 is 下降31.2."""
    signed = _signed_columns(evidences)
    return [
        item._replace(value=-item.value)
        for item in sources
        if item.value < 0 and item.column.strip() in signed
    ]


def _figures(text: str) -> list[_Figure]:
    figures: list[_Figure] = []
    for item in read_quantities(text):
        words = item.text
        # numeric_validation reads digits; 几家, 半天 and 百分之几 give no amount.
        if re.search(r"[\da-z]|^几(?![十百千万亿])|^半|分之\.*$", words):
            continue
        # 三四成 is no 34; 三百多家, 两年半 and 三成五 lie between two round numbers.
        pair = words[:2].replace("两", "二") in _DIGITS
        bare = re.sub(r"[多余半]|(?<=[成折]).$", "", words)
        exact = _amount(words)
        amount = _amount(words[0] + words[2:]) if pair else exact or _amount(bare)
        if amount is None:
            figures.append(_Figure(words, "", None, Decimal(0), Decimal(0)))
            continue
        value, measure = amount
        before = text[: item.start].rstrip()
        after = text[item.end :].lstrip()
        if measure not in _RATIOS and (
            value == 1
            or (value == 2 and words[0] == "二")  # 二次确认, 二元结构
            or words == "三元"  # 三元材料
            or (measure in _LENGTHS and _WINDOW.search(before))
        ):
            continue
        small = measure in _SELF_COUNTED and value <= _SELF_COUNTED_MAX
        if small and (
            # 三月 and 三季度 are names, 连续三月 counts
            (measure in ("月", "季") and "个" not in words and before[-2:] != "连续")
            or (measure not in _LENGTHS and _TOP.search(before))
            or after.startswith(("小数", "一体"))  # 两位小数, 三位一体
        ):
            continue
        counted = None
        if small or (measure in _LENGTHS and before.endswith("连续")):
            counted = (item.start, item.end)
        if pair:
            figures.append(_Figure(words, "", None, value, value, counted))
            continue
        low = high = value
        exponent = value.normalize().as_tuple().exponent
        step = Decimal(1).scaleb(int(exponent))  # 三百 speaks in hundreds
        if exact is None:
            high += step
        elif _AT_MOST.search(before) or after.startswith(("以下", "以内")):
            low /= _LEEWAY
        elif _AT_LEAST.search(before) or after.startswith("以上"):
            high *= _LEEWAY
        elif measure not in _LENGTHS or _ROUGHLY.search(before):
            # 三成 is said of 27% to 33%; elsewhere N-14's 5% holds.
            error = Decimal(3) if "成" in words else value * _MAX_ROUNDING_ERROR
            if "成" not in words and not re.match("[^百千]+分之", words):
                error = min(error, step / 2)
            low, high = value - error, value + error
        rises, falls = (
            words[0] not in "负-−－" and _states(direction, before)
            for direction in (_RISES, _FALLS)
        )
        figures.append(_Figure(words, measure, value, low, high, counted, rises, falls))
    return figures


def _listed(clause: str) -> int:
    """How many things "A、B和C" names; a 和 before the first 、 joins something else."""
    last = clause.strip().rpartition("、")[2]
    return clause.count("、") + 1 + bool(_AND.search(last))


def _item_lines(lines: Iterable[str]) -> int:
    """The list items that follow at once; indented lines belong to an item."""
    count = 0
    for line in lines:
        if _ITEM_LINE.match(line):
            count += 1
        elif line[:1].strip():
            break
    return count


def _counts_in_text(text: str, start: int, end: int) -> set[int]:
    """How many things the answer lists right beside the count at start:end."""
    # 华东（-5%）、华北（-3%）两个区域
    before = re.sub(r"（[^（）]*）|\([^()]*\)", "", text[:start])
    after = text[end:]
    line = after.partition("\n")[0]
    clauses = _CLAUSE.split(before)
    # 这两个区域 may refer to anything said before in the paragraph.
    refers = re.search(r"(?:这|上述|以上)$", clauses[-1])
    if refers:
        clauses = _CLAUSE.split(before.rpartition("\n")[2])
    counts = {_listed(clause) for clause in clauses[None if refers else -1 :]}
    for mark in _NAMELY.finditer(line[:30]):
        if "因" not in line[: mark.start()]:  # 三家客户流失的原因是 A、B 和 C
            counts.add(_listed(re.split(r"[，。；）);\n]", line[mark.end() :])[0]))
    counts.add(len(_ITEM_WORD.findall(line)))
    counts.add(_item_lines(after.split("\n")[1:]))
    if refers:
        counts.add(_item_lines(reversed(before.split("\n")[:-1])))
    sentence = re.split(r"[。；\n]", before)[-1] + re.split(r"[。；\n]", after)[0]
    if re.match(r"[^，。；\n]{0,8}?月", text[end - 1 :]):  # 三个月, 三个完整月份
        counts |= {
            (int(last) - int(first)) % 12 + 1
            for first, last in _MONTHS.findall(sentence)
        }
    return counts


def _cells_by_column(evidence: dict) -> dict[str, list[str]]:
    columns = evidence.get("columns") or []
    found: dict[str, list[str]] = defaultdict(list)
    for row in evidence.get("rows") or []:
        if not isinstance(row, (dict, list, tuple)):
            row = [row]
        for key, cell in row.items() if isinstance(row, dict) else enumerate(row):
            if isinstance(key, int) and key < len(columns):
                key = columns[key]
            if cell is not None and str(cell).strip():
                found[str(key)].append(str(cell))
    return found


def _counts_in_results(results: list[dict[str, list[str]]], paragraph: str) -> set[int]:
    """How many rows, names or changes of one sign the query results hold."""
    counts: set[int] = set()
    names_by_column: dict[str, set[str]] = defaultdict(set)
    for result in results:
        for column, cells in result.items():
            names = [cell for cell in cells if not _PLAIN_NUMBER.fullmatch(cell)]
            names_by_column[column].update(names)
            counts.update(Counter(names).values())
            falls = sum(cell.startswith("-") for cell in cells)
            counts |= {falls, len(cells) - falls}
    for names in names_by_column.values():
        counts |= {len(names), sum(name in paragraph for name in names)}
    return counts


def _in_percent(source: _Source) -> _Source:
    scale = {"成": Decimal(10), "‰": Decimal("0.1")}.get(source.measure)
    if scale is None:
        return source
    return source._replace(value=source.value * scale, percent=True, measure="%")


def _kind(measure: str) -> str:
    return "件" if measure in ("个", "类") else measure


def _stated_counts(texts: Iterable[str]) -> list[tuple[Decimal, str]]:
    """The amounts these texts give; "3." before a list item, 2025-03 and SUP-003
    count nothing, though the check for digits reads a 3 in each."""
    return [
        (abs(item.value), "" if unit[:1] == "?" else _kind(unit))
        for given in texts
        for line in given.split("\n")
        for item in read_quantities(LIST_MARK.sub("", line))
        if item.value is not None
        for unit in [
            "年" if item.unit == "年数" else _SAME_MEASURE.get(item.unit, item.unit)
        ]
    ]


def unbacked_figures(
    text: str,
    sources: Iterable[_Source],
    documents: list[str],
    evidences: list[dict],
) -> list[str]:
    """The amounts in Chinese numerals that no source gives, as they are written."""
    figures = _figures(text)
    if not figures:
        return []
    source_texts = [*documents, *(str(item.get("rows") or "") for item in evidences)]
    copied = {item.text for given in source_texts for item in read_quantities(given)}
    values = [_in_percent(source) for source in sources] + [
        _Source(item.value, item.measure == "%", item.measure, "")
        for given in source_texts
        for item in _figures(given)
        # 五个部门 is read below: here it would vouch for 五天.
        if item.value is not None and not item.counted
    ]
    results = [_cells_by_column(evidence) for evidence in evidences]
    rows = {len(evidences), *(len(item.get("rows") or []) for item in evidences)}
    cells = [
        cell
        for result in results
        for column, column_cells in result.items()
        if not _RATE_COLUMN.search(column)
        for cell in column_cells
    ]
    stated = _stated_counts([*documents, *cells])
    no_rises = without_rises(values, evidences)

    def counted(figure: _Figure, start: int, end: int) -> bool:
        before, after = text[max(0, start - _NEAR) : start], text[end : end + _NEAR]
        near = before + text[start:end] + after
        paragraph = before.rpartition("\n")[2] + after.partition("\n")[0]
        found = {
            *(n for n, kind in stated if kind in ("", _kind(figure.measure))),
            *rows,
            *_counts_in_text(near, len(before), len(before) + end - start),
            *_counts_in_results(results, paragraph),
        }
        return any(figure.low <= n <= figure.high for n in found)

    def backed(figure: _Figure) -> bool:
        if figure.value is None or figure.text in copied:
            return figure.text in copied
        if figure.counted:
            return counted(figure, *figure.counted)
        percent = figure.measure == "%"
        number = _Number(figure.value, Decimal(1), percent, "", figure.measure)
        given = no_rises if figure.falls else values
        candidates = _candidates(number, given)
        if figure.measure == "倍":  # 增长两倍 is 200%
            candidates += [item.value / 100 for item in given if item.percent]
        # 下降三成 may stand for -31%, 增长三成 may not
        return any(
            figure.low <= (value if figure.rises else abs(value)) <= figure.high
            for value in candidates
        )

    def name(figure: _Figure) -> str:
        """三家客户: said again, it need not list the three again."""
        end = figure.counted[1] if figure.counted else len(text)
        return figure.text + text[end:].lstrip()[:2]

    missing = [figure for figure in figures if not backed(figure)]
    known = {name(item) for item in figures if item.counted and item not in missing}
    return [
        figure.text
        for figure in missing
        if not (figure.counted and name(figure) in known)
    ]
