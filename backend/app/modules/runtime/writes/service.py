"""T13: propose, decide, apply and undo a write, each at most once.

A model's write call only proposes: ToolRuntime stores it here and the task
goes on.  The same request (company, task, tool, arguments) always maps to one
row, so a retry or a repeated call cannot cause a second side effect.  A low
risk write is applied at once; medium waits for the task's initiator, high for
a company admin.  Applying runs inside a savepoint: if the handler fails, its
partial writes roll back and the row records the failure (the compensation).
"""

import hashlib
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from app.modules.runtime.tools.authorization import current_member_allowed
from app.modules.runtime.tools.definition import ToolDefinition
from app.modules.runtime.tools.registry import default_registry
from app.modules.runtime.writes.models import WriteOperation
from celery.exceptions import SoftTimeLimitExceeded
from pydantic import BaseModel
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

ADMIN_ROLES = frozenset({"owner", "admin"})
# shortcut: one window for every undoable write; make it per tool if one needs longer.
UNDO_WINDOW = timedelta(hours=24)


@dataclass(frozen=True)
class WriteHandler:
    """What a write tool does once allowed; undo makes it reversible."""

    apply: Callable[[Session, WriteOperation], dict[str, Any]]
    undo: Callable[[Session, WriteOperation], None] | None = None
    # T14: runs once when the proposal is first recorded, before any approval;
    # a WriteRejected here fails the request at once instead of waiting.
    on_propose: Callable[[Session, WriteOperation], None] | None = None
    # Optional hook invoked when an identical applied low-risk operation replays.
    on_replay: Callable[[Session, WriteOperation], None] | None = None


# T11c and T11d register their tools here, next to the catalog entry.
HANDLERS: dict[str, WriteHandler] = {}


class WriteReceipt(BaseModel):
    """What the model reads back from a write call."""

    write_operation_id: int
    status: str
    # T11c: why a write failed, e.g. report_not_readable, so the model can say so.
    error_code: str | None = None


def write_receipt_evidence(output: Any) -> list:
    # A proposal is not evidence for a report's claims.
    return []


class WriteForbidden(Exception):
    """The actor may not take this decision."""


class WriteConflict(Exception):
    """The operation is not in a state that allows this step."""


