"""数字校验器 —— 防止答案把接近但不同的 SQL 数值说成事实。"""

import re
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from itertools import pairwise
from typing import NamedTuple

from app.modules.analysis.metrics.facts import render_evidence_purpose
from app.modules.reporting.asked_period import (
    without_asked_codes,
    without_asked_periods,
)
from app.modules.reporting.citation_patterns import CITATION_PATTERN

# One reader for answers, SQL cells and document text, so both sides agree:
# - a minus sign counts only when no letter or digit precedes it (2025-03-01 and
#   SKU-123 give positive parts; 同比-3.2 stays negative) and it does not join the
#   two ends of a range (5%-8%, see range_ends); the full-width －, the Unicode −
#   and 负 are minus signs too (同比−5% is a fall), 正负5% is not;
# - 1,234,567 is one number, never 1 / 234 / 567; after a comma that joins no
#   thousands a new number starts (#553: 分别为12,15,18家 reads 12, 15 and 18);
# - a trailing % or unit belongs to the number. The whole Chinese multiplier chain
#   is read (百万亿, never 百万 + 亿); a chain or English word missing from
#   _UNIT_SCALE (千, 兆, 百万亿, millions) is read but never matched, so it fails closed.
#   A chain followed by 克/米/瓦/分 is a measure word (千克, 百分点), not a multiplier.
# - K, M and B are units only when glued to the digits (3M); "5 B 类客户" and
#   "5B类客户" name a customer tier.
_NUMBER_PATTERN = re.compile(
    r"(?:(?<![A-Za-z0-9_])(?P<minus>[-−－]|(?<!正)负[^\S\n]?))?"
    r"(?<![\d.])(?P<digits>\d{1,3}(?:,\d{3})+(?!\d)|\d+)"
    r"(?P<fraction>\.\d+)?"
    r"(?P<percent>%)?"
    r"(?:(?P<letter>[KkMmBb])(?![A-Za-z0-9类级])"
    r"|\s*(?P<unit>[十百千万亿兆]+(?![克米瓦分十百千万亿兆])"
    r"|(?i:thousands?|millions?|billions?)(?![A-Za-z])))?"
)
# "1. " and "（2）" number a list; "30、60、90天" and "1.5万" do not.
LIST_MARK = re.compile(
    r"^\s*(?:[（(]?\d{1,2}[）)]|\d{1,2}[.．](?!\d)"
    r"|\d{1,2}、(?!\s*[\d一二两三四五六七八九十几半]))\s*"
    # "流程包括：1. 提交" : only the first item stands inside a sentence
    r"|(?<=[：:])\s*(?:[（(]1[）)]|1[.．、])\s*(?=[^\s\d一二两三四五六七八九十几半])"
)
_UNIT_SCALE = {
    # 提前-3 (user approved #2029): "5千元" copied from a document is a number.
    "千": Decimal(10) ** 3,
    "万": Decimal(10) ** 4,
    "十万": Decimal(10) ** 5,
    "百万": Decimal(10) ** 6,
    "千万": Decimal(10) ** 7,
    "亿": Decimal(10) ** 8,
    "十亿": Decimal(10) ** 9,
    "百亿": Decimal(10) ** 10,
    "千亿": Decimal(10) ** 11,
    "万亿": Decimal(10) ** 12,
    "K": Decimal(10) ** 3,
    "M": Decimal(10) ** 6,
    "B": Decimal(10) ** 9,
}
_RATIOS = {"%", "‰", "百分点", "成", "倍", "折", "分之"}
_SAME_UNIT = {
    "％": "%",
    "个百分点": "百分点",
    "月份": "月",
    "号": "日",
    "名": "人",
    "位": "人",
    "块钱": "元",
    "人民币": "元",
    "个工作日": "工作日",
    "个小时": "小时",
    "个星期": "周",
    "星期": "周",
    "个季度": "季",
}
_COUNTS = {"人次", *"人名位家户个件台套单笔次项条款种份批张辆箱只间所场轮"}
_COUNT_UNITS = {_SAME_UNIT.get(unit, unit) for unit in _COUNTS}
# Longest first; the guards keep 两成本, 三元素 and 一成不变 from reading as amounts.
_UNIT = (
    r"%|％|‰|个?百分点|成(?!本|不变|为|立|功|员|交|果|长|熟|品)|倍|折(?!扣|旧|中)"
    r"|个工作日|工作日|个月|月份|个?季度|个?小时|个?星期|分钟|周|天|秒"
    r"|年(?!级|轻)|月|日(?!常|益)|号"
    r"|元(?!素|旦)|块钱|人民币|美元|欧元|港元|日元"
    r"|平方米|立方米|公里|千米|千克|公斤|斤|吨|米|克|升"
    r"|人次|单(?!位|价|元|独)|个(?!性|别|体)|次(?!要)|位(?!置|于)|条(?!件)"
    r"|人(?!员|民)|家(?!庭|具|电)|名(?!称|义)|[户件台套笔项款种份批张辆箱只间所场轮]"
)
_UNIT_AFTER = re.compile(rf"[^\S\n]*(周年|个点(?![位检])|{_UNIT})")
# Only here: the wording of an answer may differ from its source, a quote's may not.
# shortcut: 日 is a date in "3月5日" and a length in "5日内", 3季度 the third quarter
# or three of them; told apart by code only once such a mix-up shows up.
_SAME_MEASURE = (
    _SAME_UNIT
    | dict.fromkeys(_COUNTS - {"个"}, "件")
    | {"日": "天", "号": "天", "季度": "季", "周年": "年", "个点": "百分点"}
    | {"公里": "千米", "公斤": "千克"}
)
# "5-8%" and "3至5倍" write the unit of both numbers once.
_RANGE = re.compile(r"[^\S\n]*[-~～–—至到][^\S\n]*(?=\d)")
# A cell has no unit of its own, so its column must name the ratio, by its last word:
# neither 对比组订单数 nor a 占比 of 5 (5%) backs "5成".  No column is known to hold 成.
_RATIO_CELLS = {
    unit: re.compile(rf"(?:{names})[）)]?$", re.IGNORECASE)
    for unit, names in {
        "‰": r"‰|千分[比率点]",
        "倍": r"倍数?|比率|(?:^|[\s_])(?:ratio|multiple)",
        "折": r"折扣?|(?:^|[\s_])discount",
        "百分点": r"百分点|率|占比|比例|提升|下降|变化|增长|[增降涨跌]幅"
        r"|(?:^|[\s_])(?:rate|growth|change)",
    }.items()
}
# N-14 (user chose 5%, #2029): rounding to the shown digits may hide at most
# this much, so 5000万 is not "1亿" and 0.5 is not "1次"; 1.23亿 is "1.2亿".
_MAX_ROUNDING_ERROR = Decimal("0.05")
_PERCENT_COLUMN = re.compile(r"%|百分")
# W2-6: the same rule for machine names, by their last word: growth_rate, not rate_count.
_RATE_COLUMN = re.compile(
    r"率|占比|比例|(?:^|[\s_])(?:rate|ratio|share|pct|percent)$", re.IGNORECASE
)


