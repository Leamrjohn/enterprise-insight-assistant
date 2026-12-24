"""W2-4: a model points at a business figure and code writes it.

``{{fact-1.2}}`` is the second cell of the first confirmed fact.  Any other number a
model writes must be copied, unit included, from the passage it quotes.  This is an
extra check: whatever passes here still has to pass ``numeric_validation``.
"""

import re
from collections.abc import Sequence
from decimal import Decimal
from functools import lru_cache
from typing import NamedTuple

from app.modules.analysis.metrics.facts import (
    _metric_ref,
    build_data_evidence,
    column_labels,
    evidence_title,
    stated_rows,
)
from app.modules.analysis.metrics.metric_catalog import named_unit
from app.modules.reporting.citation_patterns import has_citation
from app.modules.reporting.numeric_validation import (
    _UNIT_SCALE,
)
from app.modules.runtime.context_budget import DERIVED_FACT_PREFIX

PLACEHOLDER = re.compile(r"\{\{\s*([a-z]+-\d+\.\d+)\s*\}\}")
_PLAIN_NUMBER = re.compile(r"-?(?:0|[1-9]\d*)(?:\.\d+)?")
# "1. " and "（2）" number a list; "30、60、90天" and "1.5万" do not.
LIST_MARK = re.compile(
    r"^\s*(?:[（(]?\d{1,2}[）)]|\d{1,2}[.．](?!\d)"
    r"|\d{1,2}、(?!\s*[\d一二两三四五六七八九十几半]))\s*"
    # "流程包括：1. 提交" : only the first item stands inside a sentence
    r"|(?<=[：:])\s*(?:[（(]1[）)]|1[.．、])\s*(?=[^\s\d一二两三四五六七八九十几半])"
)
# "百分点" is no percentage: 3 of them are not 3%.
_PERCENT_NAME = re.compile(r"^(?!.*百分点).*(?:%|百分比|百分率|百分数)", re.DOTALL)

_RATIOS = {"%", "‰", "百分点", "成", "倍", "折"}
_CALENDAR = {"年", "月", "日", "季度"}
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
# Names of a rank or an edition rather than an amount, so only digits need them.
_DIGIT_UNIT = rf"{_UNIT}|[级类期版层档页章节岁]"
# What may follow a number that has no unit at all.
_NO_UNIT = (
    "的了和与及或至到且并但而则是为占在于较比由从对将已每高低增减上下左右内外以起不等"
)
_CN = (
    r"[一二两三四五六七八九十][零〇一二两三四五六七八九十百千万亿]{0,14}"
    r"(?:点[零〇一二三四五六七八九]{1,8}[万亿]?)?"
)
_READER = re.compile(
    # CUST-0280, Q3, v2.0, 3.2.1: a name, which must be copied as it is
    r"(?P<name>(?<![A-Za-z0-9])(?=[A-Za-z][A-Za-z_.-]*\d)[A-Za-z][A-Za-z0-9]*(?:[-_.][A-Za-z0-9]+)*"
    r"|(?<![\d.,])\d+(?:\.\d+){2,}(?![\d.]))"
    r"|(?<!\d)(?P<date>\d{4}([-/])(?:1[0-2]|0?[1-9])"
    r"(?:\3(?:3[01]|[12]\d|0?[1-9]))?)(?![\d/-])"
    # amounts that have no exact value
    rf"|(?P<words>一半|翻番|翻倍|(?:{_CN}|\d+|[百千万])分之(?:{_CN}|零点{_CN}|[\d.]+)?"
    rf"|(?:[几数上][十百千万亿]{{1,6}}|[百千](?![克米])[十百千万亿]{{0,6}}|{_CN}[几多余]|[十百千万]{{0,6}}[几半]|{_CN}半)"
    rf"[多余]?(?:{_UNIT}))"
    r"|(?:(?<![A-Za-z0-9_])(?P<minus>[-−－])|(?P<fu>负\s?))?(?:"
    r"(?<![\d.,])(?P<digits>\d{1,3}(?:,\d{3})+(?!\d)|\d+)(?P<fraction>\.\d+)?"
    r"(?:(?P<letter>[KkMmBb])(?![A-Za-z0-9类级])"
    r"|\s?(?:个(?=[万亿]))?(?P<chain>[十百千万亿兆]+(?![克米瓦分十百千万亿兆])))?"
    rf"(?P<more>\s?[多余])?(?:\s?(?P<unit>{_DIGIT_UNIT})|(?=(?P<other>[A-Za-z]+|[\u4e00-\u9fff])))?"
    rf"|(?P<cn>{_CN})(?P<cnmore>[多余])?(?P<cnunit>{_UNIT})"
    # 两年半, 3个多月, 三成五
    r")(?P<tail>(?<=[成折])[一二三四五六七八九\d]|半|多(?![个种项家])|余(?![额下款]))?"
)
_PERCENT_WORDS = re.compile(
    rf"([百千])分之({_CN}|零点[零〇一二三四五六七八九]+|[\d.]+)"
)
_ANY = re.compile(r"几[个种项类]")
# What may not stand before a figure code fills in.
_ALTERS = tuple("负−－–-第零〇一二两三四五六七八九十百千万亿几数半点") + (
    "分之",
    "零下",
)
_CN_DIGITS = {c: i for i, c in enumerate("零一二三四五六七八九")} | {"〇": 0, "两": 2}
_CN_UNITS = {"十": 10, "百": 100, "千": 1000}


