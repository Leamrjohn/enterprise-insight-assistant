"""提前-1 at the router: one side failing does not fail the whole task."""

import pytest
from app.modules.reporting.composer import compose_report
from app.modules.workflow.lifecycle.publication import answer_result, decide_completion
from app.modules.workflow.orchestration.nodes.smart_router import _smart_router_node
from app.modules.workflow.orchestration.router import choose_next_action


def _outcome(status, code=None, hint="stop"):
    return {"status": status, "error_code": code, "retry_hint": hint}


def _report(**fields):
    return {
        "confirmed_facts": [],
        "document_findings": [],
        "limitations": [{"code": "knowledge_unavailable"}],
        **fields,
    }


def test_a_failed_knowledge_side_keeps_the_confirmed_data():
    state = {
        "plan": {"route": "hybrid"},
        "knowledge_outcome": _outcome("failed", "rag_search_unavailable"),
        "review_result": {"report": _report(confirmed_facts=[{"fact_id": "f"}])},
    }
    step = _smart_router_node(state)
    assert step.update["terminal_result"]["outcome"] == "insufficient_evidence"


def test_a_denied_side_still_stops_the_whole_task():
    state = {
        "plan": {"route": "hybrid"},
        "knowledge_outcome": _outcome("denied", "tool_document_scope_denied"),
        "review_result": {"report": _report(confirmed_facts=[{"fact_id": "f"}])},
    }
    step = _smart_router_node(state)
    assert step.update["terminal_result"]["outcome"] == "failed"


def test_empty_data_does_not_hide_a_retryable_document_error():
    state = {
        "plan": {"route": "hybrid"},
        "data_outcome": _outcome("no_matching_records"),
        "knowledge_outcome": _outcome(
            "retryable_error", "rag_retrieval_failed", "retry"
        ),
    }
    assert choose_next_action(state)[0] == "retry_knowledge"


def test_empty_data_still_wins_over_a_failed_document_side():
    state = {
        "plan": {"route": "hybrid"},
        "data_outcome": _outcome("no_matching_records"),
        "knowledge_outcome": _outcome("failed", "rag_search_unavailable"),
    }
    assert choose_next_action(state) == ("stop", "no_matching_records")


@pytest.mark.parametrize(
    "code",
    [
        "invalid_result_shape",
        "insufficient_schema",
        "query_contract_missing",
    ],
)
def test_a_data_question_without_enough_evidence_is_unanswered_not_failed(code):
    """W2-1, #271: ('华东', None), a missing field: cannot answer, not a crash."""
    data = {"status": "insufficient_evidence", "error_code": code}
    state = {
        "plan": {"route": "data_only"},
        "data_result": data,
        "data_outcome": _outcome("insufficient_evidence", code),
        "final_answer": "当前可用数据不足以回答该问题。",
    }
    assert choose_next_action(state) == ("stop", "data_insufficient")
    terminal = _smart_router_node(state).update["terminal_result"]
    report = compose_report(data_result=data, knowledge_result={}, route="data_only")
    decision = decide_completion(
        final_answer=state["final_answer"],
        terminal_outcome=terminal["outcome"],
        terminal_reason=terminal["reason"],
        review_status="partial",
        report=report,
        company_id=1,
        data_result=data,
    )
    assert decision.task_status == "incomplete"
    answer = answer_result(
        decision=decision, outcome=terminal["outcome"], report=report, data_result=data
    )
    assert answer is not None and answer["kind"] == "cannot_answer"


def test_a_broken_data_query_still_fails_a_data_question():
    code = "sql_generation_permanent_error"
    state = {
        "plan": {"route": "data_only"},
        "data_result": {"status": "failed", "error_code": code},
        "data_outcome": _outcome("failed", code),
    }
    assert choose_next_action(state) == ("stop", "data_failed")