class _Number(NamedTuple):
    shown: Decimal  # the digits as written, before any unit
    scale: Decimal | None  # None: a unit we cannot vouch for
    percent: bool
    unit: str
    measure: str  # what is counted: "成", "月", "元"; "" when none is written
    start: int = 0  # where it stands in the text


class _Source(NamedTuple):
    value: Decimal
    percent: bool
    measure: str
    column: str  # "" for document text


def _measure(text: str, match: re.Match[str]) -> str:
    """The unit written with a number; words for the same thing share one name."""
    if match["percent"]:
        return "%"
    before = text[max(0, match.start() - 3) : match.start()]
    if before.endswith("分之"):
        return {"百分之": "%", "千分之": "‰"}.get(before, "分之")
    after = _UNIT_AFTER.match(text, match.end())
    return _SAME_MEASURE.get(after[1], after[1]) if after else ""


def _range_measure(text: str, end: int) -> str:
    mark = _RANGE.match(text, end)
    upper = _NUMBER_PATTERN.match(text, mark.end()) if mark else None
    measure = _measure(text, upper) if upper else ""
    return measure if measure in _RATIOS else ""


def _scale(match: re.Match[str]) -> Decimal | None:
    unit = match["unit"] or (match["letter"] or "").upper()
    return _UNIT_SCALE.get(unit) if unit else Decimal(1)