class Quantity(NamedTuple):
    value: Decimal | None  # None: it must be copied word for word
    unit: str  # "" when none is written, "?x" when it is not one we know
    text: str
    start: int
    number_end: int
    end: int


class Figures(NamedTuple):
    """What a model may point at, and the texts that stand beside it."""

    values: dict[str, str]  # "fact-1.2" -> "1280000" or "35%"
    # fact id -> its sentence with each placeholder behind the figure
    shown: dict[str, str]
    # fact id -> its cells that are no numbers, or the sentence code computed
    texts: dict[str, list[str]]

    def of(self, fact_ids: list[str]) -> "Figures":
        """Only what belongs to these facts."""
        cells = {key for key in self.values if key.rpartition(".")[0] in fact_ids}
        return Figures(
            {key: value for key, value in self.values.items() if key in cells},
            {key: text for key, text in self.shown.items() if key in fact_ids},
            {key: texts for key, texts in self.texts.items() if key in fact_ids},
        )


def _chinese_value(text: str) -> Decimal:
    whole, _, fraction = text.partition("点")
    if fraction[-1:] in ("万", "亿"):
        scale = 10**4 if fraction[-1] == "万" else 10**8
        return _chinese_value(text[:-1]) * scale
    if not any(char in "十百千万亿" for char in whole):
        value = int("".join(str(_CN_DIGITS[char]) for char in whole))
    else:
        value = section = digit = 0
        for char in whole:
            if char in _CN_DIGITS:
                digit = _CN_DIGITS[char]
            elif char in _CN_UNITS:
                section += (digit or 1) * _CN_UNITS[char]
                digit = 0
            else:
                section += digit
                digit = 0
                if char == "亿":
                    value = (value + section) * 10**8
                else:
                    value += section * 10**4
                section = 0
        value += section + digit
    digits = "".join(str(_CN_DIGITS[char]) for char in fraction)
    return Decimal(f"{value}.{digits or 0}")


@lru_cache(maxsize=512)
def read_quantities(text: str) -> tuple[Quantity, ...]:
    """Every number in the text with its unit; Chinese numerals only with a unit."""
    found: list[Quantity] = []

    def add(
        value: Decimal | None, unit: str, start: int, number_end: int, end: int
    ) -> None:
        unit = _SAME_UNIT.get(unit, unit)
        if unit == "成" and value is not None:
            value, unit = value * 10, "%"
        if unit == "年" and value is not None and not 1900 <= value < 2200:
            unit = "年数"  # a length of time, not a year
        found.append(
            Quantity(
                value,
                unit,
                re.sub(r"\s", "", text[start:end]).lower(),
                start,
                number_end,
                end,
            )
        )

    for match in _READER.finditer(text):
        start, end = match.span()
        before = text[:start].rstrip()[-1:]
        if match["name"]:
            add(None, "", start, end, end)
        elif match["date"]:
            parts = re.split("[-/]", match["date"])
            for part, unit in zip(parts, ("年", "月", "日")):
                add(Decimal(part), unit, start, end, end)
        elif match["words"]:
            percent = _PERCENT_WORDS.fullmatch(match["words"])
            if percent is None:
                if not _ANY.fullmatch(match["words"]):  # 几种情况 says no amount
                    add(None, "", start, end, end)
                continue
            number = percent[2]
            value = (
                Decimal(number)
                if re.fullmatch(r"\d+(?:\.\d+)?", number)
                else _chinese_value(number)
                if number[0] not in "0123456789."
                else None
            )
            add(value, "%" if percent[1] == "百" else "‰", start, end, end)
        elif match["cn"]:
            unit = match["cnunit"]
            # 第三条, 统一, 唯一: names an order, not an amount (left to the reader).
            if before in tuple("第统唯"):
                continue
            # 一个, 一家 read like an article; 一周 and 一年 say how long.
            if match["cn"] == "一" and unit in _COUNTS:
                continue
            value = (
                None
                if match["cnmore"] or match["tail"]
                else _chinese_value(match["cn"])
            )
            if value is not None and match["fu"]:
                value = -value
            add(value, unit, start, match.end("cn"), end)
        else:
            value = Decimal(
                match["digits"].replace(",", "") + (match["fraction"] or "")
            )
            chain = match["chain"] or (match["letter"] or "").upper()
            scale = _UNIT_SCALE.get(chain) if chain else Decimal(1)
            if scale is None or match["more"] or match["tail"]:
                value = None
            else:
                value *= scale
                if match["minus"] or match["fu"]:
                    value = -value
            number_end = max(
                match.end(group) for group in ("digits", "fraction", "letter", "chain")
            )
            unit = match["unit"] or ""
            other = match["other"] or ""
            if other and other not in _NO_UNIT:
                unit = f"?{other.lower()}"
                end = match.end("other")
            unit = _SAME_UNIT.get(unit, unit)
            add(value, f"第{unit}" if before == "第" else unit, start, number_end, end)
    return tuple(found)


