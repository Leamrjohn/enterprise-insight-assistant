"""Platform-admin-only observability and sanitized Langfuse proxy routes."""

from datetime import datetime
from typing import Annotated

from app.modules.identity.authentication import require_platform_admin
from app.modules.identity.models import User
from app.modules.observability.platform_schemas import (
    LangfuseStatusOut,
    LangfuseTraceDetailOut,
    LangfuseTraceListOut,
    PlatformCompaniesOut,
    PlatformEvalsOut,
    PlatformOverviewOut,
)
from app.modules.observability.platform_service import (
    get_langfuse_status,
    get_langfuse_trace_detail,
    get_platform_companies,
    get_platform_evals,
    get_platform_overview,
    get_platform_read_db,
    list_langfuse_traces,
)
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import Connection

router = APIRouter(prefix="/platform/observability", tags=["platform-observability"])


@router.get("/overview", response_model=PlatformOverviewOut)
def get_platform_overview_endpoint(
    _: User = Depends(require_platform_admin),
    conn: Connection = Depends(get_platform_read_db),
) -> PlatformOverviewOut:
    return get_platform_overview(conn)


@router.get("/companies", response_model=PlatformCompaniesOut)
def get_platform_companies_endpoint(
    days: int | None = None,
    _: User = Depends(require_platform_admin),
    conn: Connection = Depends(get_platform_read_db),
) -> PlatformCompaniesOut:
    if days is not None and days not in (7, 30):
        raise HTTPException(status_code=422, detail="days must be 7 or 30")
    return get_platform_companies(conn, days=days)


@router.get("/evals", response_model=PlatformEvalsOut)
def get_platform_evals_endpoint(
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    _: User = Depends(require_platform_admin),
    conn: Connection = Depends(get_platform_read_db),
) -> PlatformEvalsOut:
    return get_platform_evals(conn, limit=limit)


@router.get("/langfuse/status", response_model=LangfuseStatusOut)
def get_langfuse_status_endpoint(
    _: User = Depends(require_platform_admin),
) -> LangfuseStatusOut:
    return get_langfuse_status()


@router.get("/langfuse/traces", response_model=LangfuseTraceListOut)
def list_langfuse_traces_endpoint(
    page: Annotated[int, Query(ge=1)] = 1,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    name: Annotated[str | None, Query(max_length=200)] = None,
    from_timestamp: Annotated[datetime | None, Query(alias="fromTimestamp")] = None,
    to_timestamp: Annotated[datetime | None, Query(alias="toTimestamp")] = None,
    _: User = Depends(require_platform_admin),
) -> LangfuseTraceListOut:
    return list_langfuse_traces(
        page=page,
        limit=limit,
        name=name,
        from_timestamp=from_timestamp,
        to_timestamp=to_timestamp,
    )


@router.get("/langfuse/traces/{trace_id}", response_model=LangfuseTraceDetailOut)
def get_langfuse_trace_detail_endpoint(
    trace_id: str,
    _: User = Depends(require_platform_admin),
) -> LangfuseTraceDetailOut:
    return get_langfuse_trace_detail(trace_id)