def _written_unit(text: str, match: re.Match[str]) -> str:
    after = _UNIT_AFTER.match(text, match.end())
    if match["percent"] or not after:
        return match["percent"] or ""
    return _SAME_UNIT.get(after[1], after[1])


def _rises(lower: re.Match[str], upper: re.Match[str]) -> bool:
    low, high = _scale(lower), _scale(upper)
    if low is None or high is None:
        return False
    low *= Decimal(lower["digits"].replace(",", "") + (lower["fraction"] or ""))
    high *= Decimal(upper["digits"].replace(",", "") + (upper["fraction"] or ""))
    return low < high


def range_ends(text: str) -> set[int]:
    """#381: where the 8 of "5%-8%" starts; the "-" before it is no minus sign.

    Both ends must name the same unit and rise. Anything else may be a figure and its
    change (3月-5%, 35%-8%), so it keeps its sign.
    """
    ends: set[int] = set()
    for lower, upper in pairwise(_NUMBER_PATTERN.finditer(text)):
        start = upper.start("digits")
        if (
            text[start - 1] not in "-−－"
            or lower["minus"]
            or text.endswith(("负", "−", "－"), 0, lower.start())
        ):
            continue
        between = text[lower.end() : start - 1]
        first, last = _written_unit(text, lower), _written_unit(text, upper)
        if between and not _UNIT_AFTER.fullmatch(between):
            # 9点-18点: a unit that _UNIT does not list
            same = between.isalpha() and text.startswith(between, upper.end())
        elif {first, last} <= {"年", "月", "日"} and (
            first != last
            or first == "月"
            or (first == "年" and len(upper["digits"]) == 4)
        ):
            # 11月-2月, 1月30日-2月3日: a date has no sign; 30日-3日 may count days
            ends.add(start)
            continue
        elif first and last:
            same = first == last
        else:  # 10万-20万元, 5千-1万元
            same = bool(lower["unit"] and upper["unit"])
        if same and _rises(lower, upper):
            ends.add(start)
    return ends


def _measure_fits(number: _Number, source: _Source) -> bool:
    """#287: "5月" does not vouch for "5成", nor "5成" for "5月"."""
    stated, given = number.measure, source.measure
    if stated == given:
        return True
    if stated in _RATIOS:
        if given:
            return False
        if stated == "%":  # written 50％ or 百分之50
            return source.percent
        cells = _RATIO_CELLS.get(stated)
        return cells is not None and cells.search(source.column) is not None
    if given in _RATIOS:
        return False
    # "30个自然日" may be told as 30天, and a number without a unit as anything.
    return not (stated and given) or "个" in (stated, given)


def _read_numbers(text: str) -> list[_Number]:
    numbers: list[_Number] = []
    ends = range_ends(text)
    for match in _NUMBER_PATTERN.finditer(text):
        raw = (
            ("" if match.start("digits") in ends or not match["minus"] else "-")
            + match["digits"].replace(",", "")
            + (match["fraction"] or "")
        )
        try:
            shown = Decimal(raw)
        except InvalidOperation:
            continue
        unit = match["unit"] or (match["letter"] or "").upper()
        measure = _measure(text, match) or _range_measure(text, match.end())
        numbers.append(
            _Number(
                shown,
                _scale(match),
                bool(match["percent"]),
                unit,
                measure,
                match.start(),
            )
        )
    return numbers


