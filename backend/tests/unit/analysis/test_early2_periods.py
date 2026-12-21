"""提前-2: period phrasings parse the same on the data and the document side,
a monthly table's quarter is not pushed back, an empty table explains the
question, and "today" is Beijing's."""

from datetime import date

import pytest
from app.modules.analysis.planner.assumptions import time_assumption, time_blocker
from app.modules.analysis.planner.facts import extract_question_facts
from app.modules.knowledge.rag.validity import resolve_validity_window

TODAY = date(2026, 5, 20)


@pytest.mark.parametrize(
    ("question", "start", "end"),
    [
        ("2025年7-9月的销售额", date(2025, 7, 1), date(2025, 9, 30)),
        ("2025年7月至9月的销售额", date(2025, 7, 1), date(2025, 9, 30)),
        ("2025年7月到9月的规定", date(2025, 7, 1), date(2025, 9, 30)),
        ("2025年7月与8月的销售额", date(2025, 7, 1), date(2025, 8, 31)),
        # No year: the latest such period that has begun.
        ("1-3月的销售额", date(2026, 1, 1), date(2026, 3, 31)),
        ("7-9月的销售额", date(2025, 7, 1), date(2025, 9, 30)),
        ("Q1的销售额", date(2026, 1, 1), date(2026, 3, 31)),
        ("Q3的销售额", date(2025, 7, 1), date(2025, 9, 30)),
        ("第二季度的规定", date(2026, 4, 1), date(2026, 6, 30)),
    ],
)
def test_both_sides_read_the_same_period(question, start, end):
    window = resolve_validity_window(question, TODAY)
    periods = extract_question_facts(question, TODAY).periods
    assert (window.start, window.end) == (start, end)
    assert (min(p[0] for p in periods), max(p[1] for p in periods)) == (start, end)


def test_a_monthly_table_dated_on_the_first_covers_its_month():
    assumption = time_assumption(
        {"metrics": [{"latest": "2025-09-01", "time_column": "monthly_budgets.month"}]}
    )
    assert "2025-07 至 2025-09" in assumption["message"]


def test_a_daily_table_still_needs_the_last_day():
    assumption = time_assumption(
        {
            "metrics": [
                {"latest": "2025-09-01", "time_column": "sales_orders.order_date"}
            ]
        }
    )
    assert "2025-04 至 2025-06" in assumption["message"]


def test_an_empty_table_keeps_asking_and_says_why():
    freshness = {
        "metrics": [
            {
                "name": "销售额",
                "latest": "2025-09-30",
                "time_column": "sales_orders.order_date",
            },
            {"name": "预算", "latest": None, "time_column": "monthly_budgets.month"},
        ]
    }
    assert time_assumption(freshness) is None
    assert "预算" in time_blocker(freshness)


def test_dispatch_reads_today_in_beijing(monkeypatch):
    from app.modules.workflow.orchestration import dispatch

    monkeypatch.setattr(dispatch, "business_today", lambda: date(2026, 1, 1))
    context = dispatch.DispatchContext.build(
        node="data", question="Q4的销售额", plan={}, catalog=None
    )
    assert context.facts.periods == ((date(2025, 10, 1), date(2025, 12, 31)),)


def test_a_year_written_with_a_dash_is_not_guessed():
    # "2026-Q4" names its year; the yearless rule must not guess another one.
    assert extract_question_facts("2025-Q4的销售额", TODAY).periods == ()
