"""Reliable publication for analysis task outbox events."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, cast
from uuid import uuid4

from app.db.clock import database_now
from app.modules.memory.models import AnalysisMemory
from app.modules.workflow.delivery.outbox_models import AnalysisTaskOutboxEvent
from sqlalchemy import and_, or_, select, update
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

ANALYSIS_TASK_CREATED = "analysis_task.created"
CONVERSATION_SUMMARY_REQUESTED = "conversation.summary_requested"
MEMORY_EMBEDDING_REQUESTED = "memory.embedding_requested"
CONTENT_CHECK_REQUESTED = "content_check.requested"
PUBLISH_LEASE_SECONDS = 30
DELIVERY_LEASE_SECONDS = 120
# A follow-up job that crashes this many times is dropped, with this error code.
MAX_FOLLOW_UP_RUNS = 3
_FOLLOW_UP_EXHAUSTED = {
    CONVERSATION_SUMMARY_REQUESTED: "summary_runs_exhausted",
    MEMORY_EMBEDDING_REQUESTED: "memory_embedding_runs_exhausted",
    CONTENT_CHECK_REQUESTED: "content_check_runs_exhausted",
}


@dataclass(frozen=True, slots=True)
class ClaimedAnalysisTaskPublication:
    event_id: int
    task_id: int
    execution_id: str
    generation: int
    event_type: str


def create_analysis_task_event(db: Session, *, task_id: int) -> AnalysisTaskOutboxEvent:
    event = AnalysisTaskOutboxEvent(
        task_id=task_id,
        event_type=ANALYSIS_TASK_CREATED,
        payload={"task_id": task_id},
        status="pending",
    )
    db.add(event)
    db.flush()
    return event


def _create_follow_up_event(db: Session, *, task_id: int, event_type: str) -> None:
    db.add(
        AnalysisTaskOutboxEvent(
            task_id=task_id,
            event_type=event_type,
            payload={"task_id": task_id},
            status="pending",
        )
    )
    db.flush()


def create_conversation_summary_event(db: Session, *, task_id: int) -> None:
    """Request the summary in the transaction that publishes the task."""
    _create_follow_up_event(
        db, task_id=task_id, event_type=CONVERSATION_SUMMARY_REQUESTED
    )


def create_memory_embedding_event(db: Session, *, task_id: int) -> None:
    """Request the vector in the transaction that saves the task's memory (#243)."""
    _create_follow_up_event(db, task_id=task_id, event_type=MEMORY_EMBEDDING_REQUESTED)


def create_content_check_event(db: Session, *, task_id: int) -> None:
    """Request post-task content check in the transaction that publishes the task."""
    _create_follow_up_event(db, task_id=task_id, event_type=CONTENT_CHECK_REQUESTED)


def request_missing_memory_vector(db: Session, memory: AnalysisMemory) -> None:
    """#365: the worker skips a memory that is not active and settles its event,
    so ask again, in the same transaction, when one is made active without a vector.
    """
    if memory.status == "active" and memory.embedding is None:
        create_memory_embedding_event(db, task_id=memory.source_task_id)


def publish_analysis_task_event(
    db: Session,
    *,
    event_id: int,
    enqueue: Callable[[int], object] | None = None,
) -> bool:
    """Publish one claimed event; broker acceptance is not Worker delivery."""
    claim = claim_analysis_task_event_for_publication(db, event_id=event_id)
    if claim is None:
        return False
    event = db.get(AnalysisTaskOutboxEvent, claim.event_id)
    assert event is not None
    if event.event_type not in (ANALYSIS_TASK_CREATED, *_FOLLOW_UP_EXHAUSTED):
        raise ValueError(f"unsupported outbox event type: {event.event_type}")

    task_id = event.payload.get("task_id")
    if not isinstance(task_id, int):
        raise ValueError("analysis task outbox event is missing task_id")  # noqa: TRY004 - Invalid persisted event payload.

    enqueue_task = enqueue
    if enqueue_task is None:
        # Import lazily to avoid a service <-> Celery module import cycle.
        from app.modules.workflow.content_check_tasks import check_task_content
        from app.modules.workflow.memory_tasks import embed_report_memory
        from app.modules.workflow.summary_tasks import summarize_conversation
        from app.modules.workflow.tasks import process_analysis_task

        job = {
            ANALYSIS_TASK_CREATED: process_analysis_task,
            CONVERSATION_SUMMARY_REQUESTED: summarize_conversation,
            MEMORY_EMBEDDING_REQUESTED: embed_report_memory,
            CONTENT_CHECK_REQUESTED: check_task_content,
        }[event.event_type]

        def _enqueue(value: int) -> object:
            return cast(Any, job).delay(task_id=value)

        enqueue_task = _enqueue

    try:
        async_result = enqueue_task(claim.task_id)
        celery_task_id = getattr(async_result, "id", None)
        if not isinstance(celery_task_id, str) or not celery_task_id.strip():
            return return_analysis_task_event_to_pending(
                db, claim=claim, failure_code="broker_publish_invalid_result"
            )
        return mark_analysis_task_event_broker_accepted(
            db, claim=claim, broker_message_id=celery_task_id
        )
    except Exception as exc:  # noqa: BLE001 - Any publish failure must remain retryable.
        # A database error leaves the session unusable until it is rolled back.
        db.rollback()
        return_analysis_task_event_to_pending(
            db,
            claim=claim,
            failure_code="broker_publish_failed",
        )
        logger.warning(
            "Analysis task outbox publication failed; event remains pending",
            extra={
                "outbox_event_id": event.id,
                "task_id": task_id,
                "error_type": type(exc).__name__,
            },
        )
        return False


