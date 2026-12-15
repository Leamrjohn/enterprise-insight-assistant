"""Company-admin operational telemetry API."""

from datetime import datetime
from typing import Annotated

from app.db.session import get_db
from app.modules.observability.schemas import (
    ObservabilityTaskListOut,
    TaskMetricsOut,
    TaskStatusFilter,
    TaskTraceOut,
)
from app.modules.observability.service import (
    as_utc,
    get_company_task_metrics,
    get_company_task_trace,
    list_company_tasks,
)
from app.modules.organizations.access import CurrentCompanyContext, require_admin
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

router = APIRouter()


@router.get("/observability/task-metrics", response_model=TaskMetricsOut)
def get_task_metrics_endpoint(
    days: int | None = None,
    context: CurrentCompanyContext = Depends(require_admin),
    db: Session = Depends(get_db),
) -> TaskMetricsOut:
    if days is not None and days not in (7, 30):
        raise HTTPException(status_code=422, detail="days must be 7 or 30")
    return get_company_task_metrics(db, company_id=context.company.id, days=days)


@router.get("/observability/tasks", response_model=ObservabilityTaskListOut)
def list_company_tasks_endpoint(
    status: TaskStatusFilter | None = None,
    data_source_id: Annotated[int | None, Query(ge=1)] = None,
    since: datetime | None = None,
    until: datetime | None = None,
    cursor: Annotated[int | None, Query(ge=1)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    context: CurrentCompanyContext = Depends(require_admin),
    db: Session = Depends(get_db),
) -> ObservabilityTaskListOut:
    if since is not None and until is not None and as_utc(since) >= as_utc(until):
        raise HTTPException(status_code=422, detail="since must be earlier than until")
    return list_company_tasks(
        db,
        company_id=context.company.id,
        status=status,
        data_source_id=data_source_id,
        since=since,
        until=until,
        cursor=cursor,
        limit=limit,
    )


@router.get("/observability/tasks/{task_id}/trace", response_model=TaskTraceOut)
def get_company_task_trace_endpoint(
    task_id: int,
    context: CurrentCompanyContext = Depends(require_admin),
    db: Session = Depends(get_db),
) -> TaskTraceOut:
    trace = get_company_task_trace(db, company_id=context.company.id, task_id=task_id)
    if trace is None:
        raise HTTPException(status_code=404, detail="task not found")
    return trace
