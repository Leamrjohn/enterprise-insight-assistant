"""The only allowed AnalysisTask status transitions."""

TASK_TRANSITIONS: dict[str, frozenset[str]] = {
    "queued": frozenset({"running", "cancelled"}),
    # failed: delivery dead letter, the task never reached a Worker again.
    "retrying": frozenset({"running", "cancelled", "failed"}),
    "running": frozenset(
        {
            "retrying",
            "awaiting_review",
            "completed",
            "partial",
            "incomplete",
            "failed",
            "cancelled",
            "waiting_user",
        }
    ),
    # Decision 42 step 2a-1: a rejected draft is incomplete, not partial.
    "awaiting_review": frozenset({"queued", "partial", "incomplete"}),
    "completed": frozenset(),
    "partial": frozenset(),
    "incomplete": frozenset(),
    "failed": frozenset(),
    "cancelled": frozenset(),
    # #262: a question back is completed once the user answers it.
    "needs_clarification": frozenset({"completed"}),
    # W4-3 (#341): only a task that waits for budget goes on, or wraps up; it is
    # incomplete when its request for more is rejected or gets no answer.
    "waiting_user": frozenset({"queued", "incomplete", "completed"}),
}


def require_task_transition(current: str, target: str) -> None:
    if target not in TASK_TRANSITIONS.get(current, frozenset()):
        raise ValueError(f"invalid analysis task transition: {current} -> {target}")
