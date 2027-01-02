"""T9c: assume a missing time range only when it barely changes the answer."""

from __future__ import annotations

from datetime import date

import pytest
from app.modules.analysis.planner.assumptions import (
    assumption_limitations,
    latest_full_quarter,
    may_assume_time,
    time_assumption,
)
from app.modules.reporting.schemas import FinalAnalysisReport

TODAY = date(2026, 12, 2)


def _clarify(*slots: str) -> dict:
    return {
        "action": "needs_clarification",
        "route": None,
        "clarification": {"missing_slots": list(slots)},
    }


@pytest.mark.parametrize(
    ("question", "plan", "expected"),
    [
        ("哪类产品的利润最拖后腿？", _clarify("time_range"), True),
        ("客诉主要集中在哪里？", _clarify("time_range"), True),
        # R4: one number without a time is meaningless, so it keeps asking.
        ("华东区销售额是多少？", _clarify("time_range"), False),
        ("哪类产品最拖后腿？", _clarify("metric", "time_range"), False),
        (
            "哪类产品的利润最拖后腿？",
            {"action": "analyze", "route": "data_only"},
            False,
        ),
        ("哪类产品的利润最拖后腿？", None, False),
        # a period is written, so no other one is assumed
        ("上个月哪类产品的利润最拖后腿？", _clarify("time_range"), False),
        ("今年客诉主要集中在哪里？", _clarify("time_range"), False),
        ("2025年8月哪类产品的利润最拖后腿？", _clarify("time_range"), False),
    ],
)
def test_assume_only_a_missing_time_that_is_not_for_one_number(
    question, plan, expected
):
    assert may_assume_time(question, plan, TODAY) is expected


@pytest.mark.parametrize(
    ("latest", "quarter"),
    [
        (date(2025, 12, 31), (date(2025, 10, 1), date(2025, 12, 1))),
        (date(2025, 12, 30), (date(2025, 7, 1), date(2025, 9, 1))),
        (date(2025, 3, 31), (date(2025, 1, 1), date(2025, 3, 1))),
        (date(2025, 1, 15), (date(2024, 10, 1), date(2024, 12, 1))),
        (date(2024, 6, 30), (date(2024, 4, 1), date(2024, 6, 1))),
    ],
)
def test_latest_full_quarter(latest, quarter):
    assert latest_full_quarter(latest) == quarter


def test_assumption_uses_the_quarter_every_table_covers():
    assumption = time_assumption(
        {
            "metrics": [
                {"name": "销售额", "latest": "2025-12-31"},
                {"name": "回款", "latest": "2025-11-20T00:00:00"},
            ]
        }
    )
    assert assumption is not None
    assert assumption["period"] == "2025-07 to 2025-09"
    assert "2025-07 至 2025-09" in assumption["message"]


@pytest.mark.parametrize(
    "freshness", [None, {}, {"metrics": []}, {"metrics": [{"latest": "不是日期"}]}]
)
def test_no_usable_freshness_keeps_asking(freshness):
    assert time_assumption(freshness) is None


def test_a_completed_report_may_state_its_assumptions():
    assumption = time_assumption({"metrics": [{"latest": "2025-12-31"}]})
    limitations = assumption_limitations([assumption])
    report = {
        "executive_summary": "华南区利润最低。",
        "confirmed_facts": [
            {
                "fact_id": "f1",
                "statement": "华南区利润最低",
                "data_evidence_ids": ["e1"],
            }
        ],
        "data_evidence": [{"evidence_id": "e1", "purpose": "利润"}],
        "limitations": limitations,
    }
    assert FinalAnalysisReport.model_validate(report).limitations[0].code == (
        "assumption"
    )
    # An assumption is not a gap: it cannot make a report partial on its own.
    assert FinalAnalysisReport.model_validate(report).complete
    with pytest.raises(ValueError, match="partial 状态必须说明"):
        FinalAnalysisReport.model_validate(
            {**report, "schema_version": "1.2", "status": "partial"}
        )
