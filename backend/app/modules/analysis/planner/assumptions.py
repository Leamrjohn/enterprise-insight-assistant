"""T9c: assume a missing time range when it barely changes the answer.

Code, not the model, decides both whether to assume and what to assume:
  - only when the Planner asked back for the time range and nothing else, and
    the question is not asking for one number (plan rule R4 keeps those asking);
  - the period is the latest complete quarter the business data covers, read
    with the data_freshness tool, never a guess from the calendar.
The Planner then plans again with the period as trusted execution feedback, and
the report states the assumption as a limitation written by code.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from app.modules.analysis.planner.facts import extract_question_facts
from app.modules.analysis.planner.rules import matching_rules


def may_assume_time(question: str, plan: dict | None, today: date) -> bool:
    if not plan or plan.get("action") != "needs_clarification":
        return False
    if (plan.get("clarification") or {}).get("missing_slots") != ["time_range"]:
        return False
    facts = extract_question_facts(question, today)
    return not any(rule.rule_id == "R4" for rule in matching_rules(facts))


def latest_full_quarter(latest: date) -> tuple[date, date]:
    """First day of the first month and of the last month of the latest quarter
    that ``latest`` covers in full."""
    quarter_end_month = (latest.month - 1) // 3 * 3 + 3
    next_month = date(
        latest.year + quarter_end_month // 12, quarter_end_month % 12 + 1, 1
    )
    if (next_month - latest).days != 1:  # latest is not the quarter's last day
        quarter_end_month -= 3
    year = latest.year if quarter_end_month > 0 else latest.year - 1
    end_month = quarter_end_month if quarter_end_month > 0 else 12
    return date(year, end_month - 2, 1), date(year, end_month, 1)


def time_assumption(freshness: Any) -> dict | None:
    """The assumption from a data_freshness result, or None to keep asking."""
    metrics = freshness.get("metrics") if isinstance(freshness, dict) else None
    try:
        # The quarter every table covers in full: the earliest of the latest dates.
        latest = min(date.fromisoformat(str(m["latest"])[:10]) for m in metrics or [])
    except (KeyError, TypeError, ValueError):
        return None
    start, end = latest_full_quarter(latest)
    period = f"{start:%Y-%m} to {end:%Y-%m}"
    return {
        "slot": "time_range",
        "period": period,
        "message": (
            f"问题未指定时间，按数据中最近一个完整季度（{start:%Y-%m} 至 {end:%Y-%m}）分析。"
        ),
        "next_step": "如需其他时间范围，请在问题中说明。",
    }


def planner_feedback(assumption: dict) -> dict:
    """Trusted execution feedback for the second planning pass."""
    return {
        "time_assumption": {
            "period": assumption["period"],
            "rule": (
                "用户没有指定时间，且时间对结论影响小。按此期间分析，不要再追问时间，"
                "并把该期间写进 resolved_question 和 evaluation_scope.period。"
            ),
        }
    }


def assumption_limitations(assumptions: list[dict] | None) -> list[dict]:
    """The report limitations that state each assumption, written by code."""
    return [
        {"code": "assumption", "message": a["message"], "next_step": a["next_step"]}
        for a in assumptions or []
    ]


def all_time_limitations(data_result: dict | None) -> list[dict]:
    """Says so when a confirmed metric was computed without any time limit.

    Read from the stored evidence: only an all-time question may pass the metric
    check without the metric's time column.
    """
    for evidence in (data_result or {}).get("evidence") or []:
        metric = evidence.get("metric_assessment") or {}
        if (
            metric.get("status") == "supported"
            and metric.get("time_column")
            and metric["time_column"] not in (metric.get("lineage_columns") or [])
        ):
            return [
                {
                    "code": "all_time",
                    "message": "按全部历史数据统计，未限定时间。",
                    "next_step": "如需某个时间范围，请在问题中说明。",
                }
            ]
    return []
