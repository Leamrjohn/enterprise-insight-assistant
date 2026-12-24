"""W3-1: each point of a split question has its own coverage rows, which never say
more than one lookup for the whole question can show."""

import json

import pytest
from app.modules.analysis.agent_protocol import AgentOutput
from app.modules.analysis.planner.planner_agent import PlannerAgent
from app.modules.analysis.planner.planning import PlanningService
from app.modules.reporting.semantic_review_service import SemanticReviewService
from app.modules.workflow.lifecycle.coverage import coverage_by_point, coverage_points
from app.modules.workflow.lifecycle.recovery import (
    RESUME_STATE_KEYS,
    recovery_decision_for_node,
)
from app.modules.workflow.orchestration import graph
from app.modules.workflow.orchestration.nodes import planner
from tests.unit.analysis.test_w31_capability_points import (
    CARDS,
    DATA,
    QUESTION,
    RULE,
    _output,
)
from tests.unit.runtime.test_planner_context import RecordingGateway
from tests.unit.workflow.test_w12_coverage import READY, REPORT

REFUND = {"point": "8月退款金额", "sources": ["data"]}
NO_ROWS = {"status": "insufficient_evidence", "error_code": "no_matching_records"}
DOWN = {"status": "failed", "error_code": "nobody_knows"}


def _rows(points, *, route="hybrid", data=READY, knowledge=READY, report=REPORT):
    result = {
        "plan": {"action": "analyze", "route": route},
        "data_result": data,
        "knowledge_result": knowledge,
        "points": points,
    }
    rows = coverage_by_point(question="原问题", workflow_result=result, report=report)
    return [
        (r["position"], r["source"], r["status"], r["reason_code"]) for r in rows
    ], (result, rows)


def test_a_source_that_serves_one_point_speaks_for_it() -> None:
    rows, (_, full) = _rows([DATA, RULE])
    assert rows == [(1, "data", "evidence", None), (2, "knowledge", "evidence", None)]
    assert [row["point"] for row in full] == [DATA["point"], RULE["point"]]


@pytest.mark.parametrize(
    ("data", "report", "expected"),
    [
        (READY, REPORT, ("evidence", "point_not_checked")),
        # One query found nothing for both: which of them has nothing is unknown.
        (NO_ROWS, None, ("insufficient", "point_not_checked")),
        # Nothing came back at all, which is true of every point.
        (DOWN, None, ("unavailable", "nobody_knows")),
    ],
)
def test_a_source_shared_by_two_points_claims_neither(data, report, expected) -> None:
    rows, _ = _rows([DATA, REFUND], route="data_only", data=data, report=report)
    assert rows == [(1, "data", *expected), (2, "data", *expected)]


def test_a_shared_source_keeps_the_caveat_it_already_had() -> None:
    unverified = {**READY, "error_code": "knowledge_support_unverified"}
    rows, _ = _rows([RULE, RULE], route="knowledge_only", knowledge=unverified)
    assert {row[2:] for row in rows} == {("evidence", "knowledge_support_unverified")}


def test_a_source_the_review_dropped_is_recorded_as_not_run() -> None:
    rows, _ = _rows([DATA, RULE], route="knowledge_only", data=None)
    assert rows == [
        (1, "data", "unavailable", "not_run"),
        (2, "knowledge", "evidence", None),
    ]


def test_a_source_no_point_named_may_serve_any_of_them() -> None:
    rows, _ = _rows([DATA, REFUND])
    assert [row[1:] for row in rows if row[1] == "knowledge"] == [
        ("knowledge", "evidence", "point_not_checked")
    ] * 2
    rows, _ = _rows([DATA])
    assert (1, "knowledge", "evidence", None) in rows


def test_a_source_named_twice_has_one_row() -> None:
    rows, _ = _rows(
        [{"point": "销售额", "sources": ["data", "data"]}], route="data_only"
    )
    assert rows == [(1, "data", "evidence", None)]


