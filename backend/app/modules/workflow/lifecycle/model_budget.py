"""Server-owned, task-frozen model budget policy."""

from decimal import Decimal
from typing import TYPE_CHECKING

from app.modules.runtime.context.policies.content_check import (
    CONTENT_CHECK,
    CONTENT_CHECK_MAX_CALLS,
)
from app.modules.runtime.context.policies.review import SEMANTIC_REVIEW_MAX_CALLS
from app.modules.runtime.context.policies.state_extract import (
    STATE_EXTRACT,
    STATE_EXTRACT_MAX_CALLS,
)
from app.modules.runtime.context.policies.summary import SUMMARY, SUMMARY_MAX_CALLS
from app.modules.runtime.context.policies.unfinished_explanation import (
    UNFINISHED_EXPLANATION,
    UNFINISHED_EXPLANATION_MAX_CALLS,
)

if TYPE_CHECKING:
    from app.core.settings import Settings


def configured_model_budget(
    settings: "Settings",
    *,
    state_extract: bool = False,
    summary: bool = False,
    unfinished_explanation: bool = False,
    content_check: bool = False,
) -> dict[str, int | str]:
    """Build the JSON-safe budget copied into every newly created task.

    The client never supplies these values.  Persisting the complete policy at
    creation prevents later settings edits from loosening an already admitted
    task's limits.
    """
    maximum_cost = Decimal(settings.analysis_task_model_max_cost)
    budget: dict[str, int | str] = {
        "max_calls": settings.analysis_task_model_max_calls,
        "max_calls_per_node": settings.analysis_task_model_max_calls_per_node,
        "max_repairs": settings.analysis_task_model_max_repairs,
        "max_total_tokens": settings.analysis_task_model_max_total_tokens,
        "max_cost": format(maximum_cost, "f"),
        "semantic_review_max_calls": SEMANTIC_REVIEW_MAX_CALLS,
    }
    if state_extract:
        # M7c: a task that froze a conversation state gets one extraction call
        # of its own, so the answer path keeps all of max_calls.  Its tokens
        # are added on top; the cost limit stays the one safety ceiling.
        budget["state_extract_max_calls"] = STATE_EXTRACT_MAX_CALLS
        budget["max_total_tokens"] = (
            int(budget["max_total_tokens"])
            + STATE_EXTRACT.budget_tokens
            + settings.llm_max_output_tokens
        )
    if summary:
        # C9: the same for the summary made after the task is published.
        budget["summary_max_calls"] = SUMMARY_MAX_CALLS
        budget["max_total_tokens"] = (
            int(budget["max_total_tokens"])
            + SUMMARY.budget_tokens
            + settings.llm_max_output_tokens
        )
    if unfinished_explanation:
        # W4-4 (#325): kept in its own call and token keys so work nodes cannot
        # spend it (nor count it in retry_round_fits / remaining_model_budget),
        # and a task stopped by max_total_tokens can still explain itself.
        budget["unfinished_explanation_max_calls"] = UNFINISHED_EXPLANATION_MAX_CALLS
        budget["unfinished_explanation_max_tokens"] = (
            UNFINISHED_EXPLANATION_MAX_CALLS
            * (UNFINISHED_EXPLANATION.budget_tokens + settings.llm_max_output_tokens)
        )
    if content_check:
        # Post-task content check keeps dedicated call and token pools.
        budget["content_check_max_calls"] = CONTENT_CHECK_MAX_CALLS
        budget["content_check_max_tokens"] = CONTENT_CHECK_MAX_CALLS * (
            CONTENT_CHECK.budget_tokens + settings.llm_max_output_tokens
        )
    return budget
