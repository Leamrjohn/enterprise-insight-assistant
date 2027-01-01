from datetime import datetime
from typing import Any, Literal

from app.modules.reporting.schemas import FinalAnalysisReport
from pydantic import BaseModel

TaskStatus = Literal[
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


class ConversationTaskReviewOut(BaseModel):
    id: int
    status: Literal["pending", "approved", "rejected"]
    reason_code: str
    decision_note: str | None
    reviewed_at: datetime | None


class TaskCreate(BaseModel):
    """创建任务时客户端发送的请求体"""

    question: str


class TaskOut(BaseModel):
    """服务端返回的任务信息"""

    id: int
    user_id: int
    document_id: int | None = None
    conversation_id: int | None = None
    input_message_id: int | None = None
    question: str
    status: TaskStatus
    stage: str
    attempt_count: int
    celery_task_id: str | None = None
    error_type: str | None = None
    duration_ms: int | None = None
    result_summary: str | None = None
    report: FinalAnalysisReport | None = None
    result_data: dict[str, Any] | None = None
    error_message: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None

    model_config = {"from_attributes": True}


class UnfinishedExplanationOut(BaseModel):
    """W4-4 (decision 38): why a task ended without finishing, in five parts."""

    wanted: str
    done: list[str]
    met: list[str]
    stopped: str
    advice: str


class BudgetWaitOut(BaseModel):
    """W4-3 (#341): the choice a task that spent its budget waits for."""

    can_extend: bool
    remaining: int
    # Set while an admin has not answered the request for more (a segment over
    # the member's monthly cap).
    approval_expires_at: datetime | None = None


class ConversationTaskOut(BaseModel):
    """Stable task view used by the chat page while polling."""

    id: int
    conversation_id: int | None
    status: TaskStatus
    stage: str
    attempt_count: int
    duration_ms: int | None
    error_type: str | None
    error_message: str | None
    result_summary: str | None
    assistant_message_id: int | None
    assistant_content: str | None
    report: FinalAnalysisReport | None
    report_draft: FinalAnalysisReport | None = None
    # P0.5: code-decided display; None for tasks finished before P0.5.
    render_mode: Literal["answer", "report"] | None = None
    render_reason: str | None = None
    # Decision 42: what answer the user got; None for older or open tasks.
    answer_result: dict[str, Any] | None = None
    # W4-4: None unless the switch is on and the task ended without finishing.
    unfinished_explanation: UnfinishedExplanationOut | None = None
    # Issues #252, #257: whether retrying this task is allowed and useful.
    can_retry: bool = False
    # W4-3 (#341): None unless the task waits for its user to add budget.
    budget_wait: BudgetWaitOut | None = None
    review: ConversationTaskReviewOut | None = None
    trace_id: str | None = None
    observability: dict[str, Any] | None = None
    created_at: datetime | None
    updated_at: datetime | None