def _in_percent_units(value: Decimal, column: str) -> bool:
    """A rate column may hold 0.35 or 35; only the second is already a percent."""
    return bool(
        _PERCENT_COLUMN.search(column)
        or (_RATE_COLUMN.search(column) and abs(value) > 1)
    )


def _source_values(value: object, *, column: str = "") -> list[_Source]:
    """Every number in a cell, row or document text, with what it measures."""
    if isinstance(value, dict):
        return [
            item
            for key, cell in value.items()
            for item in _source_values(cell, column=f"{column} {key}")
        ]
    if isinstance(value, (list, tuple)):
        return [item for cell in value for item in _source_values(cell, column=column)]
    if value is None or isinstance(value, bool):
        return []
    if isinstance(value, (int, float, Decimal)):
        try:
            number = Decimal(str(value))
        except InvalidOperation:
            return []
        return [_Source(number, _in_percent_units(number, column), "", column)]
    return [
        _Source(
            amount,
            number.percent or _in_percent_units(amount, column),
            number.measure,
            column,
        )
        for number in _read_numbers(str(value))
        if number.scale is not None
        for amount in [number.shown * number.scale]
    ]


def _row_values(evidence: dict) -> list[_Source]:
    """Align list rows with column names, so a % column marks its cells as percents."""
    columns = evidence.get("columns") or []
    values: list[_Source] = []
    for row in evidence.get("rows", []) or []:
        if isinstance(row, (list, tuple)) and columns:
            for index, cell in enumerate(row):
                name = str(columns[index]) if index < len(columns) else ""
                values.extend(_source_values(cell, column=name))
        else:
            values.extend(_source_values(row))
    return values


def _candidates(number: _Number, source_values: list[_Source]) -> list[Decimal]:
    """The source values of the same kind, in percent where the number is one."""
    candidates: list[Decimal] = []
    for source in source_values:
        value = source.value
        if not number.percent:
            if _measure_fits(number, source):
                candidates.append(value)
            continue
        if source.measure not in ("", "%"):
            continue  # 0.5小时 is no 50%, and 1月 no 100%
        # A value in percent units is shown as it is and a ratio (0.5) as 50%, never
        # as 0.5%. Anything else is a count or an amount: 50 orders are not 50%.
        if source.percent:
            candidates.append(value)
        elif not source.measure and abs(value) <= 1:
            candidates.append(value * 100)
    return candidates


def _display_matches_source(
    number: _Number,
    source_values: list[_Source],
) -> bool:
    """Exact values or the rounding implied by the displayed digits and unit."""
    exponent = number.shown.as_tuple().exponent
    if number.scale is None or not isinstance(exponent, int):
        return False
    precision = Decimal(1).scaleb(exponent)
    for candidate in _candidates(number, source_values):
        in_display_units = candidate / number.scale
        if in_display_units == number.shown:
            return True
        try:
            if in_display_units.quantize(
                precision, rounding=ROUND_HALF_UP
            ) == number.shown and (
                abs(number.shown - in_display_units)
                <= abs(in_display_units) * _MAX_ROUNDING_ERROR
                # 0.0% for 0.04%: a zero written with decimals is off by at
                # most half its last digit; relative error would be 100%.
                or (number.shown == 0 and exponent < 0)
            ):
                return True
        except InvalidOperation:
            continue
    return False


def _without_trusted_evidence_labels(answer: str, data_result: dict | None) -> str:
    """Exclude only deterministic query labels, never their returned values."""
    sanitized = answer
    for evidence in (data_result or {}).get("evidence", []):
        if not isinstance(evidence, dict):
            continue
        purpose = render_evidence_purpose(evidence.get("purpose"))
        sanitized = sanitized.replace(
            f"数据查询（{purpose}）",
            "数据查询（已授权经营数据）",
        )
    return sanitized


