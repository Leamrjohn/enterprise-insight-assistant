"""B2a (#473): restore a half-year period when the plan widened it to the full year."""

import pytest
from app.modules.analysis.agent_protocol import AgentOutput
from app.modules.analysis.planner.period import restore_half_year
from app.modules.analysis.planner.planner_decision import PlannerDecision
from app.modules.workflow.orchestration.nodes import planner
from tests.unit.workflow.test_assume_time_node import ANALYZE, CLARIFY


def _plan(period: str | None, **changes) -> dict:
    return {
        **ANALYZE,
        "resolved_question": "2025年上半年销售额是多少？",
        "evaluation_scope": {"entities": [], "period": period},
        **changes,
    }


@pytest.mark.parametrize(
    ("question", "planned_period", "expected_period"),
    [
        ("2025年上半年华东销售额是多少？", "2025", "2025-01 to 2025-06"),
        ("2025上半年华东销售额是多少？", "2025", "2025-01 to 2025-06"),
        ("2025年下半年退货率是多少？", "2025年全年", "2025-07 to 2025-12"),
        ("2025下半年退货率是多少？", "2025-01 to 2025-12", "2025-07 to 2025-12"),
        ("2025 年 上半年销售额是多少？", "2025年度", "2025-01 to 2025-06"),
    ],
)
def test_restore_half_year_fixes_full_year_plan(
    question: str, planned_period: str, expected_period: str
):
    original = _plan(planned_period)
    updated = restore_half_year(question, original)
    assert updated["evaluation_scope"]["period"] == expected_period
    assert original["evaluation_scope"]["period"] == planned_period


@pytest.mark.parametrize(
    ("question", "planned_period"),
    [
        ("2025年上半年和全年销售额对比", "2025"),
        ("2025年上半年和三季度对比", "2025"),
        ("2025年上半年与四季度退货率对比", "2025"),
        ("2025年上半年和后半年对比", "2025"),
        ("2025年上半年销售额和最近三个月对比", "2025"),
        ("2025年上半年之后的销售额走势", "2025"),
        ("对比上下半年销售额", "2025"),
        ("2025年上半年和下半年销售额对比", "2025"),
        ("2025年上半年和2024年上半年销售额对比", "2025"),
        ("2025年上半年和8月销售额", "2025"),
        ("2025年上半年至今的销售额", "2025"),
        ("上半年华东销售额是多少？", "2025"),
        ("2025年上半年销售额是多少？", "2025-01 to 2025-06"),
        ("2025年下半年销售额是多少？", "2025-07 to 2025-12"),
        ("2025年上半年销售额是多少？", "2024"),
        ("2025年上半年销售额是多少？", "2025-Q1"),
        ("2025年上半年销售额是多少？", None),
    ],
)
def test_restore_half_year_leaves_other_cases_unchanged(
    question: str, planned_period: str | None
):
    original = _plan(planned_period)
    updated = restore_half_year(question, original)
    assert updated is original


def test_restore_half_year_ignores_non_analyze_plan():
    updated = restore_half_year("2025年上半年销售额是多少？", CLARIFY)
    assert updated is CLARIFY


def test_planner_node_restores_half_year_before_scope_fingerprint(monkeypatch):
    question = "2025上半年华东销售额是多少？"
    seen_periods: list[str | None] = []
    real_fingerprint = planner.build_scope_fingerprint

    class StubPlanner:
        def run(self, _agent_input):
            return AgentOutput(
                success=True,
                plan=_plan("2025", resolved_question=question),
                attempts={},
            )

    def spy_fingerprint(state, plan=None):
        seen_periods.append(((plan or {}).get("evaluation_scope") or {}).get("period"))
        return real_fingerprint(state, plan)

    monkeypatch.setattr(planner, "PlannerAgent", StubPlanner)
    monkeypatch.setattr(planner, "build_scope_fingerprint", spy_fingerprint)

    step = planner._planner_node({"question": question, "user_id": 1})  # type: ignore[typeddict-item]
    assert step.update["plan"]["evaluation_scope"]["period"] == "2025-01 to 2025-06"
    assert seen_periods == ["2025-01 to 2025-06"]


def test_semantic_review_node_restores_half_year_again_before_scope_fingerprint(
    monkeypatch,
):
    question = "2025年下半年退货率是多少？"
    seen_periods: list[str | None] = []
    real_fingerprint = planner.build_scope_fingerprint
    reviewed = PlannerDecision.model_validate(
        _plan(
            "2025",
            resolved_question=question,
            intent={"kind": "business_metric", "required_capabilities": ["退货率"]},
        )
    )

    class StubReview:
        model_attempts = 1

        def review_plan(self, **_kwargs):
            return reviewed

    def spy_fingerprint(state, plan=None):
        seen_periods.append(((plan or {}).get("evaluation_scope") or {}).get("period"))
        return real_fingerprint(state, plan)

    monkeypatch.setattr(planner, "SemanticReviewService", StubReview)
    monkeypatch.setattr(planner, "build_scope_fingerprint", spy_fingerprint)

    step = planner._planner_semantic_review_node(
        {
            "question": question,
            "user_id": 1,
            "plan": _plan("2025-07 to 2025-12", resolved_question=question),
        }  # type: ignore[typeddict-item]
    )
    assert step.update["plan"]["evaluation_scope"]["period"] == "2025-07 to 2025-12"
    assert seen_periods == ["2025-07 to 2025-12"]
