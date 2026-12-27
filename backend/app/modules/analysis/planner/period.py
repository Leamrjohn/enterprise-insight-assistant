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

# What the Planner and the action loop are both told about writing a period.
PERIOD_FORMAT = (
    "只能写成：2025、2025-Q3、2025-08、2025-07 to 2025-09；"
    "两段对比写成 2025-08 compared_to 2025-07，较新的在前。"
)
RELATIVE_PERIOD_RULE = (
    "“去年”“上季度”“上个月”等相对说法按 business_today 换算，“至今”写到本月，"
    "没写年份的季度或月份先按历史里正在谈的年份理解，看不出时才取已经开始的最近"
    "一个。"
)
NO_PERIOD_RULE = (
    "问题没提时间、只说“现在”“目前”“现行”，或问旧版规定而没说时期时，"
    "period 写 null，不要把今天当成期间。"
)

_JOINED = re.compile(r"\s+(?:compared_to|to)\s+")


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
