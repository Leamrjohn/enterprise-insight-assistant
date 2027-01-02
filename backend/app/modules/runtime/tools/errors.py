"""T2: every tool error code belongs to exactly one class, and the class decides
what happens next.  This table is the only place a code is classified."""

from enum import StrEnum
from typing import Literal

ToolStatus = Literal["ok", "empty", "failed"]
Outcome = Literal["ok", "repairable", "denied", "exhausted", "unavailable", "finish"]
FailureCategory = Literal[
    "transient",
    "invalid_input",
    "permission_or_circuit",
    "corrupted",
]


class ErrorClass(StrEnum):
    CALLER = "caller_error"  # The request was wrong: hand it back to be fixed.
    DENIED = "denied"  # Permission or scope: stop at once, never retry.
    INFRA = "infra_error"  # A dependency failed: retry, count toward the breaker.
    EXHAUSTED = "exhausted"  # A tool budget ran out: end this loop.
    TASK_STOP = "task_stop"  # Cancelled or model budget spent: let it propagate.
    # Decision 33 (codex #2157): deployment set-up is wrong (e.g. a missing grant).
    # Never retried or counted by the breaker, never handed to the model, and not a
    # denial, so only this side is dropped.
    CONFIG = "config_error"


ERROR_CLASSES: dict[str, ErrorClass] = {
    # Runtime authorization and scope (ToolRuntime._deny).
    "tool_not_allowlisted": ErrorClass.DENIED,
    "tool_schema_unregistered": ErrorClass.DENIED,
    "tool_company_scope_missing": ErrorClass.DENIED,
    "tool_company_scope_denied": ErrorClass.DENIED,
    "tool_current_authorization_denied": ErrorClass.DENIED,
    "tool_document_scope_denied": ErrorClass.DENIED,
    "tool_document_current_authorization_denied": ErrorClass.DENIED,
    "tool_task_missing": ErrorClass.DENIED,
    "data_source_not_allowed": ErrorClass.DENIED,
    # N-13: the fixed query needs a column an admin closed; asking again cannot help.
    "template_query_not_registered": ErrorClass.DENIED,
    "tool_context_signature_invalid": ErrorClass.DENIED,
    "tool_context_expired": ErrorClass.DENIED,
    # The caller's own request.
    "tool_input_schema_invalid": ErrorClass.CALLER,
    "tool_arguments_not_json": ErrorClass.CALLER,
    "tool_arguments_invalid": ErrorClass.CALLER,
    "tool_result_too_large": ErrorClass.CALLER,
    "tool_unknown": ErrorClass.CALLER,
    "tool_parallel_write_not_allowed": ErrorClass.CALLER,
    "tool_call_duplicate": ErrorClass.CALLER,
    "result_unknown": ErrorClass.CALLER,
    "result_offset_out_of_range": ErrorClass.CALLER,
    "sql_input_missing": ErrorClass.CALLER,
    "sql_validation_error": ErrorClass.CALLER,
    "sql_semantic_error": ErrorClass.CALLER,
    # A timeout is usually the statement's fault, so the model is asked to fix it.
    "sql_statement_timeout": ErrorClass.CALLER,
    # Decision 33: the database refused the statement itself (SQLSTATE 22/42xxx).
    "sql_statement_rejected": ErrorClass.CALLER,
    # Decision 33: the database account lacks a grant (SQLSTATE 42501).
    "business_db_permission_denied": ErrorClass.CONFIG,
    "rag_input_missing": ErrorClass.CALLER,
    "rag_validity_window_invalid": ErrorClass.CALLER,
    "template_query_invalid_request": ErrorClass.CALLER,
    # Dependencies, and configuration or code no rewording can fix.
    "business_db_execution_failed": ErrorClass.INFRA,
    "rag_search_unavailable": ErrorClass.INFRA,
    "rag_retrieval_failed": ErrorClass.INFRA,
    "local_embedding_failed": ErrorClass.INFRA,
    "local_rerank_failed": ErrorClass.INFRA,
    "template_query_execution_failed": ErrorClass.INFRA,
    "template_query_not_implemented": ErrorClass.INFRA,
    "sql_timeout_policy_invalid": ErrorClass.INFRA,
    "rag_timeout_policy_invalid": ErrorClass.INFRA,
    "mcp_transport_unavailable": ErrorClass.INFRA,
    "mcp_response_malformed": ErrorClass.INFRA,
    "tool_call_timeout": ErrorClass.INFRA,
    "tool_rate_limited": ErrorClass.INFRA,
    "tool_circuit_open": ErrorClass.INFRA,
    "tool_runtime_unexpected_error": ErrorClass.INFRA,
    "tool_handler_failed": ErrorClass.INFRA,
    "tool_output_contract_invalid": ErrorClass.INFRA,
    # Budgets.
    "tool_budget_exhausted": ErrorClass.EXHAUSTED,
    "model_budget_exhausted": ErrorClass.TASK_STOP,
    "member_monthly_budget_exhausted": ErrorClass.TASK_STOP,
    "company_monthly_budget_exhausted": ErrorClass.TASK_STOP,
    "monthly_budget_exhausted": ErrorClass.TASK_STOP,
    "task_cancelled": ErrorClass.TASK_STOP,
    # N-2: another worker owns the task now; this one stops.
    "execution_fence_lost": ErrorClass.TASK_STOP,
}


def classify(code: str | None) -> ErrorClass:
    """The class of a failed tool call's error code.

    A missing or unregistered code is treated as INFRA: a failure nobody named
    must not be handed back to the model as if it could fix it.
    """
    return ERROR_CLASSES.get(code or "", ErrorClass.INFRA)


_CORRUPTED_CODES = frozenset({"mcp_response_malformed", "tool_output_contract_invalid"})


def classify_failure_category(code: str | None) -> FailureCategory:
    """Map an error code to the 4 user/model failure buckets (A4)."""
    if code in _CORRUPTED_CODES:
        return "corrupted"
    if code == "tool_circuit_open":
        return "permission_or_circuit"
    error_class = classify(code)
    if error_class is ErrorClass.CALLER:
        return "invalid_input"
    if error_class in (
        ErrorClass.DENIED,
        ErrorClass.CONFIG,
        ErrorClass.EXHAUSTED,
        ErrorClass.TASK_STOP,
    ):
        return "permission_or_circuit"
    return "transient"
