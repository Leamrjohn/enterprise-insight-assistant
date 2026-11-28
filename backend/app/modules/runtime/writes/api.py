"""T13: list, look up, approve, reject and undo the current company's writes.

Every query is filtered by the caller's company, so another company's
operation is simply not found (404).  An admin sees the company's writes; any
other member sees only the ones from their own tasks.
"""

from datetime import datetime
from typing import Any

from app.db.session import get_db
from app.modules.organizations.access import (
    CurrentCompanyContext,
    get_current_company_context,
)
from app.modules.runtime.writes import service
from app.modules.runtime.writes.models import WriteOperation
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session

router = APIRouter(prefix="/write-operations", tags=["write-operations"])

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
