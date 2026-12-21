"""T13: list, look up, approve, reject and undo the current company's writes.

Every query is filtered by the caller's company, so another company's
operation is simply not found (404).  An admin sees the company's writes; any
other member sees only the ones from their own tasks.
"""

from datetime import datetime
from typing import Any

from app.db.session import get_db
from app.modules.documents.repository import (
    get_document_by_id,
    get_document_for_mutation,
)
from app.modules.organizations.access import (
    CurrentCompanyContext,
    get_current_company_context,
)
from app.modules.runtime.tools.registry import default_registry
from app.modules.runtime.writes import service
from app.modules.runtime.writes.models import WriteOperation
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

router = APIRouter(prefix="/write-operations", tags=["write-operations"])
# N-4: /documents/{id}/retire and /restore live here, above documents in the
# module layers, because they propose writes.
document_writes_router = APIRouter(tags=["documents"])
_MANAGERS = {"owner", "admin"}

_STATUSES = {"pending_approval", "rejected", "applied", "failed", "undone"}


class WriteOperationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    task_id: int | None
    tool_name: str
    risk: str
    arguments: dict[str, Any]
    status: str
    result: dict[str, Any] | None
    error_code: str | None
    decided_at: datetime | None
    applied_at: datetime | None
    undo_until: datetime | None
    undone_at: datetime | None
    created_at: datetime


class DecisionIn(BaseModel):
    note: str | None = None


def _visible(context: CurrentCompanyContext, db: Session):
    query = db.query(WriteOperation).filter(
        WriteOperation.company_id == context.company.id
    )
    if context.role not in service.ADMIN_ROLES:
        query = query.filter(WriteOperation.actor_id == context.user.id)
    return query


@router.get("", response_model=list[WriteOperationOut])
def list_write_operations(
    status: str = "pending_approval",
    context: CurrentCompanyContext = Depends(get_current_company_context),
    db: Session = Depends(get_db),
):
    if status not in _STATUSES:
        raise HTTPException(status_code=422, detail="invalid write operation status")
    return (
        _visible(context, db)
        .filter(WriteOperation.status == status)
        .order_by(WriteOperation.id.desc())
        .all()
    )


@router.get("/{operation_id}", response_model=WriteOperationOut)
def get_write_operation(
    operation_id: int,
    context: CurrentCompanyContext = Depends(get_current_company_context),
    db: Session = Depends(get_db),
):
    # The status lookup a caller uses after a timeout.
    operation = _visible(context, db).filter(WriteOperation.id == operation_id).first()
    if operation is None:
        raise HTTPException(status_code=404, detail="write operation not found")
    return operation


def _decide(operation_id, approve, payload, context, db) -> WriteOperation:
    try:
        operation = service.decide(
            db,
            operation_id=operation_id,
            company_id=context.company.id,
            actor_id=context.user.id,
            actor_role=context.role,
            approve=approve,
            note=payload.note,
        )
    except service.WriteForbidden as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except service.WriteConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if operation is None:
        raise HTTPException(status_code=404, detail="write operation not found")
    db.commit()
    return operation


@router.post("/{operation_id}/approve", response_model=WriteOperationOut)
def approve_write_operation(
    operation_id: int,
    payload: DecisionIn,
    context: CurrentCompanyContext = Depends(get_current_company_context),
    db: Session = Depends(get_db),
):
    return _decide(operation_id, True, payload, context, db)


@router.post("/{operation_id}/reject", response_model=WriteOperationOut)
def reject_write_operation(
    operation_id: int,
    payload: DecisionIn,
    context: CurrentCompanyContext = Depends(get_current_company_context),
    db: Session = Depends(get_db),
):
    return _decide(operation_id, False, payload, context, db)


@router.post("/{operation_id}/undo", response_model=WriteOperationOut)
def undo_write_operation(
    operation_id: int,
    context: CurrentCompanyContext = Depends(get_current_company_context),
    db: Session = Depends(get_db),
):
    try:
        operation = service.undo(
            db,
            operation_id=operation_id,
            company_id=context.company.id,
            actor_id=context.user.id,
            actor_role=context.role,
        )
    except service.WriteForbidden as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except service.WriteConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if operation is None:
        raise HTTPException(status_code=404, detail="write operation not found")
    db.commit()
    return operation


class DocumentWriteIn(BaseModel):
    reason: str = Field(min_length=1, max_length=500)


def _propose_page_write(
    db: Session,
    context: CurrentCompanyContext,
    tool: str,
    document_id: int,
    reason: str,
) -> WriteOperation:
    """N-4: a page button proposes the same approved write the model would.

    A click while one of the user's own is still pending returns that one.  A page request has no
    task, so its idempotency key names the last write of this kind on the
    document: once that ended, the next request is a new round (review #2081).
    """
    same = (
        WriteOperation.company_id == context.company.id,
        # Review #2089: one's own proposals only, as /write-operations shows them.
        WriteOperation.actor_id == context.user.id,
        WriteOperation.tool_name == tool,
        WriteOperation.arguments["document_id"].as_integer() == document_id,
    )
    pending = (
        db.query(WriteOperation)
        .filter(*same, WriteOperation.status == "pending_approval")
        .order_by(WriteOperation.id)
        .first()
    )
    if pending is not None:
        return pending
    last = db.query(func.max(WriteOperation.id)).filter(*same).scalar() or 0
    definition = default_registry().get(tool)
    assert definition is not None, f"{tool} is registered in the catalog"
    operation = service.propose(
        db,
        company_id=context.company.id,
        task_id=None,
        actor_id=context.user.id,
        definition=definition,
        arguments={"document_id": document_id, "reason": reason},
        key_extra=f"page:{context.user.id}:after:{last}",
    )
    db.commit()
    return operation


@document_writes_router.post(
    "/documents/{document_id}/retire",
    response_model=WriteOperationOut,
    status_code=status.HTTP_202_ACCEPTED,
)
def retire_document(
    document_id: int,
    payload: DocumentWriteIn,
    context: CurrentCompanyContext = Depends(get_current_company_context),
    db: Session = Depends(get_db),
):
    """Owners and admins retire what they see; an analyst, what they uploaded.
    An admin approves it either way (doc_retire is high risk)."""
    if (
        get_document_for_mutation(
            db,
            document_id=document_id,
            company_id=context.company.id,
            role=context.role,
            actor_user_id=context.user.id,
        )
        is None
    ):
        raise HTTPException(status_code=404, detail="document not found")
    return _propose_page_write(db, context, "doc_retire", document_id, payload.reason)


@document_writes_router.post(
    "/documents/{document_id}/restore",
    response_model=WriteOperationOut,
    status_code=status.HTTP_202_ACCEPTED,
)
def restore_document(
    document_id: int,
    payload: DocumentWriteIn,
    context: CurrentCompanyContext = Depends(get_current_company_context),
    db: Session = Depends(get_db),
):
    if context.role not in _MANAGERS:
        raise HTTPException(status_code=403, detail="only owners and admins")
    document = get_document_by_id(
        db, document_id, context.company.id, context.role, include_retired=True
    )
    if document is None or document.retired_at is None:
        raise HTTPException(status_code=404, detail="document not found")
    if document.superseded_by_document_id is not None:
        raise HTTPException(
            status_code=409, detail="a replaced version cannot be restored"
        )
    return _propose_page_write(db, context, "doc_restore", document_id, payload.reason)
