"""提前-1 at the router: one side failing does not fail the whole task."""

from app.modules.workflow.orchestration.nodes.smart_router import _smart_router_node
from app.modules.workflow.orchestration.router import choose_next_action


def _outcome(status, code=None, hint="stop"):
    return {"status": status, "error_code": code, "retry_hint": hint}


def _report(**fields):
    return {
        "status": "partial",
        "confirmed_facts": [],
        "document_findings": [],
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