def pending_event_ids(db: Session, *, limit: int = 100) -> list[int]:
    now = database_now(db)
    return [
        event_id
        for (event_id,) in (
            db.query(AnalysisTaskOutboxEvent.id)
            .filter(
                or_(
                    AnalysisTaskOutboxEvent.status == "pending",
                    and_(
                        AnalysisTaskOutboxEvent.status == "publishing",
                        AnalysisTaskOutboxEvent.publish_lease_expires_at <= now,
                    ),
                    and_(
                        AnalysisTaskOutboxEvent.status == "broker_accepted",
                        AnalysisTaskOutboxEvent.publish_lease_expires_at <= now,
                    ),
                )
            )
            .order_by(AnalysisTaskOutboxEvent.id)
            .limit(limit)
            .all()
        )
    ]


def claim_analysis_task_event_for_publication(
    db: Session, *, event_id: int, lease_seconds: int = PUBLISH_LEASE_SECONDS
) -> ClaimedAnalysisTaskPublication | None:
    now = database_now(db)
    execution_id = str(uuid4())
    event = (
        db.execute(
            update(AnalysisTaskOutboxEvent)
            .where(
                AnalysisTaskOutboxEvent.id == event_id,
                or_(
                    AnalysisTaskOutboxEvent.status == "pending",
                    and_(
                        AnalysisTaskOutboxEvent.status == "publishing",
                        AnalysisTaskOutboxEvent.publish_lease_expires_at <= now,
                    ),
                    and_(
                        AnalysisTaskOutboxEvent.status == "broker_accepted",
                        AnalysisTaskOutboxEvent.publish_lease_expires_at <= now,
                    ),
                ),
            )
            .values(
                status="publishing",
                publish_generation=AnalysisTaskOutboxEvent.publish_generation + 1,
                publish_execution_id=execution_id,
                publish_lease_expires_at=now + timedelta(seconds=lease_seconds),
                # A follow-up worker that died must not block its redelivery.
                worker_execution_id=None,
                last_error=None,
            )
            .returning(
                AnalysisTaskOutboxEvent.id,
                AnalysisTaskOutboxEvent.task_id,
                AnalysisTaskOutboxEvent.publish_generation,
                AnalysisTaskOutboxEvent.event_type,
            )
        )
        .mappings()
        .one_or_none()
    )
    if event is None:
        db.rollback()
        return None
    db.commit()
    return ClaimedAnalysisTaskPublication(
        event["id"],
        event["task_id"],
        execution_id,
        event["publish_generation"],
        event["event_type"],
    )


