"""Safe append-only audit event helpers."""

from datetime import datetime
from typing import Any

from app.modules.workflow.audit.events_models import WorkflowEvent
from app.modules.workflow.lifecycle.event_fold import (
    EVENT_TYPE_NODE_OBSERVATION,
    EVENT_TYPE_STAGE_STARTED,
    unfinished_step,
)
from app.modules.workflow.lifecycle.execution_attempt import TaskExecutionAttempt
from app.modules.workflow.lifecycle.sse_stream import register_after_commit_wakeup
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

_SEQUENCE_RETRIES = 5
EVENT_TYPE_OUTPUT_REUSED = "model_output_reused"


def open_step(db: Session, *, attempt_id: int) -> str | None:
    """The step this attempt has started and not finished."""
    return unfinished_step(
        db.query(WorkflowEvent)
        .filter(
            WorkflowEvent.execution_attempt_id == attempt_id,
            WorkflowEvent.event_type.in_(
                (EVENT_TYPE_STAGE_STARTED, EVENT_TYPE_NODE_OBSERVATION)
            ),
        )
        .order_by(WorkflowEvent.sequence)
        .all()
    )


def reused_outputs(db: Session, *, attempt_id: int, idempotency_key: str) -> int:
    """How many recorded answers to this request the attempt has reused so far."""
    return (
        db.query(func.count(WorkflowEvent.id))
        .filter(
            WorkflowEvent.execution_attempt_id == attempt_id,
            WorkflowEvent.event_type == EVENT_TYPE_OUTPUT_REUSED,
            WorkflowEvent.details["idempotency_key"].astext == idempotency_key,
        )
        .scalar()
    )


def reused_call_ids(db: Session, *, attempt_id: int) -> set[str]:
    """The recorded calls whose answers the attempt has reused so far."""
    rows = db.query(WorkflowEvent.details["model_call_id"].astext).filter(
        WorkflowEvent.execution_attempt_id == attempt_id,
        WorkflowEvent.event_type == EVENT_TYPE_OUTPUT_REUSED,
    )
    return {call_id for (call_id,) in rows}


def last_step_started_at(db: Session, *, attempt_id: int) -> datetime | None:
    """Committed before the step runs: what its calls wrote is strictly later."""
    return (
        db.query(func.max(WorkflowEvent.created_at))
        .filter(
            WorkflowEvent.execution_attempt_id == attempt_id,
            WorkflowEvent.event_type == EVENT_TYPE_STAGE_STARTED,
        )
        .scalar()
    )


def append_workflow_event(
    db: Session,
    *,
    attempt: TaskExecutionAttempt,
    company_id: int | None,
    event_type: str,
    node_name: str | None = None,
    tool_name: str | None = None,
    status: str | None = None,
    error_code: str | None = None,
    duration_ms: int | None = None,
    details: dict[str, Any] | None = None,
) -> WorkflowEvent:
    """Append metadata only; callers must never pass prompts, SQL, or document text."""
    # Concurrent duplicate deliveries may append to the same attempt at once.
    # Retry inside a savepoint instead of locking the attempt row, because the
    # owning Worker may hold its transaction open across a model call while its
    # heartbeat still needs to update that row.
    for _ in range(_SEQUENCE_RETRIES):
        sequence = (
            db.query(func.coalesce(func.max(WorkflowEvent.sequence), -1))
            .filter(WorkflowEvent.execution_attempt_id == attempt.id)
            .scalar()
            + 1
        )
        event = WorkflowEvent(
            task_id=attempt.task_id,
            execution_attempt_id=attempt.id,
            company_id=company_id,
            sequence=sequence,
            event_type=event_type,
            node_name=node_name,
            tool_name=tool_name,
            status=status,
            error_code=error_code,
            duration_ms=duration_ms,
            details=details or {},
        )
        try:
            with db.begin_nested():
                db.add(event)
                db.flush()
        except IntegrityError:
            continue
        register_after_commit_wakeup(db, attempt.task_id)
        return event
    raise RuntimeError("workflow event sequence stayed contended")
