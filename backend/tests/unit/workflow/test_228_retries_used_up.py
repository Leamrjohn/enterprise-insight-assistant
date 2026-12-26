"""Issue 228: a document search that keeps failing, run through the real graph.

Only the search is faked; the knowledge, reviewer and router nodes are real.
"""

import pytest
from app.modules.analysis.agent_protocol import AgentOutput
from app.modules.reporting.schemas import FinalAnalysisReport
from app.modules.workflow.lifecycle.publication import (
    CompletionDecision,
    decide_completion,
)
from app.modules.workflow.orchestration import nodes
from app.modules.workflow.orchestration.graph import build_workflow
from app.modules.workflow.orchestration.nodes import smart_router

READY_DATA = {
    "status": "ready",
    "evidence": [{"purpose": "查询销售额", "columns": ["销售额"], "rows": [[100]]}],
}


@pytest.fixture
def searches(monkeypatch) -> list[str]:
    calls: list[str] = []

    class FailingKnowledgeAgent:
        def __init__(self, **_kwargs):
            pass

        def run(self, input):
            calls.append(input.question)
            return AgentOutput(
                success=False,
                error="文档检索失败",
                error_code="knowledge_retrieval_failed",
            )

    monkeypatch.setattr(nodes.knowledge, "KnowledgeAgent", FailingKnowledgeAgent)
    return calls


def _run(route: str, data_result: dict | None) -> tuple[dict, CompletionDecision]:
    """The terminal result the graph wrote and the completion it leads to."""
    state = (
        build_workflow()
        .compile()
        .invoke(
            {
                "question": "销售额是多少？",
                "user_id": 1,
                "plan": {"action": "analyze", "route": route},
                "data_result": data_result,
                "resume_next_node": "knowledge_node",
                "external_retry_count": 0,
                "max_external_retries": 2,
            }
        )
    )
    review = state.get("review_result") or {}
    report = review.get("report")
    decision = decide_completion(
        final_answer=state.get("final_answer"),
        terminal_outcome=state["terminal_result"]["outcome"],
        terminal_reason=state["terminal_result"]["reason"],
        review_status=review.get("review_status"),
        report=FinalAnalysisReport.model_validate(report) if report else None,
        company_id=1,
        data_result=data_result,
    )
    return state["terminal_result"], decision


def test_a_failed_search_without_an_answer_ends_as_failed(searches) -> None:
    terminal, decision = _run("knowledge_only", None)

    # Decision 23: the retry brought back the same failure, so it is not repeated.
    assert len(searches) == 2
    assert decision.task_status == "failed"
    assert terminal == {
        "outcome": "failed",
        "reason": "repeated_failure",
        "rejected_by": "retryable_knowledge_failure",
    }


def test_a_retry_the_budget_cannot_pay_for_also_ends_as_failed(
    searches, monkeypatch
) -> None:
    monkeypatch.setattr(smart_router, "retry_round_fits", lambda calls, tokens: False)
    terminal, decision = _run("knowledge_only", None)

    assert len(searches) == 1
    assert decision.task_status == "failed"
    assert terminal["outcome"] == "failed"
    assert terminal["reason"] == "retry_budget_insufficient"


def test_a_failed_search_keeps_the_answer_the_data_gave(searches) -> None:
    terminal, decision = _run("hybrid", READY_DATA)

    assert len(searches) == 2
    # #235: a partial answer says so, as a non-retryable failed side already does.
    assert terminal["outcome"] == "insufficient_evidence"
    assert decision.task_status == "completed"
    assert decision.publication == "published_partial"


@pytest.mark.parametrize("rejected", ["data", "knowledge"])
def test_235_a_blocked_retry_with_only_an_explanation_is_not_completed(
    rejected,
) -> None:
    failed = {
        "status": "retryable_error",
        "error_code": "business_db_execution_failed",
        "retry_hint": "retry",
    }
    state = {
        "plan": {"route": f"{rejected}_only"},
        f"{rejected}_outcome": failed,
        "final_answer": "本次没有查到可用结果。",
        "external_retry_count": 2,
    }
    terminal = smart_router._smart_router_node(state).update["terminal_result"]
    decision = decide_completion(
        final_answer=state["final_answer"],
        terminal_outcome=terminal["outcome"],
        terminal_reason=terminal["reason"],
        review_status="partial",
        report=None,
        company_id=1,
    )

    assert decision.task_status == "incomplete"
    assert terminal["outcome"] == "insufficient_evidence"