@pytest.mark.parametrize("points", [None, []])
def test_without_points_the_rows_are_the_whole_questions(points) -> None:
    _, (result, rows) = _rows(points)
    assert rows == coverage_points(
        question="原问题", workflow_result=result, report=REPORT
    )
    assert {row["position"] for row in rows} == {0}


def test_no_route_or_an_action_loop_still_has_no_rows() -> None:
    assert _rows([DATA], route=None)[0] == []
    looped = {**READY, "attempts": {"action_loop": {}}}
    assert _rows([DATA], data=looped)[0] == []


def test_the_agent_hands_the_points_over_beside_the_plan() -> None:
    reply = json.dumps(_output(points=[DATA, RULE]), ensure_ascii=False)
    agent = PlannerAgent(PlanningService(gateway=RecordingGateway([reply])))
    output = agent.run(
        planner.AgentInput(
            question=QUESTION, user_id=7, context={"capabilities": CARDS}
        )
    )
    assert output.points == [DATA, RULE]
    assert output.plan is not None and "points" not in output.plan


def _run(monkeypatch, *outputs, resolved=QUESTION, resume=None, data=None):
    """The graph from the Planner to the end, with a real plan review."""
    replies = iter(outputs)

    class Planned:
        def run(self, _input):
            return next(replies)

    # The review echoes points of its own; they are not the Planner's to keep.
    reviewed = _output(
        route="hybrid",
        resolved_question=resolved,
        intent={"kind": "business_metric", "required_capabilities": ["销售额"]},
        points=[REFUND],
    )
    reply = json.dumps(reviewed, ensure_ascii=False)
    monkeypatch.setattr(planner, "PlannerAgent", Planned)
    monkeypatch.setattr(
        planner,
        "SemanticReviewService",
        lambda: SemanticReviewService(gateway=RecordingGateway([reply])),
    )
    monkeypatch.setattr(graph, "data_node", lambda _state: data or {})
    for name in ("knowledge_node", "reviewer_node"):
        monkeypatch.setattr(graph, name, lambda _state: {})
    monkeypatch.setattr(graph, "workflow", graph.build_workflow().compile())
    return graph.run_analysis(QUESTION, user_id=7, **(resume or {}))


PLANNED = AgentOutput(success=True, plan=_output(), points=[DATA, RULE])


def test_the_points_reach_the_result_through_a_plan_review(monkeypatch) -> None:
    result = _run(monkeypatch, PLANNED)
    assert result["points"] == [DATA, RULE]
    assert "points" not in result["plan"]


def test_a_review_that_rewords_the_question_drops_them(monkeypatch) -> None:
    result = _run(monkeypatch, PLANNED, resolved="2025年8月销售额是多少？")
    assert result["points"] is None


def test_a_resume_at_the_plan_review_still_has_them(monkeypatch) -> None:
    resume = {
        "resume_next_node": "planner_semantic_review_node",
        "resume_state": {"plan": PLANNED.plan, "points": PLANNED.points},
    }
    assert _run(monkeypatch, resume=resume)["points"] == [DATA, RULE]
    assert "points" in RESUME_STATE_KEYS


def test_a_new_plan_starts_without_the_last_ones_points() -> None:
    decision = recovery_decision_for_node("planner_node")
    assert decision is not None and "points" in decision.invalidated_state_keys


def test_a_replan_that_does_not_split_leaves_no_old_points(monkeypatch) -> None:
    # Without a data_outcome the router takes its legacy path: an empty result
    # sends the graph back to the Planner once.
    unsplit = AgentOutput(success=True, plan=_output())
    result = _run(monkeypatch, PLANNED, unsplit, data={"data_result": NO_ROWS})
    assert [step["action"] for step in result["loop_history"]] == ["replan", "stop"]
    assert result["points"] is None


def test_an_unsplit_question_adds_no_state(monkeypatch) -> None:
    result = _run(monkeypatch, AgentOutput(success=True, plan=_output()))
    assert "points" not in result
