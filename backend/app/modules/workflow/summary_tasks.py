"""Summarize the messages that left a conversation's context window (C9).

Requested through the outbox in the transaction that publishes the task, so a
crash or a broker failure redelivers it.  A model call is never repeated, except
once by the main model right after a small model failed (W3-2): when it fails, or
the worker dies after reserving it, the next publish catches up, because
covered_through only moves when a summary is saved.  The call is charged
to the task that requested it, from that task's own summary allowance.
"""

import logging
from dataclasses import dataclass

from app.core.celery_app import celery_app
from app.core.config.snapshot import runtime_settings
from app.core.gateway.base import ModelGateway
from app.core.gateway.factory import get_model_gateway
from app.core.settings import get_settings
from app.db.session import SessionLocal, set_tenant_scope
from app.modules.conversations.models import ConversationMessage
from app.modules.conversations.repository import (
    get_assistant_message_by_task_id,
    history_messages,
)
from app.modules.conversations.review_hold import held_in_conversation
from app.modules.conversations.service import (
    context_window_start,
    summary_window_start,
)
from app.modules.conversations.summarizer import OVER_BUDGET, Summarization, summarize
from app.modules.conversations.summary import (
    complete_through,
    empty_summary,
    load_summary,
    save_summary,
)
from app.modules.conversations.summary_update import (
    apply_summary,
    messages_to_summarize,
    without_gone_sources,
)
from app.modules.runtime.context.policies.summary import SUMMARY
from app.modules.runtime.model_governance import model_call_scope
from app.modules.runtime.model_tiers import gateway_for
from app.modules.runtime.prompts import get_prompt_registry
from app.modules.workflow.delivery.outbox import (
    CONVERSATION_SUMMARY_REQUESTED,
    claim_follow_up_event,
    settle_follow_up_event,
)
from app.modules.workflow.lifecycle.execution_attempt import TaskExecutionAttempt
from app.modules.workflow.models import AnalysisTask
from app.modules.workflow.repository import first_unfinished_reply_id
from sqlalchemy import select
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

# Incremental updates before the summary is rebuilt from all earlier messages.
REWRITE_EVERY = 5
# Messages merged per incremental update; a longer backlog drains over publishes.
MAX_BATCH_MESSAGES = 12


@dataclass
class _Message:
    id: int
    role: str
    content: str | None