def mark_analysis_task_event_broker_accepted(
    db: Session, *, claim: ClaimedAnalysisTaskPublication, broker_message_id: str
) -> bool:
    from app.modules.workflow.models import AnalysisTask

    # A Worker's claim locks the task and then this event. Taking them in the same
    # order means the two wait for each other instead of deadlocking.
    # A follow-up's delivery is not the task's, so it leaves the task alone.
    task = (
        db.get(AnalysisTask, claim.task_id, with_for_update=True)
        if claim.event_type == ANALYSIS_TASK_CREATED
        else None
    )
    now = database_now(db)
    updated = db.scalar(
        update(AnalysisTaskOutboxEvent)
        .where(
            AnalysisTaskOutboxEvent.id == claim.event_id,
            AnalysisTaskOutboxEvent.status == "publishing",
            AnalysisTaskOutboxEvent.publish_execution_id == claim.execution_id,
            AnalysisTaskOutboxEvent.publish_generation == claim.generation,
            AnalysisTaskOutboxEvent.publish_lease_expires_at > now,
        )
        .values(
            status="broker_accepted",
            broker_message_id=broker_message_id.strip(),
            broker_accepted_at=now,
            publish_execution_id=None,
            publish_lease_expires_at=now + timedelta(seconds=DELIVERY_LEASE_SECONDS),
            publish_attempt_count=AnalysisTaskOutboxEvent.publish_attempt_count + 1,
        )
        .returning(AnalysisTaskOutboxEvent.id)
    )
    if updated is None:
        db.rollback()
        return False
    if task is not None:
        task.celery_task_id = broker_message_id.strip()
    db.commit()
    return True


def return_analysis_task_event_to_pending(
    db: Session, *, claim: ClaimedAnalysisTaskPublication, failure_code: str
) -> bool:
    updated = db.scalar(
        update(AnalysisTaskOutboxEvent)
        .where(
            AnalysisTaskOutboxEvent.id == claim.event_id,
            AnalysisTaskOutboxEvent.status == "publishing",
            AnalysisTaskOutboxEvent.publish_execution_id == claim.execution_id,
            AnalysisTaskOutboxEvent.publish_generation == claim.generation,
        )
        .values(
            status="pending",
            publish_execution_id=None,
            publish_lease_expires_at=None,
            last_error=failure_code,
            publish_attempt_count=AnalysisTaskOutboxEvent.publish_attempt_count + 1,
        )
        .returning(AnalysisTaskOutboxEvent.id)
    )
    if updated is None:
        db.rollback()
        return False
    db.commit()
    return True


_UNCLAIMED_EVENT_STATUSES = ("pending", "publishing", "broker_accepted")


def mark_analysis_task_event_worker_claimed(
    db: Session, *, task_id: int, execution_id: str
) -> bool:
    # A fast Worker can claim before the publisher records broker acceptance,
    # so the effective claim settles the event from any unclaimed status.
    now = database_now(db)
    updated = db.scalar(
        update(AnalysisTaskOutboxEvent)
        .where(
            AnalysisTaskOutboxEvent.task_id == task_id,
            AnalysisTaskOutboxEvent.event_type == ANALYSIS_TASK_CREATED,
            AnalysisTaskOutboxEvent.status.in_(_UNCLAIMED_EVENT_STATUSES),
        )
        .values(
            status="worker_claimed",
            worker_execution_id=execution_id,
            worker_claimed_at=now,
            publish_lease_expires_at=None,
            last_error=None,
        )
        .returning(AnalysisTaskOutboxEvent.id)
    )
    return updated is not None


def settle_redelivered_analysis_task_events(
    db: Session, *, task_id: int, execution_id: str | None
) -> bool:
    """Close unclaimed events of a task that a redelivery found unclaimable.

    Every event creator queues its task in the same transaction, so an unclaimed
    event on a task that is no longer queued/retrying is a stale duplicate.
    """
    if execution_id is None:
        values = {"status": "cancelled", "last_error": "task_not_claimable"}
    else:
        values = {
            "status": "worker_claimed",
            "worker_execution_id": execution_id,
            "worker_claimed_at": database_now(db),
            "last_error": None,
        }
    updated = db.scalar(
        update(AnalysisTaskOutboxEvent)
        .where(
            AnalysisTaskOutboxEvent.task_id == task_id,
            AnalysisTaskOutboxEvent.event_type == ANALYSIS_TASK_CREATED,
            AnalysisTaskOutboxEvent.status.in_(_UNCLAIMED_EVENT_STATUSES),
        )
        .values(publish_execution_id=None, publish_lease_expires_at=None, **values)
        .returning(AnalysisTaskOutboxEvent.id)
    )
    return updated is not None


