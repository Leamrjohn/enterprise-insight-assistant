"""W0-2a: a report held for review is read by reviewers only.

Until a company admin approves it, its text must not reach the asker (any API)
or anything built from the conversation (planner history, summary).  Rows are
written without the draft text (worker, review service); readers still mask by
review status, so rows saved before that fix are covered too.
"""

from app.modules.conversations.models import ConversationMessage
from app.modules.conversations.summary import SUMMARY_SNAPSHOT_KEY
from app.modules.reviews.models import ReviewRequest
from app.modules.runtime.context.compressors import incomplete_history
from sqlalchemy import select
from sqlalchemy.orm import Session

PENDING_REVIEW_TEXT = "报告正在等待审核。"
REJECTED_REVIEW_TEXT = "人工审核未通过，报告未发布。"
HELD_REVIEW_TEXTS = {"pending": PENDING_REVIEW_TEXT, "rejected": REJECTED_REVIEW_TEXT}


def held_text(review_status: str | None) -> str | None:
    """What the asker sees instead of the draft, or None when nothing is held."""
    return HELD_REVIEW_TEXTS.get(review_status or "")


def held_tasks(db: Session, task_ids) -> dict[int, str]:
    """task id -> the text shown instead, for the given tasks still held."""
    ids = {task_id for task_id in task_ids if task_id is not None}
    if not ids:
        return {}
    rows = db.execute(
        select(ReviewRequest.task_id, ReviewRequest.status).where(
            ReviewRequest.task_id.in_(ids),
            ReviewRequest.status.in_(tuple(HELD_REVIEW_TEXTS)),
        )
    )
    return {task_id: HELD_REVIEW_TEXTS[status] for task_id, status in rows}


def held_messages(db: Session, messages) -> dict[int, str]:
    """message id -> the text shown instead, for messages of held tasks."""
    held = held_tasks(db, (m.analysis_task_id for m in messages))
    return {
        m.id: held[m.analysis_task_id] for m in messages if m.analysis_task_id in held
    }


def held_in_conversation(db: Session, conversation_id: int) -> dict[int, str]:
    """message id -> the text shown instead, for every held message of it."""
    rows = db.execute(
        select(ConversationMessage.id, ReviewRequest.status)
        .join(
            ReviewRequest, ReviewRequest.task_id == ConversationMessage.analysis_task_id
        )
        .where(
            ConversationMessage.conversation_id == conversation_id,
            ReviewRequest.status.in_(tuple(HELD_REVIEW_TEXTS)),
        )
    )
    return {message_id: HELD_REVIEW_TEXTS[status] for message_id, status in rows}


def without_held(snapshot: dict | None, held: dict[int, str]) -> dict | None:
    """A copy of a context snapshot that no longer carries held text.

    Held history messages get the shown text; the frozen summary is emptied
    because a summary item may hold a draft under any cited message.
    shortcut: one rejected report keeps the summary out of the conversation's
    later tasks; rebuild the summary on rejection if that costs answers.
    """
    if not snapshot or not held:
        return snapshot
    copy = dict(snapshot)
    copy["messages"] = [
        {**m, "content": held[m["id"]]} if m.get("id") in held else m
        for m in snapshot.get("messages", [])
    ]
    if SUMMARY_SNAPSHOT_KEY in copy:
        emptied = copy[SUMMARY_SNAPSHOT_KEY].get("items")
        copy[SUMMARY_SNAPSHOT_KEY] = {**copy[SUMMARY_SNAPSHOT_KEY], "items": []}
        if emptied and copy.get("history_complete"):
            copy = incomplete_history(copy)
    return copy