def run_summary(db: Session, task_id: int, gateway: ModelGateway) -> str:
    """Update the summary of ``task_id``'s conversation; returns what happened."""
    record = db.get(AnalysisTask, task_id)
    if record is None or record.conversation_id is None or record.company_id is None:
        return "skipped"
    if "summary_max_calls" not in (record.model_budget_snapshot or {}):
        return "skipped"
    attempt = db.execute(
        select(TaskExecutionAttempt)
        .where(TaskExecutionAttempt.task_id == record.id)
        .order_by(TaskExecutionAttempt.id.desc())
        .limit(1)
    ).scalar_one_or_none()
    if attempt is None:
        return "skipped"
    # conversation_summaries has forced RLS; scope to the task's company.
    set_tenant_scope(db, record.company_id)
    loaded = load_summary(db, record.conversation_id)
    covered = loaded.summary.get("covered_through", 0)
    # #302: covered_through must not pass a reply still being written or reviewed,
    # or its text would never be read.  Asked before the history is read: a reply
    # that ends in between only makes this round stop early.
    unfinished = first_unfinished_reply_id(
        db, conversation_id=record.conversation_id, after_message_id=covered
    )
    rows = history_messages(db, conversation_id=record.conversation_id).order_by(
        ConversationMessage.id
    )
    # W0-2a: the summary model reads a held report as its shown text.
    held = held_in_conversation(db, record.conversation_id)
    messages = [
        _Message(row.id, row.role, held.get(row.id, row.content)) for row in rows
    ]
    # #302: ahead of the window, so the next question finds the summary ready.
    ahead = runtime_settings().complete_history_window_enabled
    start = (summary_window_start if ahead else context_window_start)(messages)
    if start is None:
        return "in_window"
    # What is covered stays covered, even if a switch moved the window back.
    start = max(start, covered + 1)
    if unfinished is not None:
        start = min(start, unfinished)
    batch = messages_to_summarize(
        messages,
        covered_through=covered,
        window_start_id=start,
        limit=MAX_BATCH_MESSAGES,
    )
    # This task's own reply, passed over before it had its text: held for review
    # before the stop above existed, or read while it waited for more budget.
    reply = get_assistant_message_by_task_id(db, task_id=record.id)
    if reply is not None and reply.id <= covered:
        late = [m for m in messages if m.id == reply.id]
        batch = [*late, *batch][:MAX_BATCH_MESSAGES]
    if not batch:
        return "up_to_date"

    old_items = loaded.summary.get("items", [])
    old = {
        **loaded.summary,
        "items": without_gone_sources(old_items, {m.id for m in messages}),
    }
    unbroken = complete_through(old) == covered and old["items"] == old_items
    # An item was lost: only a rewrite from the messages can bring it back.
    rewrite = loaded.summary.get("incremental_count", 0) >= REWRITE_EVERY or (
        ahead and not unbroken
    )
    with model_call_scope(
        db,
        task=record,
        attempt=attempt,
        fenced=False,  # runs after publication; the execution has ended
        node_name=SUMMARY.node,
        prompt_version=get_prompt_registry().prompt_set_version,
    ):
        gateway = gateway_for(SUMMARY, gateway)
        result: Summarization | None = None
        if rewrite:
            everything = messages_to_summarize(
                messages, covered_through=0, window_start_id=start, limit=len(messages)
            )
            result = summarize(gateway, summary=empty_summary(), messages=everything)
            if result.error == OVER_BUDGET:
                # Too long to rebuild in one call; no call was made, so merge
                # the next batch as usual instead.
                rewrite, result = False, None
        if result is None:
            result = summarize(gateway, summary=old, messages=batch)
            # Only what this call saw counts as covered.
            seen = max(covered, batch[-1].id)
            messages = [m for m in messages if m.id <= seen]
    if result.error is not None:
        db.commit()
        logger.warning("Task %s summary proposed nothing: %s", record.id, result.error)
        return result.error

    base = empty_summary() if rewrite else old
    summary, rejected = apply_summary(
        base, result.items, messages, window_start_id=start
    )
    if old["items"] and not summary["items"]:
        # N-15: an empty answer would wipe what earlier rounds kept and mark
        # those messages covered; keep the old summary and its progress.
        db.commit()
        logger.warning("Task %s summary came back empty; kept the old one", record.id)
        return "empty_kept_old"
    summary["incremental_count"] = 0 if rewrite else base["incremental_count"] + 1
    if ahead and (rewrite or unbroken) and not rejected and not result.malformed:
        summary["complete_through"] = summary["covered_through"]
    else:
        summary.pop("complete_through", None)
    saved = save_summary(
        db,
        conversation_id=record.conversation_id,
        company_id=record.company_id,
        summary=summary,
        expected_version=loaded.version,
        task_id=record.id,
    )
    db.commit()
    logger.info(
        "Task %s summary %s, %d item(s) rejected",
        record.id,
        "saved" if saved else "kept the newer one",
        len(rejected),
    )
    return "saved" if saved else "stale"


@celery_app.task(name="app.modules.workflow.summary_tasks.summarize_conversation")
def summarize_conversation(task_id: int) -> str:
    db = SessionLocal()
    try:
        execution_id = claim_follow_up_event(
            db, task_id=task_id, event_type=CONVERSATION_SUMMARY_REQUESTED
        )
        if execution_id is None:
            return "no_event"
        if get_settings().conversation_summary_mode == "off":
            outcome = "off"
        else:
            outcome = run_summary(db, task_id, get_model_gateway())
        # Not reached after a crash or an exception: the event is redelivered.
        settle_follow_up_event(db, execution_id=execution_id)
        return outcome
    finally:
        db.close()
