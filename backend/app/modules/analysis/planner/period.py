"""W3-5: one reading of a task's period, the one its plan states.

SQL is checked against evaluation_scope.period, and documents take their validity
window from the same text through the same reader.  The question never supplies
dates here: when it names a time the plan does not cover, the window only widens.
The action loop has no plan yet: its model states the period with each search.
"""

import re
from calendar import monthrange
from datetime import date

from app.modules.analysis.metrics.metric_validation import _single_period_months
from app.modules.knowledge.rag.validity import (
    ValidityWindow,
    explicit_periods,
    window_around,
)
from app.modules.runtime.prompts import PromptRegistry

_STATIC_PROMPTS = PromptRegistry.load()

# What the Planner and the action loop are both told about writing a period.
PERIOD_FORMAT = _STATIC_PROMPTS.text("planner.period_format")
RELATIVE_PERIOD_RULE = _STATIC_PROMPTS.text("planner.relative_period_rule")
NO_PERIOD_RULE = _STATIC_PROMPTS.text("planner.no_period_rule")

_JOINED = re.compile(r"\s+(?:compared_to|to)\s+")
_HALF_YEAR = re.compile(r"(20\d{2})\s*年?\s*(上|下)半年")
_HALF_YEAR_BOUNDARY = re.compile(r"\s*(?:结束)?(?:之|以)?(?:后|起|前)")
_OTHER_PERIOD = re.compile(
    r"全年|整年|(?:上|下|上下|前|后)半年|季|个月"
    r"|(?<![A-Za-z\d])[Hh][12](?!\d)"
    r"|(?<![\d年])(?:1[0-2]|[1-9]|十[一二]?|[一二三四五六七八九])\s*月(?![度报活均])"
    r"|至今|以来|迄今|到现在|到目前为止"
)
_REFERENCE_DATE = date(2025, 1, 1)


def restore_half_year(question: str, plan: dict) -> dict:
    """#473: narrow a full-year plan back to the single half-year the user asked for."""
    if plan.get("action") != "analyze":
        return plan
    scope = plan.get("evaluation_scope")
    if not isinstance(scope, dict):
        return plan
    period = scope.get("period")
    if not isinstance(period, str) or not period.strip():
        return plan
    matches = list(_HALF_YEAR.finditer(question))
    if len(matches) != 1:
        return plan
    if _HALF_YEAR_BOUNDARY.match(question[matches[0].end() :]):
        return plan
    year, half = matches[0].group(1), matches[0].group(2)
    if _single_period_months(period) != (f"{year}-01", f"{year}-12"):
        return plan
    rest = _HALF_YEAR.sub(" ", question)
    if explicit_periods(rest, _REFERENCE_DATE) or _OTHER_PERIOD.search(rest):
        return plan
    target = f"{year}-01 to {year}-06" if half == "上" else f"{year}-07 to {year}-12"
    return {**plan, "evaluation_scope": {**scope, "period": target}}


def _dates(text: str) -> tuple[date, date] | None:
    try:
        day = date.fromisoformat(text)
        return day, day
    except ValueError:
        pass
    months = _single_period_months(text)
    if months is None:
        return None
    year, month = map(int, months[1].split("-"))
    return (
        date.fromisoformat(f"{months[0]}-01"),
        date(year, month, monthrange(year, month)[1]),
    )


def plan_validity_window(
    question: str, plan: dict | None, today: date
) -> ValidityWindow:
    """The period documents must be valid in, from the plan's period."""
    period = ((plan or {}).get("evaluation_scope") or {}).get("period")
    if period == "unspecified":
        period = None
    read = [_dates(part) for part in _JOINED.split(period.strip())] if period else []
    planned = [part for part in read if part is not None]
    start = min((part[0] for part in planned), default=date.max)
    end = max((part[1] for part in planned), default=date.min)
    asked = explicit_periods(question, today)
    if len(planned) < len(read) or any(
        first < start or last > end for first, last in asked
    ):
        # Unread, or not all the question asks about: every version in force so far.
        return ValidityWindow(
            date.min, max(today, end, *(last for _first, last in asked))
        )
    return window_around(planned, question, today)