class WriteRejected(Exception):
    """A handler refuses the write for a known reason; code goes on the row."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def idempotency_key(
    *,
    company_id: int,
    task_id: int | None,
    tool_name: str,
    arguments: dict,
    key_extra: str | None = None,
) -> str:
    # key_extra (N-4): a page request has no task, so it names its round;
    # None keeps every existing key unchanged.
    parts = [company_id, task_id, tool_name, arguments]
    canonical = json.dumps(
        parts if key_extra is None else [*parts, key_extra],
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def may_decide(operation: WriteOperation, *, actor_id: int, actor_role: str) -> bool:
    """True if this actor may approve or reject the pending operation.

    medium: only the task's initiator (operation.actor_id) confirms;
    high: only an owner or admin of the company (ADMIN_ROLES);
    low (or anything else): never pending, so no one decides.
    """
    if operation.risk == "medium":
        return actor_id == operation.actor_id
    if operation.risk == "high":
        return actor_role in ADMIN_ROLES
    return False


def propose(
    db: Session,
    *,
    company_id: int,
    task_id: int | None,
    actor_id: int,
    definition: ToolDefinition,
    arguments: dict[str, Any],
    now: datetime | None = None,
    key_extra: str | None = None,
) -> WriteOperation:
    assert definition.risk is not None, "the registry requires a write tool's risk"
    key = idempotency_key(
        company_id=company_id,
        task_id=task_id,
        tool_name=definition.name,
        arguments=arguments,
        key_extra=key_extra,
    )
    # ON CONFLICT: two identical requests, even concurrent ones, leave one row.
    inserted = db.execute(
        insert(WriteOperation)
        .values(
            company_id=company_id,
            task_id=task_id,
            actor_id=actor_id,
            tool_name=definition.name,
            risk=definition.risk,
            idempotency_key=key,
            arguments=arguments,
            status="pending_approval",
        )
        .on_conflict_do_nothing(constraint="uq_write_operations_idempotency")
        .returning(WriteOperation.id)
    ).scalar_one_or_none()
    operation = (
        db.query(WriteOperation)
        .filter_by(company_id=company_id, idempotency_key=key)
        .one()
    )
    handler = HANDLERS.get(definition.name)
    if inserted is not None and handler is not None and handler.on_propose:
        savepoint = db.begin_nested()
        try:
            handler.on_propose(db, operation)
            savepoint.commit()
        except WriteRejected as rejected:
            savepoint.rollback()
            operation.status = "failed"
            operation.error_code = rejected.code
            db.flush()
            return operation
    if inserted is not None and definition.risk == "low":
        _apply(db, operation, now=now or _now())
    elif (
        inserted is None
        and definition.risk == "low"
        and operation.status == "applied"
        and handler is not None
        and handler.on_replay is not None
    ):
        handler.on_replay(db, operation)
    db.flush()
    return operation


def decide(
    db: Session,
    *,
    operation_id: int,
    company_id: int,
    actor_id: int,
    actor_role: str,
    approve: bool,
    note: str | None = None,
    now: datetime | None = None,
) -> WriteOperation | None:
    """Approve (and apply) or reject; None when the company has no such operation."""
    operation = _locked(db, operation_id, company_id)
    if operation is None:
        return None
    if operation.status != "pending_approval":
        raise WriteConflict(f"write operation is {operation.status}")
    if not may_decide(operation, actor_id=actor_id, actor_role=actor_role):
        raise WriteForbidden("actor may not decide this write operation")
    if approve and not current_member_allowed(
        db,
        company_id=company_id,
        user_id=operation.actor_id,
        definition=default_registry().get(operation.tool_name),
    ):
        # The write runs under the initiator's permission, checked again now.
        raise WriteForbidden("initiator may no longer run this tool")
    moment = now or _now()
    operation.decided_by_id = actor_id
    operation.decided_at = moment
    operation.decision_note = note
    if approve:
        _apply(db, operation, now=moment)
    else:
        operation.status = "rejected"
    db.flush()
    return operation


def undo(
    db: Session,
    *,
    operation_id: int,
    company_id: int,
    actor_id: int,
    actor_role: str,
    now: datetime | None = None,
) -> WriteOperation | None:
    operation = _locked(db, operation_id, company_id)
    if operation is None:
        return None
    if operation.actor_id != actor_id and actor_role not in ADMIN_ROLES:
        raise WriteForbidden("actor may not undo this write operation")
    if actor_role not in ADMIN_ROLES and not current_member_allowed(
        db,
        company_id=company_id,
        user_id=actor_id,
        definition=default_registry().get(operation.tool_name),
    ):
        # N-1 (user approved #2022): undo is a write too, so the initiator's
        # current role is checked again, as approval does.
        raise WriteForbidden("actor may no longer run this tool")
    moment = now or _now()
    handler = HANDLERS.get(operation.tool_name)
    if (
        operation.status != "applied"
        or handler is None
        or handler.undo is None
        or operation.undo_until is None
        or moment >= operation.undo_until
    ):
        raise WriteConflict("write operation can no longer be undone")
    with db.begin_nested():
        handler.undo(db, operation)
    operation.status = "undone"
    operation.undone_at = moment
    db.flush()
    return operation


def _apply(db: Session, operation: WriteOperation, *, now: datetime) -> None:
    handler = HANDLERS.get(operation.tool_name)
    if handler is None:
        operation.status = "failed"
        operation.error_code = "write_handler_missing"
        return
    savepoint = db.begin_nested()
    try:
        result = handler.apply(db, operation)
        savepoint.commit()
    except WriteRejected as rejected:
        savepoint.rollback()
        operation.status = "failed"
        operation.error_code = rejected.code
        return
    except SoftTimeLimitExceeded:
        raise  # the task is out of time, not this step
    except Exception:  # noqa: BLE001 - The row keeps the failure; no exception text.
        savepoint.rollback()
        logger.warning(
            "Write operation failed",
            extra={"write_operation_id": operation.id, "tool": operation.tool_name},
        )
        operation.status = "failed"
        operation.error_code = "write_apply_failed"
        return
    operation.status = "applied"
    operation.result = result
    operation.applied_at = now
    undoable = handler.undo is not None and (
        not isinstance(result, dict) or result.get("undoable", True) is not False
    )
    operation.undo_until = now + UNDO_WINDOW if undoable else None


def _locked(db: Session, operation_id: int, company_id: int) -> WriteOperation | None:
    # FOR UPDATE: two approvers at once still apply the write once.
    return (
        db.query(WriteOperation)
        .filter_by(id=operation_id, company_id=company_id)
        .with_for_update()
        .one_or_none()
    )


def _now() -> datetime:
    return datetime.now(UTC)
