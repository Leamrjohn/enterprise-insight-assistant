"""数字校验器 —— 防止答案把接近但不同的 SQL 数值说成事实。"""

import re
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import NamedTuple

from app.modules.analysis.metrics.facts import render_evidence_purpose
from app.modules.reporting.citation_patterns import CITATION_PATTERN

# One reader for answers, SQL cells and document text, so both sides agree:
# - a minus sign counts only when no letter or digit precedes it (2025-03-01 and
#   SKU-123 give positive parts; 同比-3.2 stays negative);
# - 1,234,567 is one number, never 1 / 234 / 567;
# - a trailing % or 万 / 亿 belongs to the number.
_NUMBER_PATTERN = re.compile(
    r"(?:(?<![A-Za-z0-9_])(?P<minus>-))?"
    r"(?<![\d.,])(?P<digits>\d{1,3}(?:,\d{3})+(?!\d)|\d+)"
    r"(?P<fraction>\.\d+)?"
    r"(?P<percent>%)?"
    r"(?:\s*(?P<unit>[万亿]))?"
)
_UNIT_SCALE = {"万": Decimal(10_000), "亿": Decimal(100_000_000)}
_PERCENT_COLUMN = re.compile(r"%|百分")


class _Number(NamedTuple):
    shown: Decimal  # the digits as written, before any unit
    scale: Decimal  # 1, 1e4 or 1e8
    percent: bool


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
        numbers.append(
            _Number(
                shown,
                _UNIT_SCALE.get(match["unit"] or "", Decimal(1)),
                bool(match["percent"]),
            )
        )
    return numbers


def _source_values(
    value: object, *, percent_column: bool
) -> list[tuple[Decimal, bool]]:
    """(value, is_percent) for every number in a cell, row or document text."""
    if isinstance(value, dict):
        return [
            item
            for key, cell in value.items()
            for item in _source_values(
                cell,
                percent_column=percent_column or bool(_PERCENT_COLUMN.search(str(key))),
            )
        ]
    if isinstance(value, (list, tuple)):
        return [
            item
            for cell in value
            for item in _source_values(cell, percent_column=percent_column)
        ]
    if value is None or isinstance(value, bool):
        return []
    if isinstance(value, (int, float, Decimal)):
        try:
            return [(Decimal(str(value)), percent_column)]
        except InvalidOperation:
            return []
    return [
        (number.shown * number.scale, percent_column or number.percent)
        for number in _read_numbers(str(value))
    ]


def _row_values(evidence: dict) -> list[tuple[Decimal, bool]]:
    """Align list rows with column names, so a % column marks its cells as percents."""
    columns = evidence.get("columns") or []
    values: list[tuple[Decimal, bool]] = []
    for row in evidence.get("rows", []) or []:
        if isinstance(row, (list, tuple)) and columns:
            for index, cell in enumerate(row):
                name = str(columns[index]) if index < len(columns) else ""
                values.extend(
                    _source_values(
                        cell, percent_column=bool(_PERCENT_COLUMN.search(name))
                    )
                )
        else:
            values.extend(_source_values(row, percent_column=False))
    return values


def _display_matches_source(
    number: _Number,
    source_values: list[tuple[Decimal, bool]],
) -> bool:
    """Exact values or the rounding implied by the displayed digits and unit."""
    exponent = number.shown.as_tuple().exponent
    if not isinstance(exponent, int):
        return False
    precision = Decimal(1).scaleb(exponent)
    candidates: list[Decimal] = []
    for value, is_percent in source_values:
        if not number.percent:
            candidates.append(value)
            continue
        # A ratio (0.5) is shown as 50%, never as 0.5%; a value already in percent
        # units, or one above 1, may be shown as it is.
        if not is_percent and Decimal(-1) <= value <= 1:
            candidates.append(value * 100)
        if is_percent or abs(value) > 1:
            candidates.append(value)
    for candidate in candidates:
        in_display_units = candidate / number.scale
        if in_display_units == number.shown:
            return True
        try:
            if (
                in_display_units.quantize(precision, rounding=ROUND_HALF_UP)
                == number.shown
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


def validate_numbers(
    answer: str,
    data_result: dict | None,
    *,
    knowledge_evidences: list[dict] | None = None,
) -> tuple[bool, list[str]]:
    """Validate values against controlled SQL rows or cited retrieved text."""
    answer_without_citations = CITATION_PATTERN.sub(
        "",
        _without_trusted_evidence_labels(answer, data_result),
    )
    answer_numbers = _read_numbers(answer_without_citations)
    if not answer_numbers:
        return True, []

    source_values = [
        value
        for evidence in (data_result or {}).get("evidence", [])
        if isinstance(evidence, dict)
        for value in _row_values(evidence)
    ]
    source_values.extend(
        value
        for evidence in knowledge_evidences or []
        if isinstance(evidence, dict)
        for value in _source_values(evidence.get("content"), percent_column=False)
    )
    if not source_values:
        return False, ["数据源中没有数值，无法校验答案中的数字"]

    mismatches = [
        f"答案提及 {number.shown}{'%' if number.percent else ''}"
        f"{next((u for u, s in _UNIT_SCALE.items() if s == number.scale), '')}"
        "，但数据源中未找到精确或同精度舍入匹配值"
        for number in answer_numbers
        if not _display_matches_source(number, source_values)
    ]
    return not mismatches, mismatches
