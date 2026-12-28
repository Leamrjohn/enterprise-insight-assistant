"""Safe, company-scoped operational metrics and trace schemas for analysis tasks."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

TaskStatusFilter = Literal[
    "queued",
    "running",
    "retrying",
    "awaiting_review",
    "completed",
    "partial",
    # Decision 42 step 2a-1: ended without delivering a report or answer.
    "incomplete",
    "failed",
    "cancelled",
    # Rows from before waiting_user (decision 42); no longer written.
    "needs_clarification",
    "waiting_user",
]


class DailyTaskMetricOut(BaseModel):
    date: str
    total_tasks: int
    completed_tasks: int
    partial_tasks: int
    incomplete_tasks: int
    failed_tasks: int
    cancelled_tasks: int
    completion_rate: float


class FailureReasonCountOut(BaseModel):
    reason: str
    count: int


class TaskMetricsOut(BaseModel):
    total_tasks: int
    terminal_tasks: int
    completed_tasks: int
    partial_tasks: int
    incomplete_tasks: int
    failed_tasks: int
    cancelled_tasks: int
    completion_rate: float
    partial_rate: float
    retry_count: int
    duration_p50_ms: int | None
    duration_p95_ms: int | None
    model_calls: int
    model_tokens: int
    model_cost: str
    rag_sufficient_rate: float | None
    citation_failure_rate: float | None
    daily: list[DailyTaskMetricOut] = Field(default_factory=list)
    failure_reasons: list[FailureReasonCountOut] = Field(default_factory=list)


class ObservabilityTaskItemOut(BaseModel):
    id: int
    conversation_id: int | None
    data_source_id: int | None
    data_source_name: str | None
    status: str
    stage: str
    error_type: str | None
    attempt_count: int
    duration_ms: int | None
    model_calls: int
    model_tokens: int
    model_cost: str
    created_at: datetime
    started_at: datetime | None
    completed_at: datetime | None


class ObservabilityTaskListOut(BaseModel):
    items: list[ObservabilityTaskItemOut]
    next_cursor: int | None
    has_more: bool


class TaskTraceEventOut(BaseModel):
    id: int
    execution_attempt_id: int
    sequence: int
    event_type: str
    node_name: str | None
    tool_name: str | None
    status: str | None
    error_code: str | None
    duration_ms: int | None
    created_at: datetime


class TaskTraceModelCallOut(BaseModel):
    id: int
    execution_attempt_id: int | None
    node_name: str
    provider: str
    model_name: str
    prompt_version: str | None
    served_model: str | None = None
    prompt_cache_hit_tokens: int | None = None
    prompt_cache_miss_tokens: int | None = None
    billing_status: str
    prompt_tokens: int
    completion_tokens: int
    cost: str | None
    duration_ms: int
    result_category: str
    error_code: str | None
    created_at: datetime


class TaskTraceToolCallOut(BaseModel):
    id: int
    execution_attempt_id: int | None
    tool_name: str
    tool_contract_version: str
    status: str
    error_code: str | None
    error_class: str | None
    attempt_no: int
    duration_ms: int | None
    created_at: datetime


class TaskTraceOut(BaseModel):
    task: ObservabilityTaskItemOut
    events: list[TaskTraceEventOut]
    model_calls: list[TaskTraceModelCallOut]
    tool_calls: list[TaskTraceToolCallOut]
    truncated: bool
