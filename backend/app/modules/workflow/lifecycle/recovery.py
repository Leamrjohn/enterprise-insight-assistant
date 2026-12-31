"""Explicit recovery decisions for retrying a workflow node safely."""

from typing import Literal

from pydantic import BaseModel

RecoveryMode = Literal["retry_node", "rerun_downstream"]
# The router wanted another round, but the task's budget could not pay for one.
RETRY_BUDGET_INSUFFICIENT = "retry_budget_insufficient"


class RecoveryDecision(BaseModel):
    """Describe the smallest safe replay boundary after a retryable failure."""

    mode: RecoveryMode
    resume_node: str
    invalidated_state_keys: list[str]


# W1-3a: the one list of graph outputs a checkpoint keeps and a resume
# restores (node_runner, event_fold and graph used to keep three copies).
RESUME_STATE_KEYS: tuple[str, ...] = (
    "conversation_state",
    "state_extraction",
    "plan",
    "planner_result",
    "planner_failure",
    "planner_outcome",
    "data_result",
    "confirmed_facts",
    "knowledge_result",
    "data_outcome",
    "knowledge_outcome",
    "review_result",
    "reviewer_outcome",
    "terminal_result",
    "final_answer",
    "scope_fingerprint",
    "external_retry_count",
    "routing_action",
    "routing_feedback",
    "retry_context",
    "loop_stop_reason",
    "loop_history",
    "empty_result_replanned",
    # W1-3a: the "time assumed by the system" note and suspected data
    # survive a resume; before, they were lost and the report dropped them.
    "assumptions",
    "suspected_data",
    "points",
    # #305: not cleared for a new plan either: a replan looks elsewhere, but what the
    # user left unsaid is still missing.  planner_node writes it on every pass.
    "unclear",
    # W3-8: never invalidated: its attempt_id says whether it is this attempt's own.
    "data_watermark",
    # B3b: kept across resumes and replans so a task falls back to documents at most once.
    "data_fallback",
)

_DOWNSTREAM_OF_PLANNING = [
    "plan",
    "planner_result",
    "planner_failure",
    "planner_outcome",
    "data_result",
    "confirmed_facts",
    "knowledge_result",
    "data_outcome",
    "knowledge_outcome",
    "review_result",
    "reviewer_outcome",
    "terminal_result",
    "final_answer",
    # W1-3a: a new plan starts without the last round's assumption and scope.
    "assumptions",
    "scope_fingerprint",
    "points",
    # Not suspected_data: the worker loads it from the database for the task
    # (antigravity #2013); clearing it would skip the suspected-data review hold.
]

_DECISIONS = {
    "planner_node": RecoveryDecision(
        mode="rerun_downstream",
        resume_node="planner_node",
        invalidated_state_keys=list(_DOWNSTREAM_OF_PLANNING),
    ),
    "planner_semantic_review_node": RecoveryDecision(
        mode="rerun_downstream",
        resume_node="planner_semantic_review_node",
        invalidated_state_keys=[
            "data_result",
            "confirmed_facts",
            "knowledge_result",
            "data_outcome",
            "knowledge_outcome",
            "review_result",
            "reviewer_outcome",
            "terminal_result",
            "final_answer",
        ],
    ),
    "data_node": RecoveryDecision(
        mode="rerun_downstream",
        resume_node="data_node",
        invalidated_state_keys=[
            "data_result",
            "confirmed_facts",
            "knowledge_result",
            "data_outcome",
            "knowledge_outcome",
            "review_result",
            "reviewer_outcome",
            "terminal_result",
            "final_answer",
        ],
    ),
    "knowledge_node": RecoveryDecision(
        mode="rerun_downstream",
        resume_node="knowledge_node",
        invalidated_state_keys=[
            "knowledge_result",
            "knowledge_outcome",
            "review_result",
            "reviewer_outcome",
            "terminal_result",
            "final_answer",
        ],
    ),
    "reviewer_node": RecoveryDecision(
        mode="retry_node",
        resume_node="reviewer_node",
        invalidated_state_keys=[
            "review_result",
            "reviewer_outcome",
            "terminal_result",
            "final_answer",
        ],
    ),
    # W1-3a: every graph node has a decision, so a retry never guesses.
    "state_extract_node": RecoveryDecision(
        mode="rerun_downstream",
        resume_node="state_extract_node",
        invalidated_state_keys=[
            "conversation_state",
            "state_extraction",
            *_DOWNSTREAM_OF_PLANNING,
        ],
    ),
    "action_loop_node": RecoveryDecision(
        mode="rerun_downstream",
        resume_node="action_loop_node",
        invalidated_state_keys=[*_DOWNSTREAM_OF_PLANNING, "loop_stop_reason"],
    ),
    "smart_router_node": RecoveryDecision(
        mode="retry_node",
        resume_node="smart_router_node",
        invalidated_state_keys=["routing_action", "routing_feedback"],
    ),
    "planner_terminal_node": RecoveryDecision(
        mode="retry_node",
        resume_node="planner_terminal_node",
        invalidated_state_keys=["terminal_result", "final_answer"],
    ),
    "planning_failure_node": RecoveryDecision(
        mode="retry_node",
        resume_node="planning_failure_node",
        invalidated_state_keys=["terminal_result", "final_answer"],
    ),
}


def recovery_decision_for_node(node_name: str) -> RecoveryDecision | None:
    """Return an allow-listed recovery policy; never infer graph topology at runtime."""
    return _DECISIONS.get(node_name)


def apply_recovery_decision(state: dict, decision: RecoveryDecision) -> dict:
    """Remove all invalid outputs before a graph resumes from the selected node."""
    resumed = dict(state)
    for key in decision.invalidated_state_keys:
        resumed.pop(key, None)
    return resumed
