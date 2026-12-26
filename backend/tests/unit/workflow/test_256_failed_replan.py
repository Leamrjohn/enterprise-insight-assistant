"""Issue #256: a new plan that cannot be made must not cost the reviewed answer.

The graph and the Planner's context budget are real; no model is reached.
"""

from types import SimpleNamespace

import app.modules.workflow.tasks as analysis_tasks
import pytest
from app.core.exceptions import PermanentModelError
from app.modules.analysis.planner import planning
from app.modules.analysis.planner.planning import (
    CONTEXT_TOO_LONG_TEXT,
    PlannerInputs,
    planner_context,
)
from app.modules.analysis.tool_protocol import Toolset
from app.modules.conversations.service import task_can_retry
from app.modules.runtime.context.engine import ContextBudgetExceeded
from app.modules.workflow.orchestration.graph import run_analysis
from app.modules.workflow.orchestration.nodes import planner as planner_nodes
from app.modules.workflow.orchestration.nodes import reviewer as reviewer_nodes
from app.modules.workflow.orchestration.router import build_feedback

SHORT_DATA = {
    "status": "insufficient_evidence",
    "error_code": "sql_semantic_unsupported",
}


def first_round(chunk_id=7, document_id=1, answer="客户减少采购。") -> dict:
    """A mixed question: the documents answered, the data asks for a new plan."""
    return {
        "plan": {"action": "analyze", "route": "hybrid"},
        "data_result": SHORT_DATA,
        "data_outcome": {
            "status": "repairable_error",
            "output": SHORT_DATA,
            "error_code": SHORT_DATA["error_code"],
            "retry_hint": "repair",
        },
        "knowledge_result": {
            "status": "ready",
            "answer": answer,
            "evidences": [
                {
                    "chunk_id": chunk_id,
                    "document_id": document_id,
                    "content": "客户减少采购。",
                    "score": 0.9,
                }
            ],
        },
    }


def _fits(question: str, **replan) -> bool:
    inputs = PlannerInputs(
        **{**dict.fromkeys(PlannerInputs._fields), **replan},
    )
    try:
        planner_context(question, inputs)
    except ContextBudgetExceeded:
        return False
    return True


def question_at_the_limit() -> str:
    """The longest question the first plan has room for."""
    question = "销售额为什么下降？"
    while _fits(question + "请说明。"):
        question += "请说明。"
    return question


def _run(
    monkeypatch, state: dict, *, question: str | None = None, gateway=None, tools=False
) -> tuple[dict, list[dict]]:
    monkeypatch.setattr(planning, "get_model_gateway", lambda: gateway)
    monkeypatch.setattr(
        reviewer_nodes, "validate_citations", lambda *_a, **_k: (True, [])
    )
    saved = []
    result = run_analysis(
        question or question_at_the_limit(),
        1,
        company_id=3,
        semantic_review_enabled=False,
        tool_runtime=object() if tools else None,
        checkpoint_callback=lambda _node, _next, patch: saved.append(patch),
        resume_next_node="reviewer_node",
        resume_state=state,
    )
    return result, saved


def test_the_replan_is_too_long_and_the_reviewed_answer_is_only_in_a_checkpoint(
    monkeypatch,
):
    question = question_at_the_limit()
    feedback = build_feedback(first_round(), "replan", "data_repairable_error")
    assert _fits(question)
    assert not _fits(question, feedback=feedback)

    result, saved = _run(monkeypatch, first_round())
    assert result["terminal_result"] == {
        "outcome": "failed",
        "stage": "planning",
        "error_code": "planner_context_budget_exceeded",
        "retryable": False,
    }
    assert result["review_result"] is None
    kept = [s for s in saved if s.get("review_result")]
    assert kept[-1]["review_result"]["report"]["document_findings"]


@pytest.mark.parametrize("tools", [False, True], ids=["fixed", "tool-route"])
def test_a_model_that_refuses_the_replan_is_a_planning_failure_not_an_exception(
    monkeypatch, tools
):
    # So the worker ends it in one place, never in its PermanentModelError branch.
    calls = []

    class Refuses:
        def chat(self, *_a, **_k):
            calls.append(1)
            raise PermanentModelError("bad request")

    monkeypatch.setattr(planner_nodes, "model_tools_enabled", lambda _company: tools)
    monkeypatch.setattr(planner_nodes, "build_toolset", lambda *_a: Toolset.of())
    result, _saved = _run(
        monkeypatch,
        first_round(),
        question="销售额为什么下降？",
        gateway=Refuses(),
        tools=tools,
    )
    assert calls
    assert result["terminal_result"] == {
        "outcome": "failed",
        "stage": "planning",
        "error_code": "planner_model_permanent_error",
        "retryable": False,
    }


REPORT = {
    "executive_summary": "客户减少采购。",
    "document_citations": [{"chunk_id": 7, "document_id": 1, "excerpt": "减少采购"}],
    "document_findings": [
        {"finding_id": "d1", "statement": "客户减少采购。", "citation_chunk_ids": [7]}
    ],
    "limitations": [{"code": "x", "message": "缺数据。", "next_step": "重试。"}],
}
EMPTY = {**REPORT, "document_citations": [], "document_findings": []}


@pytest.fixture
def publish(monkeypatch):
    """What the worker saves when the plan failed with this answer text."""

    def run(report, terminal, answer="本次分析暂未完成，请稍后重试。"):
        state = {"final_answer": "旧回答", "review_result": {"report": report}}
        saved = []
        record = SimpleNamespace(
            id=1, company_id=None, data_source_id=None, result_data=None
        )
        for name, value in {
            "latest_reviewed_state": state if report else None,
            "_data_only_state": None,
            "_frozen_allowed_chunk_ids": {7},
        }.items():
            monkeypatch.setattr(
                analysis_tasks, name, lambda *_a, _value=value, **_k: _value
            )
        monkeypatch.setattr(
            analysis_tasks, "_save_workflow_result", lambda *args: saved.append(args[3])
        )
        published = analysis_tasks._publish_after_failed_planning(
            SimpleNamespace(get=lambda *_a: record),
            SimpleNamespace(attempt=SimpleNamespace(task_id=1)),
            {"terminal_result": terminal, "final_answer": answer},
        )
        assert published is bool(saved)
        return saved[0]["terminal_result"]["reason"] if saved else None

    return run


FAILED = {"outcome": "failed", "stage": "planning", "error_code": "planner_x"}


def test_the_reason_says_whether_trying_again_can_help(publish):
    assert publish(REPORT, FAILED) == "planning_failed"
    assert publish(REPORT, FAILED, CONTEXT_TOO_LONG_TEXT) == "planning_too_long"


@pytest.mark.parametrize(
    ("report", "terminal"),
    [
        (None, FAILED),
        (EMPTY, FAILED),
        (REPORT, {"outcome": "failed", "reason": "data_denied"}),
        (REPORT, {"outcome": "needs_clarification"}),
        (REPORT, {}),
    ],
    ids=["first-plan", "no-answer-kept", "not-planning", "asked-back", "no-terminal"],
)
def test_everything_else_ends_as_before(publish, report, terminal):
    assert publish(report, terminal) is None


@pytest.mark.parametrize(
    ("reason", "retryable"), [("planning_failed", True), ("planning_too_long", False)]
)
def test_only_a_plan_that_may_succeed_next_time_offers_a_retry(reason, retryable):
    task = SimpleNamespace(
        status="completed", result_data={"publication": {"reason_code": reason}}
    )
    assert task_can_retry(task) is retryable
