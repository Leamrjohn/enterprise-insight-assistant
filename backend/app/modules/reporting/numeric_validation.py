"""数字校验器 —— 防止答案把接近但不同的 SQL 数值说成事实。"""

import re
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import NamedTuple

from app.modules.analysis.metrics.facts import render_evidence_purpose
from app.modules.reporting.asked_period import without_asked_periods
from app.modules.reporting.citation_patterns import CITATION_PATTERN

# One reader for answers, SQL cells and document text, so both sides agree:
# - a minus sign counts only when no letter or digit precedes it (2025-03-01 and
#   SKU-123 give positive parts; 同比-3.2 stays negative);
# - 1,234,567 is one number, never 1 / 234 / 567;
# - a trailing % or unit belongs to the number. The whole Chinese multiplier chain
#   is read (百万亿, never 百万 + 亿); a chain or English word missing from
#   _UNIT_SCALE (千, 兆, 百万亿, millions) is read but never matched, so it fails closed.
#   A chain followed by 克/米/瓦/分 is a measure word (千克, 百分点), not a multiplier.
# - K, M and B are units only when glued to the digits (3M); "5 B 类客户" and
#   "5B类客户" name a customer tier.
_NUMBER_PATTERN = re.compile(
    r"(?:(?<![A-Za-z0-9_])(?P<minus>-))?"
    r"(?<![\d.,])(?P<digits>\d{1,3}(?:,\d{3})+(?!\d)|\d+)"
    r"(?P<fraction>\.\d+)?"
    r"(?P<percent>%)?"
    r"(?:(?P<letter>[KkMmBb])(?![A-Za-z0-9类级])"
    r"|\s*(?P<unit>[十百千万亿兆]+(?![克米瓦分十百千万亿兆])"
    r"|(?i:thousands?|millions?|billions?)(?![A-Za-z])))?"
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


def _read_numbers(text: str) -> list[_Number]:
    numbers: list[_Number] = []
    for match in _NUMBER_PATTERN.finditer(text):
        raw = (
            (match["minus"] or "")
            + match["digits"].replace(",", "")
            + (match["fraction"] or "")
        )
        try:
            shown = Decimal(raw)
        except InvalidOperation:
            continue
        unit = match["unit"] or (match["letter"] or "").upper()
        scale = _UNIT_SCALE.get(unit, None) if unit else Decimal(1)
        numbers.append(_Number(shown, scale, bool(match["percent"]), unit))
    return numbers


def _in_percent_units(value: Decimal, column: str) -> bool:
    """A rate column may hold 0.35 or 35; only the second is already a percent."""
    return bool(
        _PERCENT_COLUMN.search(column)
        or (_RATE_COLUMN.search(column) and abs(value) > 1)
    )


def _source_values(value: object, *, column: str = "") -> list[tuple[Decimal, bool]]:
    """(value, is_percent) for every number in a cell, row or document text."""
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
        return [(number, _in_percent_units(number, column))]
    return [
        (amount, number.percent or _in_percent_units(amount, column))
        for number in _read_numbers(str(value))
        if number.scale is not None
        for amount in [number.shown * number.scale]
    ]


def _row_values(evidence: dict) -> list[tuple[Decimal, bool]]:
    """Align list rows with column names, so a % column marks its cells as percents."""
    columns = evidence.get("columns") or []
    values: list[tuple[Decimal, bool]] = []
    for row in evidence.get("rows", []) or []:
        if isinstance(row, (list, tuple)) and columns:
            for index, cell in enumerate(row):
                name = str(columns[index]) if index < len(columns) else ""
                values.extend(_source_values(cell, column=name))
        else:
            values.extend(_source_values(row))
    return values


def _display_matches_source(
    number: _Number,
    source_values: list[tuple[Decimal, bool]],
) -> bool:
    """Exact values or the rounding implied by the displayed digits and unit."""
    exponent = number.shown.as_tuple().exponent
    if number.scale is None or not isinstance(exponent, int):
        return False
    precision = Decimal(1).scaleb(exponent)
    candidates: list[Decimal] = []
    for value, is_percent in source_values:
        if not number.percent:
            candidates.append(value)
            continue
        # A value in percent units is shown as it is and a ratio (0.5) as 50%, never
        # as 0.5%. Anything else is a count or an amount: 50 orders are not 50%.
        if is_percent:
            candidates.append(value)
        elif abs(value) <= 1:
            candidates.append(value * 100)
    for candidate in candidates:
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


def numbers_backed_by(text: str, sources: list[str]) -> bool:
    """Whether every number in the text appears in one of the source texts."""
    values = [value for source in sources for value in _source_values(source)]
    return all(
        _display_matches_source(number, values)
        for number in _read_numbers(CITATION_PATTERN.sub("", text))
    )


def validate_numbers(
    answer: str,
    data_result: dict | None,
    *,
    knowledge_evidences: list[dict] | None = None,
    asked: str = "",
) -> tuple[bool, list[str]]:
    """Validate values against controlled SQL rows or cited retrieved text.

    ``asked`` is what the user typed, never the Planner's version of it.  An answer
    that fails is checked once more without the periods it names (``asked_period``).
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
    text, documents = without_asked_periods(text, asked, data_result, documents)
    return _check_numbers(text, data_result, documents)


def _check_numbers(
    text: str, data_result: dict | None, documents: list[str]
) -> tuple[bool, list[str]]:
    answer_numbers = _read_numbers(text)
    if not answer_numbers:
        return True, []

    source_values = [
        value
        for evidence in (data_result or {}).get("evidence", [])
        if isinstance(evidence, dict)
        for value in _row_values(evidence)
    ]
    document_values = [
        value for document in documents for value in _source_values(document)
    ]
    source_values.extend(document_values)
    if not source_values:
        return False, ["数据源中没有数值，无法校验答案中的数字"]

    mismatches = [
        f"答案提及 {number.shown}{'%' if number.percent else ''}"
        f"{number.unit}"
        "，但数据源中未找到精确或同精度舍入匹配值"
        for number in answer_numbers
        if not _display_matches_source(
            number,
            # A data column may already be in 千元, so 千 only matches text
            # quoted from documents (提前-3).
            document_values if number.unit == "千" else source_values,
        )
    ]
    return not mismatches, mismatches
