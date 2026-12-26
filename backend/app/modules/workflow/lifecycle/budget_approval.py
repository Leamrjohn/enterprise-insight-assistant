"""W4-3 (#341): a budget segment over its member's monthly cap waits for an admin.

The open request is ``result_data[BUDGET_EXTENSION_KEY]["approval"]`` of the waiting
task, so the task's row lock settles who answers first.  Its id is the workflow event
that recorded it; every answer adds another event, in the same commit.
"""

from datetime import datetime, timedelta
from typing import Any, Literal

from app.db.clock import database_now
from app.modules.conversations.repository import (
    get_assistant_message_by_task_id,
    touch_conversation,
)
from app.modules.runtime.model_governance import BUDGET_EXTENSION_KEY, segment_cost
from app.modules.workflow.audit.events import append_workflow_event
from app.modules.workflow.audit.events_models import WorkflowEvent
from app.modules.workflow.lifecycle.execution import keep_extracted_state
from app.modules.workflow.lifecycle.execution_attempt import TaskExecutionAttempt
from app.modules.workflow.lifecycle.task_state import require_task_transition
from app.modules.workflow.models import AnalysisTask
from sqlalchemy.orm import Query, Session

# shortcut: one wait for every company; a company setting if one needs another.
APPROVAL_TIMEOUT = timedelta(hours=24)
REQUESTED_MESSAGE = (
    "再用一份预算会超过你本月的模型额度，已向公司管理员申请。"
    "获批后会自动接着分析，目前查到的内容已保存。"
)
Refusal = Literal["budget_approval_rejected", "budget_approval_expired"]
_ENDINGS: dict[Refusal, str] = {
    "budget_approval_rejected": "追加预算的申请没有获批，本次分析未完成。",
    "budget_approval_expired": "追加预算的申请到期没有人处理，本次分析未完成。",
}


class ApprovalClosed(ValueError):
    """The request was answered, withdrawn or has expired."""

    def __init__(self) -> None:
        super().__init__("这个申请已处理、已撤回或已过期，请刷新页面。")


def open_requests(db: Session) -> Query[AnalysisTask]:
    """The tasks that wait for an admin's answer; the caller filters by company."""
    return db.query(AnalysisTask).filter(
        AnalysisTask.status == "waiting_user",
        AnalysisTask.result_data[(BUDGET_EXTENSION_KEY, "approval", "id")].as_integer()
        > 0,
    )


def open_approval(task: AnalysisTask) -> dict[str, Any] | None:
    if task.status != "waiting_user":
        return None
    return ((task.result_data or {}).get(BUDGET_EXTENSION_KEY) or {}).get("approval")


def has_expired(db: Session, approval: dict[str, Any]) -> bool:
    return datetime.fromisoformat(approval["expires_at"]) <= database_now(db)


def record_step(
    db: Session,
    task: AnalysisTask,
    step: Literal["requested", "approved", "rejected", "expired", "withdrawn"],
    *,
    actor_id: int | None,
    amount: str,
    request_id: int | None = None,
) -> WorkflowEvent:
    """The audit trail.  ``actor_id`` is None when nobody answered in time;
    the request itself passes no ``request_id``, for the event's own id is it."""
    attempt = (
        db.query(TaskExecutionAttempt)
        .filter(TaskExecutionAttempt.task_id == task.id)
        .order_by(TaskExecutionAttempt.id.desc())
        .first()
    )
    assert attempt is not None, "a task that waits for budget has run"
    event = append_workflow_event(
        db,
        attempt=attempt,
        company_id=task.company_id,
        event_type=f"budget_approval_{step}",
        status=step,
        details={"actor_id": actor_id, "amount": amount},
    )
    event.details = {**event.details, "request_id": request_id or event.id}
    return event


def request_approval(db: Session, task: AnalysisTask) -> None:
    """Ask for one more segment; the caller holds the waiting task's row lock."""
    amount = format(segment_cost(task.model_budget_snapshot), "f")
    event = record_step(db, task, "requested", actor_id=task.user_id, amount=amount)
    now = database_now(db)
    result = task.result_data or {}
    task.result_data = {
        **result,
        BUDGET_EXTENSION_KEY: {
            **result[BUDGET_EXTENSION_KEY],
            "approval": {
                "id": event.id,
                "amount": amount,
                "requested_at": now.isoformat(),
                "expires_at": (now + APPROVAL_TIMEOUT).isoformat(),
            },
        },
    }
    task.result_summary = REQUESTED_MESSAGE
    message = get_assistant_message_by_task_id(db, task_id=task.id)
    if message is not None:
        message.content = REQUESTED_MESSAGE


def end_unapproved(
    db: Session,
    task: AnalysisTask,
    *,
    request_id: int,
    reason: Refusal,
    actor_id: int | None,
) -> None:
    """Without a yes the task is incomplete, whatever it found.  Does not commit.

    No Worker and no model call: the user could end the wait with what the task
    has at any time before.
    """
    db.refresh(task, with_for_update=True)
    approval = open_approval(task)
    if approval is None or approval["id"] != request_id:
        raise ApprovalClosed
    record_step(
        db,
        task,
        "rejected" if reason == "budget_approval_rejected" else "expired",
        actor_id=actor_id,
        amount=approval["amount"],
        request_id=request_id,
    )
    require_task_transition(task.status, "incomplete")
    task.status = "incomplete"
    task.stage = "completed"
    task.completed_at = database_now(db)
    task.error_type = reason
    task.error_message = task.result_summary = _ENDINGS[reason]
    task.result_data = {
        "type": reason,
        "answer_result": {"kind": "cannot_answer", "reason_code": reason},
    }
    keep_extracted_state(db, task=task)
    message = get_assistant_message_by_task_id(db, task_id=task.id)
    if message is not None:
        message.status = "incomplete"
        message.content = task.result_summary
    if task.conversation_id is not None:
        touch_conversation(db, conversation_id=task.conversation_id)
