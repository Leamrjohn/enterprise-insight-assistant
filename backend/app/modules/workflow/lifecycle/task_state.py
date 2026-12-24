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
    "needs_clarification": frozenset(),
    "waiting_user": frozenset(),
}


def require_task_transition(current: str, target: str) -> None:
    if target not in TASK_TRANSITIONS.get(current, frozenset()):
        raise ValueError(f"invalid analysis task transition: {current} -> {target}")
