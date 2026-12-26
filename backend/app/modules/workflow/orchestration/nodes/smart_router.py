"""智能路由节点。"""

from app.core.config.snapshot import runtime_settings
from app.core.settings import get_settings
from app.modules.analysis.planner.assumptions import planner_feedback
from app.modules.reporting.schemas import has_gaps
from app.modules.runtime.context.policies.review import SEMANTIC_REVIEW_NODE
from app.modules.runtime.model_governance import (
    frozen_max_output_tokens,
    retry_round_fits,
    task_call_sizes,
)
from app.modules.workflow.lifecycle.recovery import (
    RETRY_BUDGET_INSUFFICIENT,
    recovery_decision_for_node,
)
from app.modules.workflow.orchestration.node_runner import NodeStep, run_node
from app.modules.workflow.orchestration.router import (
    MAX_EXTERNAL_RETRIES,
    build_feedback,
    choose_next_action,
    failure_fingerprint,
)
from app.modules.workflow.orchestration.state import WorkflowState

RETRY_COUNT_EXHAUSTED = "external_retry_budget_exhausted"
REPEATED_FAILURE = "repeated_failure"
# A round the router wanted to retry but could not: it was rejected, so it
# must never publish as completed (decide_completion reads these reasons).
BLOCKED_RETRY_REASONS = frozenset(
    {RETRY_BUDGET_INSUFFICIENT, RETRY_COUNT_EXHAUSTED, REPEATED_FAILURE}
)
# shortcut: one round's cost per node, measured on p3b-default-v9-r1: calls per
# round (data 2, knowledge 2, planner/reviewer 1) and p90 tokens per call
# (model_call_records, task 5050-5440); recount if a node's repair loop changes.
_ROUND_CALLS = {"planner": 1, "data": 2, "knowledge": 2, "reviewer": 1}
_TOKENS_PER_CALL = {
    "planner": 2800,
    "semantic_review": 3000,
    "data": 2900,
    "knowledge": 2400,
    "reviewer": 3200,
}
_DATA_ROUTES = frozenset({"data_only", "hybrid"})
_KNOWLEDGE_ROUTES = frozenset({"knowledge_only", "hybrid"})


def _round_calls(action: str, state: WorkflowState) -> dict[str, int]:
    """The answer calls the retry this action starts needs, per node."""
    route = (state.get("plan") or {}).get("route")
    if action == "retry_reviewer":
        nodes = ["reviewer"]
    elif action == "retry_data":
        # Recovery from data_node drops knowledge_result; hybrid reruns it.
        nodes = ["data", *(["knowledge"] if route == "hybrid" else []), "reviewer"]
    elif action == "retry_knowledge":
        nodes = ["knowledge", "reviewer"]
    else:  # replan reruns planning and every source the plan's route uses
        nodes = [
            "planner",
            *(["data"] if route in _DATA_ROUTES else []),
            *(["knowledge"] if route in _KNOWLEDGE_ROUTES else []),
            "reviewer",
        ]
    return {node: _ROUND_CALLS[node] for node in nodes}


# Nodes whose round may run one semantic review (plan, SQL, evidence review):
# those tokens share the task ceiling even though the calls have an allowance.
_REVIEWED_NODES = frozenset({"planner", "data", "reviewer"})


def _round_tokens(calls: dict[str, int]) -> int:
    """Conservative tokens for the round, including its semantic reviews."""
    reviews = sum(1 for node in calls if node in _REVIEWED_NODES)
    return reviews * _TOKENS_PER_CALL["semantic_review"] + sum(
        _TOKENS_PER_CALL[node] * n for node, n in calls.items()
    )


def _measured_round_tokens(calls: dict[str, int], state: WorkflowState) -> int:
    """W3-2: the round sized by this task's own calls, the table where there are none.

    The SQL and evidence reviews are already among the data and reviewer calls;
    only the plan review comes on top.
    """
    sizes = task_call_sizes()

    def per_call(node: str) -> int:
        table, seen = _TOKENS_PER_CALL[node], sizes.get(node)
        if seen is None:
            return table
        # Below the table only on a whole round.  Never for the Reviewer, whom a
        # retry shows evidence it has not read yet, nor for the plan review, whose
        # node the action loop's SQL reviews share.
        if (
            node in ("reviewer", SEMANTIC_REVIEW_NODE)
            or seen.calls < _ROUND_CALLS[node]
        ):
            return max(table, seen.most_tokens)
        return seen.most_tokens

    tokens = sum(per_call(node) * n for node, n in calls.items())
    if "planner" in calls and state.get("semantic_review_enabled"):
        tokens += per_call(SEMANTIC_REVIEW_NODE)
    # The last call must fit as reserved, not as used, or the round is lost.
    output = frozen_max_output_tokens(get_settings().llm_max_output_tokens)
    return tokens + max([output, *(seen.most_returned for seen in sizes.values())])


def _keeps_other_side(state: WorkflowState, reason: str) -> bool:
    """提前-1: a mixed question whose one side failed still answers from the
    other side's reviewed evidence (findings for data, facts for documents)."""
    report = (state.get("review_result") or {}).get("report") or {}
    kept = {"data_failed": "document_findings", "knowledge_failed": "confirmed_facts"}
    return (
        reason in kept
        and (state.get("plan") or {}).get("route") == "hybrid"
        and has_gaps(report.get("limitations") or [])
        and bool(report.get(kept[reason]))
    )


