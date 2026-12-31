"""W1-1 (minimal): what kind of failure a node's error code is.

Four kinds, enough for the router and publication to keep the other side's
answer when one side fails (提前-1):

- ``source_failed``: this side produced nothing usable (dependency down, model
  output unusable, context too long); the other side may still answer.
- ``denied``: permission or scope; never retried, never worked around.
- ``insufficient_evidence``: the side ran but its evidence cannot support an
  answer (no schema for it, metric contract does not fit, no supported claim).
- ``timeout``: a deadline ran out on this side.

Tool codes keep their class in ``runtime.tools.errors``; this table only adds
the codes nodes produce themselves.  A test fails on any code a node emits
that neither table knows (tests/unit/workflow/test_failure_kinds.py).
"""

from typing import Literal

from app.modules.runtime.tools.errors import ERROR_CLASSES, ErrorClass

FailureKind = Literal["source_failed", "denied", "insufficient_evidence", "timeout"]

NODE_FAILURE_KINDS: dict[str, FailureKind] = {
    # Data side.
    "data_attempt_budget_exhausted": "source_failed",
    "sql_generation_invalid_output": "source_failed",
    "sql_generation_permanent_error": "source_failed",
    "sql_generation_retryable_error": "source_failed",
    "sql_semantic_review_failed": "source_failed",
    # Too long to review is a failure of this side, never a question back.
    "sql_context_budget_exceeded": "source_failed",
    "sql_review_context_budget_exceeded": "source_failed",
    "insufficient_schema": "insufficient_evidence",
    "sql_semantic_unsupported": "insufficient_evidence",
    "query_contract_missing": "insufficient_evidence",
    "query_contract_incomplete": "insufficient_evidence",
    "query_contract_out_of_scope": "insufficient_evidence",
    "metric_contract_incomplete": "insufficient_evidence",
    "metric_contract_insufficient": "insufficient_evidence",
    "metric_contract_irrelevant": "insufficient_evidence",
    # An answer, as knowledge_confirmed_none is; the router and coverage read the code.
    "no_matching_records": "insufficient_evidence",
    # Knowledge side.
    "knowledge_invalid_output": "source_failed",
    "knowledge_retrieval_failed": "source_failed",
    "knowledge_answer_context_budget_exceeded": "source_failed",
    "knowledge_support_context_budget_exceeded": "source_failed",
    "knowledge_no_supported_claim": "insufficient_evidence",
    "knowledge_explicit_empty_citations": "insufficient_evidence",
    # Issue #276: checked to the end, and the documents say nothing about it.
    "knowledge_confirmed_none": "insufficient_evidence",
    # Decision 55 item 8: the answer is kept, but its check did not finish.
    "knowledge_support_unverified": "source_failed",
    # W0-5: the task stopped before the document side was reviewed.
    "knowledge_stopped_early": "source_failed",
    "insufficient_evidence": "insufficient_evidence",
    # Planning and review.
    "planner_context_budget_exceeded": "source_failed",
    "planner_invalid_output": "source_failed",
    "planner_model_permanent_error": "source_failed",
    "planner_model_retryable_error": "source_failed",
    "planner_unexpected_error": "source_failed",
    "planner_intent_contract_missing": "source_failed",
    "semantic_review_failed": "source_failed",
    "reviewer_context_missing": "source_failed",
    "reviewer_evidence_combination_unsupported": "source_failed",
    # Tool loop stop reason.
    "limit_reached": "source_failed",
    # Deadlines.
    "sql_statement_timeout": "timeout",
    "provider_timeout": "timeout",
}


def failure_kind(error_code: str | None) -> FailureKind | None:
    """The kind of a node failure; None when the whole task stops instead
    (cancelled, model budget spent, lease lost) or for an unknown code."""
    if not error_code:
        return None
    kind = NODE_FAILURE_KINDS.get(error_code)
    if kind is not None:
        return kind
    error_class = ERROR_CLASSES.get(error_code)
    if error_class is None or error_class is ErrorClass.TASK_STOP:
        return None
    return "denied" if error_class is ErrorClass.DENIED else "source_failed"