def digits_backed_by(text: str, sources: list[str]) -> bool:
    """``numbers_backed_by`` for the numbers written in digits alone."""
    values = [value for source in sources for value in _source_values(source)]
    return all(
        _display_matches_source(number, values)
        for number in _read_numbers(CITATION_PATTERN.sub("", text))
    )


def numbers_backed_by(text: str, sources: list[str]) -> bool:
    """Whether every number in the text appears in one of the source texts."""
    values = [value for source in sources for value in _source_values(source)]
    return digits_backed_by(text, sources) and not _unbacked_figures(
        CITATION_PATTERN.sub("", text), values, sources, []
    )


def _unbacked_figures(
    text: str, values: list[_Source], documents: list[str], evidences: list[dict]
) -> list[str]:
    # chinese_figures builds on this module
    from app.modules.reporting.chinese_figures import unbacked_figures

    return unbacked_figures(text, values, documents, evidences)


def validate_numbers(
    answer: str,
    data_result: dict | None,
    *,
    knowledge_evidences: list[dict] | None = None,
    asked: str = "",
) -> tuple[bool, list[str]]:
    """Validate values against controlled SQL rows or cited retrieved text.

    ``asked`` is what the user typed, never the Planner's version of it.  An answer
    that fails is checked once more without the periods and codes it names
    (``asked_period``).
    """
    text = CITATION_PATTERN.sub(
        "",
        _without_trusted_evidence_labels(answer, data_result),
    )
    documents = [
        str(evidence.get("content") or "")
        for evidence in knowledge_evidences or []
        if isinstance(evidence, dict)
    ]
    checked = _check_numbers(text, data_result, documents)
    if checked[0] or not asked:
        return checked
    text, documents = without_asked_periods(
        without_asked_codes(text, asked, data_result),
        asked,
        data_result,
        documents,
        knowledge_evidences=knowledge_evidences,
    )
    return _check_numbers(text, data_result, documents)


def _check_numbers(
    text: str, data_result: dict | None, documents: list[str]
) -> tuple[bool, list[str]]:
    # M7: "1." and "（2）" number a list; they are no figures to find a source for.
    # Blanked, not removed, so positions (states_fall) stay where they were.
    text = "\n".join(
        LIST_MARK.sub(lambda mark: " " * len(mark[0]), line)
        for line in text.split("\n")
    )
    answer_numbers = _read_numbers(text)
    evidences = [
        evidence
        for evidence in (data_result or {}).get("evidence", [])
        if isinstance(evidence, dict)
    ]
    source_values = [value for evidence in evidences for value in _row_values(evidence)]
    document_values = [
        value for document in documents for value in _source_values(document)
    ]
    source_values.extend(document_values)
    if answer_numbers and not source_values:
        return False, ["数据源中没有数值，无法校验答案中的数字"]

    # chinese_figures builds on this module
    from app.modules.reporting.chinese_figures import (
        states_fall,
        told_as_falls,
        without_rises,
    )

    falls = without_rises(source_values, evidences)
    falls += told_as_falls(source_values, evidences)
    mismatches = [
        f"答案提及 {number.shown}{'%' if number.percent else ''}"
        f"{number.unit}"
        "，但数据源中未找到精确或同精度舍入匹配值"
        for number in answer_numbers
        if not _display_matches_source(
            number,
            # A data column may already be in 千元, so 千 only matches text
            # quoted from documents (提前-3).
            document_values
            if number.unit == "千"
            # #436: the source of 下降31.2% is -31.2, not a rise of 31.2
            else falls
            if states_fall(text, number.start)
            else source_values,
        )
    ]
    mismatches += [
        f"答案提及 {figure}，但数据源中未找到相符的数值"
        for figure in _unbacked_figures(text, source_values, documents, evidences)
    ]
    return not mismatches, mismatches