def cancel_unclaimed_analysis_task_event(db: Session, *, task_id: int) -> bool:
    """Make cancellation terminal for an event that has no effective Worker claim."""
    updated = db.scalar(
        update(AnalysisTaskOutboxEvent)
        .where(
            AnalysisTaskOutboxEvent.task_id == task_id,
            AnalysisTaskOutboxEvent.event_type == ANALYSIS_TASK_CREATED,
            AnalysisTaskOutboxEvent.status.in_(
                ("pending", "publishing", "broker_accepted")
            ),
        )
        .values(
            status="cancelled",
            publish_execution_id=None,
            publish_lease_expires_at=None,
            last_error="task_cancelled_before_worker_claim",
        )
        .returning(AnalysisTaskOutboxEvent.id)
    )
    return updated is not None


def claim_follow_up_event(db: Session, *, task_id: int, event_type: str) -> str | None:
    """Lease the task's open event of this type to this worker; None if it may not run.

    The event stays open until it is settled, so the publisher delivers it again
    once the lease of a worker that died has ended.  The model call a summary
    worker was in is settled here: the task's own recovery ended with its
    publication.
    """
    from app.modules.runtime.context.policies.content_check import CONTENT_CHECK
    from app.modules.runtime.context.policies.summary import SUMMARY
    from app.modules.runtime.model_governance import mark_interrupted_calls_unknown
    from app.modules.workflow.models import AnalysisTask

    # Task before event, as in every other claim.
    task = db.get(AnalysisTask, task_id, with_for_update=True, populate_existing=True)
    event = db.scalar(
        select(AnalysisTaskOutboxEvent)
        .where(
            AnalysisTaskOutboxEvent.task_id == task_id,
            AnalysisTaskOutboxEvent.event_type == event_type,
            AnalysisTaskOutboxEvent.status.in_(_UNCLAIMED_EVENT_STATUSES),
        )
        .order_by(AnalysisTaskOutboxEvent.id)
        .limit(1)
        .with_for_update()
    )
    now = database_now(db)
    if (
        task is None
        or event is None
        or (
            event.worker_execution_id is not None
            and event.publish_lease_expires_at is not None
            and event.publish_lease_expires_at > now
        )
    ):
        db.rollback()
        return None
    # Only this event's lease ended: a summary or content check of the same task may still be running.
    if event_type == CONVERSATION_SUMMARY_REQUESTED:
        mark_interrupted_calls_unknown(db, task=task, now=now, node_name=SUMMARY.node)
    elif event_type == CONTENT_CHECK_REQUESTED:
        mark_interrupted_calls_unknown(
            db, task=task, now=now, node_name=CONTENT_CHECK.node
        )
    runs = event.payload.get("runs", 0)
    event.publish_execution_id = None
    if runs >= MAX_FOLLOW_UP_RUNS:
        error_code = _FOLLOW_UP_EXHAUSTED[event_type]
        event.status = "cancelled"
        event.publish_lease_expires_at = None
        event.last_error = error_code
        db.commit()
        logger.error(
            "Follow-up job crashed too often; event dropped",
            extra={"task_id": task_id, "error_code": error_code},
        )
        return None
    execution_id = str(uuid4())
    # Also takes the event from a publisher that has not recorded acceptance yet.
    event.status = "broker_accepted"
    event.worker_execution_id = execution_id
    event.publish_lease_expires_at = now + timedelta(seconds=DELIVERY_LEASE_SECONDS)
    event.payload = {**event.payload, "runs": runs + 1}
    db.commit()
    return execution_id


def settle_follow_up_event(db: Session, *, execution_id: str) -> None:
    """Close the event this worker still owns; a later owner closes its own."""
    db.execute(
        update(AnalysisTaskOutboxEvent)
        .where(
            AnalysisTaskOutboxEvent.worker_execution_id == execution_id,
            AnalysisTaskOutboxEvent.status == "broker_accepted",
        )
        .values(
            status="worker_claimed",
            worker_claimed_at=database_now(db),
            publish_lease_expires_at=None,
        )
    )
    db.commit()


def reconcile_unclaimed_broker_accepted_events(
    db: Session, *, limit: int = 100
) -> list[int]:
    now = database_now(db)
    return [
        event_id
        for (event_id,) in db.execute(
            select(AnalysisTaskOutboxEvent.id)
            .where(
                AnalysisTaskOutboxEvent.status == "broker_accepted",
                AnalysisTaskOutboxEvent.publish_lease_expires_at <= now,
            )
            .order_by(AnalysisTaskOutboxEvent.id)
            .limit(limit)
        )
    ]
