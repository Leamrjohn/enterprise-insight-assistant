"""Platform-admin-only aggregate telemetry and sanitized Langfuse proxy schemas."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

LangfuseHealthStatus = Literal["not_configured", "unreachable", "auth_error", "ok"]


class HeartbeatStatusOut(BaseModel):
    process: str
    age_seconds: float | None
    status: Literal["ok", "unavailable"]


class PlatformOverviewOut(BaseModel):
    heartbeats: list[HeartbeatStatusOut]
    tasks_inflight: dict[str, int]
    outbox_unclaimed: dict[str, int]
    outbox_oldest_age_seconds: float
    leases_expired: int
    tasks_stranded: int
    billing_records: dict[str, int]
    reserved_billing_stale: int


class PlatformCompanyMetricOut(BaseModel):
    company_id: int
    company_name: str
    total_tasks: int
    completed_tasks: int
    partial_tasks: int
    incomplete_tasks: int
    failed_tasks: int
    cancelled_tasks: int
    completion_rate: float
    duration_p95_ms: int | None
    model_cost: str


class PlatformCompaniesOut(BaseModel):
    days: int | None
    items: list[PlatformCompanyMetricOut]


class EvalGroupSummaryOut(BaseModel):
    group_name: str
    split: str
    total_scores: int
    passed_scores: int
    pass_rate: float


class EvalSplitSummaryOut(BaseModel):
    split: str
    total_scores: int
    passed_scores: int
    pass_rate: float


class PlatformEvalRunOut(BaseModel):
    run_id: str
    dataset_name: str
    dataset_version: str
    git_commit: str
    git_dirty: bool
    status: str
    total_cases: int
    passed_cases: int
    pass_rate: float
    total_cost: str | None
    started_at: datetime
    finished_at: datetime | None
    by_group: list[EvalGroupSummaryOut] = Field(default_factory=list)
    by_split: list[EvalSplitSummaryOut] = Field(default_factory=list)


class PlatformEvalsOut(BaseModel):
    items: list[PlatformEvalRunOut]


class LangfuseStatusOut(BaseModel):
    status: LangfuseHealthStatus
    ui_url: str | None


class LangfuseTraceSummaryOut(BaseModel):
    id: str
    name: str | None
    timestamp: str | None
    latency_ms: float | None
    total_cost: float | None
    total_tokens: int | None
    level: str | None
    ui_url: str | None


class LangfuseTraceListOut(BaseModel):
    items: list[LangfuseTraceSummaryOut]
    page: int
    limit: int
    total_items: int | None
    total_pages: int | None


class LangfuseObservationOut(BaseModel):
    id: str
    parent_observation_id: str | None
    type: str | None
    name: str | None
    model: str | None
    start_time: str | None
    end_time: str | None
    latency_ms: float | None
    total_tokens: int | None
    total_cost: float | None
    level: str | None


class LangfuseTraceDetailOut(BaseModel):
    id: str
    name: str | None
    timestamp: str | None
    latency_ms: float | None
    total_cost: float | None
    total_tokens: int | None
    level: str | None
    ui_url: str | None
    observations: list[LangfuseObservationOut] = Field(default_factory=list)