def _smart_router_node(state: WorkflowState) -> NodeStep:
    """Bounded policy engine: choose a node from typed execution state only."""
    action, reason = choose_next_action(state)
    retries = state.get("external_retry_count", 0)
    maximum = state.get("max_external_retries", MAX_EXTERNAL_RETRIES)
    rejected_by = reason
    fingerprint = (
        failure_fingerprint(state, action, reason) if action != "stop" else None
    )
    if action != "stop" and retries >= maximum:
        action, reason = "stop", RETRY_COUNT_EXHAUSTED
    # Decision 23: a retry that brought back the very same failure is not repeated.
    if action != "stop" and any(
        step.get("failure_fingerprint") == fingerprint
        for step in state.get("loop_history") or []
    ):
        action, reason = "stop", REPEATED_FAILURE
    # P1: a retry the model budget cannot finish only fails later and loses
    # this round's result, so stop now instead.
    if action != "stop":
        calls = _round_calls(action, state)
        tokens = (
            _measured_round_tokens(calls, state)
            if runtime_settings().retry_estimate_from_usage_enabled
            else _round_tokens(calls)
        )
        if not retry_round_fits(calls, tokens):
            action, reason = "stop", RETRY_BUDGET_INSUFFICIENT

    history = [
        *(state.get("loop_history") or []),
        {
            "attempt": retries,
            "action": action,
            "reason": reason,
            "data_status": (state.get("data_result") or {}).get("status"),
            "knowledge_status": (state.get("knowledge_result") or {}).get("status"),
            # Kept here because the history survives a new plan and a crash.
            **({"failure_fingerprint": fingerprint} if fingerprint else {}),
        },
    ]
    if action == "stop":
        existing_terminal = state.get("terminal_result") or {}
        if reason in BLOCKED_RETRY_REASONS:
            # This round was rejected; never let it publish as completed.
            # Data that asked for a repair, or a data or document side that could
            # not be retried behind an answer, is insufficient evidence; a failed
            # validation keeps its outcome and decide_completion makes it partial.
            # Without any answer the outcome below is failed, as decide_completion says.
            existing_terminal = {
                **existing_terminal,
                "reason": reason,
                "rejected_by": rejected_by,
            }
            if rejected_by.startswith("data") or (
                state.get("final_answer")
                and rejected_by
                in {
                    "retryable_data_failure",
                    "retryable_knowledge_failure",
                    "knowledge_repairable_error",
                }
            ):
                existing_terminal["outcome"] = "insufficient_evidence"
        outcome = existing_terminal.get("outcome") or (
            "insufficient_evidence"
            if reason
            in {
                "knowledge_insufficient",
                "evidence_exhausted",
                "data_insufficient",
                "no_matching_records",
            }
            or _keeps_other_side(state, reason)
            else "failed"
            if reason == "non_retryable_or_unknown_failure"
            or reason.endswith(("_denied", "_failed"))
            or (reason in BLOCKED_RETRY_REASONS and not state.get("final_answer"))
            else "completed"
        )
        return NodeStep(
            next_node=None,
            update={
                "routing_action": action,
                "loop_stop_reason": reason,
                "loop_history": history,
                "terminal_result": {
                    **existing_terminal,
                    "outcome": outcome,
                    "reason": existing_terminal.get("reason", reason),
                },
            },
        )

    feedback = build_feedback(state, action, reason)
    assumptions = state.get("assumptions")
    if action == "replan" and assumptions and runtime_settings().plan_period_enabled:
        # Kept in the feedback: a new plan clears "assumptions", also on a resume.
        feedback = {**(feedback or {}), **planner_feedback(assumptions[0])}
    failed_node = {
        "retry_data": "data_node",
        "retry_knowledge": "knowledge_node",
        "retry_reviewer": "reviewer_node",
        "replan": "planner_node",
    }[action]
    outcome_key = {
        "retry_data": "data_outcome",
        "retry_knowledge": "knowledge_outcome",
        "retry_reviewer": "reviewer_outcome",
        "replan": "planner_outcome",
    }[action]
    outcome = state.get(outcome_key)
    error_code = (
        feedback.get("error_code")
        if isinstance(feedback, dict) and feedback.get("error_code")
        else outcome.get("error_code")
        if isinstance(outcome, dict) and outcome.get("error_code")
        else reason
    )
    decision = recovery_decision_for_node(failed_node)
    assert decision is not None
    updates = {
        "routing_action": action,
        "routing_feedback": feedback,
        "retry_context": {
            "failed_node": failed_node,
            "error_code": error_code,
            "retry_number": retries + 1,
            "recovery_mode": decision.mode,
        },
        "external_retry_count": retries + 1,
        "loop_history": history,
    }
    updates.update({key: None for key in decision.invalidated_state_keys})
    if action == "replan":
        updates["empty_result_replanned"] = state.get("empty_result_replanned") or (
            reason == "empty_result_scope_check"
        )
    return NodeStep(
        next_node=decision.resume_node,
        update=updates,
    )


smart_router_node = run_node(
    "smart_router_node", "composing_report", _smart_router_node
)
