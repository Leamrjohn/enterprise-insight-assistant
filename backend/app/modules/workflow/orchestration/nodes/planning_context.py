"""The one place workflow nodes read what the system remembers (decision 50).

Five sources: recent messages with the regex-found constraints, the
conversation state, the conversation summary, long-term memories and core
memory.  Later nodes get the plan's fields, or a yes/no answer from here.
"""

from dataclasses import dataclass

from app.core.config.snapshot import runtime_settings
from app.modules.analysis.planner.facts import mentions_time
from app.modules.conversations.state import DEPTH_SNAPSHOT_KEY, STATE_SNAPSHOT_KEY
from app.modules.conversations.summary import SUMMARY_SNAPSHOT_KEY
from app.modules.workflow.orchestration.state import WorkflowState

_FROZEN_KEYS = frozenset({DEPTH_SNAPSHOT_KEY, STATE_SNAPSHOT_KEY, SUMMARY_SNAPSHOT_KEY})


def _conversation(state: WorkflowState) -> dict | None:
    """The history the Planner reads; the frozen state and summary are never part of it.

    enforce swaps the regex constraints for the extracted state, as the
    long-conversation evaluation does; shadow and off leave them as they were.
    Regex constraints said before the state started tracking (history imported,
    or older than the mode) are not in the state, so they stay beside it.
    """
    context = state.get("conversation_context")
    if not context or not _FROZEN_KEYS.intersection(context):
        return context
    # A snapshot frozen before this field existed: the state saw everything.
    since = (context.get(STATE_SNAPSHOT_KEY) or {}).get("tracked_since_message_id", 0)
    context = {k: v for k, v in context.items() if k not in _FROZEN_KEYS}
    extracted = state.get("conversation_state")
    if (
        runtime_settings().conversation_state_mode == "enforce"
        and extracted is not None
    ):
        untracked = [
            c
            for c in context.pop("standing_constraints", None) or []
            if c["id"] < since
        ]
        if untracked:
            context["standing_constraints"] = untracked
        context["conversation_state"] = extracted
    return context


def _history_summary(state: WorkflowState) -> list[str] | None:
    """C9c: the summary frozen at task creation, sent only in enforce."""
    if runtime_settings().conversation_summary_mode != "enforce":
        return None
    frozen = (state.get("conversation_context") or {}).get(SUMMARY_SNAPSHOT_KEY)
    return (frozen or {}).get("items") or None


@dataclass(frozen=True)
class PlanningContext:
    """Everything remembered that may reach the model that plans."""

    # Recent messages, the constraints older than them and, in enforce, the state.
    conversation_context: dict | None
    history_summary: list[str] | None
    planner_memory: list[dict]
    core_memory: str | None


def planning_context(state: WorkflowState) -> PlanningContext:
    return PlanningContext(
        conversation_context=_conversation(state),
        history_summary=_history_summary(state),
        planner_memory=state.get("planner_memory") or [],
        core_memory=state.get("core_memory"),
    )


def remembers_a_period(state: WorkflowState) -> bool:
    """Whether anything said earlier limits the time.

    Reads the raw sources in every mode: a period the Planner is not shown
    (shadow) must still stop a query over the whole history.
    """
    context = state.get("conversation_context") or {}
    conversation_state = (
        state.get("conversation_state") or context.get("conversation_state") or {}
    )
    return "period" in (conversation_state.get("constraints") or {}) or any(
        # "以后只看华东" says when the rule starts, not which data to read.
        mentions_time(item["content"].replace("以后", "").replace("今后", ""))
        for item in context.get("standing_constraints") or []
    )