def _vouches(source: Quantity, stated: Quantity) -> bool:
    if stated.value is None or source.value is None:
        return source.text == stated.text
    if source.value != stated.value:
        return False
    have, want = source.unit, stated.unit
    if have == want:
        return True
    if have in _RATIOS or want in _RATIOS or "第" in (have[:1], want[:1]):
        return False
    if want in _CALENDAR or have in _CALENDAR:
        # "年份 | 2025" may stand for 2025年; a bare 5 is not the fifth month.
        return want == "年" and not have
    if not have or not want:
        return True
    return "个" in (have, want) and {have, want} <= _COUNT_UNITS


def fold(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def quoted(content: str, quotes: list[str]) -> list[Quantity]:
    """The numbers of a passage that stand whole inside one of the quotes.

    Read from the passage, not the quote: "28万元" cut out of "128万元" is no source.
    """
    content = fold(content)
    spans = [
        (match.start(), match.end())
        for quote in map(fold, quotes)
        if quote
        for match in re.finditer(re.escape(quote), content)
    ]
    return [
        item
        for item in read_quantities(content)
        if any(start <= item.start and item.end <= end for start, end in spans)
    ]


def fact_figures(data_result: dict) -> Figures:
    """The cells of the confirmed facts, under the ids ``build_confirmed_facts`` gives.

    Only cells: a column's name is the model's own wording, so a number in it backs
    nothing.
    """
    figures = Figures({}, {}, {})
    number = derived_number = 0
    for evidence, rows, _cut, derived in stated_rows(build_data_evidence(data_result)):
        labels = column_labels(evidence.columns, _metric_ref(evidence))
        assessment = evidence.metric_assessment
        whole = [row for row in evidence.rows if len(row) == len(evidence.columns)]
        for row in whole[: len(rows)]:
            number += 1
            fact_id = f"fact-{number}"
            figures.texts[fact_id] = []
            fields = []
            for index, cell in enumerate(row):
                shown = str(cell)
                if cell is None:
                    fields.append(f"{labels[index]}未返回")
                    continue
                if _PLAIN_NUMBER.fullmatch(shown):
                    # Never converted: x / y and x * 100 / y both make a "rate".
                    if _PERCENT_NAME.search(evidence.columns[index]):
                        shown += "%"
                    # W2-0: 128 in "销售额（万元）" must not be written as 128元.
                    if assessment is not None and assessment.converted:
                        shown += named_unit(evidence.columns[index]) or ""
                    key = f"{fact_id}.{index + 1}"
                    figures.values[key] = shown
                    shown += f"{{{{{key}}}}}"
                else:
                    figures.texts[fact_id].append(shown)
                fields.append(f"{labels[index]}为{shown}")
            purpose = evidence_title(evidence)
            figures.shown[fact_id] = f"{purpose}：{'，'.join(fields)}。"
        for sentence in derived:
            derived_number += 1
            for label in sorted(labels, key=len, reverse=True):
                sentence = sentence.replace(label, " ")
            figures.texts[f"{DERIVED_FACT_PREFIX}{derived_number}"] = [sentence]
    return figures


def check_text(
    template: str, values: dict[str, str], sources: Sequence[Quantity]
) -> tuple[str, list[str]]:
    """The text with its figures filled in, and what is wrong with it."""
    problems: list[str] = []
    filled: list[tuple[int, int, str]] = []
    text = ""
    position = 0
    for match in PLACEHOLDER.finditer(template):
        text += template[position : match.start()]
        position = match.end()
        value = values.get(match[1])
        if value is None:
            problems.append(f"占位符 {match[0]} 不存在")
            continue
        filled.append((len(text), len(text) + len(value), value))
        text += value
    text += template[position:]
    if "{{" in text or "}}" in text:
        problems.append("占位符写法不对")
    if has_citation(text):
        problems.append("正文里不要写引用标记")

    read = read_quantities(text)
    ours = set()
    for start, end, value in filled:
        [own] = read_quantities(value)
        for item in read:
            if (
                item.start == start
                and item.value == own.value
                and (item.end if own.unit else item.number_end) == end
                and (
                    item.unit == own.unit
                    if own.unit
                    else item.unit not in _RATIOS | _CALENDAR
                )
                and not text[:start].rstrip().endswith(_ALTERS)
            ):
                ours.add(item)
                break
        else:
            problems.append(f"占位符的值 {value} 前后不能再接数字、倍数或比例单位")
    problems.extend(
        f"“{item.text}”在引用的原文片段里找不到"
        for item in read
        if item not in ours and not any(_vouches(source, item) for source in sources)
    )
    if any(
        char.isdecimal() and not any(item.start <= index < item.end for item in read)
        for index, char in enumerate(text)
    ):
        problems.append("有的数字写法读不懂")
    return text, list(dict.fromkeys(problems))
