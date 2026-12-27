from copy import deepcopy
from dataclasses import dataclass

from app.core.config.snapshot import build_config_snapshot, config_snapshot_hash
from app.core.exceptions import TaskAdmissionLimitError
from app.core.settings import get_settings
from app.core.tracing import current_traceparent
from app.db.clock import database_now
from app.modules.conversations.models import WAITING_FOR_USER, ConversationMessage
from app.modules.conversations.state import STATE_SNAPSHOT_KEY
from app.modules.runtime.model_governance import (
    BUDGET_EXTENSION_KEY,
    ModelBudgetExceeded,
    add_budget_segment,
    budget_extensions_left,
)
from app.modules.workflow.audit.model_call import (
    CANCELLED_BEFORE_SETTLEMENT,
    ModelCallRecord,
)
from app.modules.workflow.delivery.outbox import cancel_unclaimed_analysis_task_event
from app.modules.workflow.lifecycle.budget_approval import (
    ApprovalClosed,
    has_expired,
    open_approval,
    record_step,
    request_approval,
)
from app.modules.workflow.lifecycle.capacity import require_task_capacity
from app.modules.workflow.lifecycle.execution_attempt import TaskExecutionAttempt
from app.modules.workflow.lifecycle.model_budget import configured_model_budget
from app.modules.workflow.lifecycle.task_state import require_task_transition
from app.modules.workflow.lifecycle.versioning import workflow_policy_snapshot
from app.modules.workflow.models import (
    AnalysisTask,
    AnalysisTaskDocument,
    AnalysisTaskInputArtifactVersion,
)
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

_INFLIGHT_TASK_STATUSES = ("queued", "running", "retrying")
_ADMISSION_LOCK_NAMESPACE = 9_743


def _admit_task(db: Session, *, company_id: int, settings) -> None:
    require_task_capacity(settings)
    # ponytail: global admission lock serializes local task creation; split locks only after measured contention.
    db.execute(
        text("SELECT pg_advisory_xact_lock(:namespace, :scope_id)"),
        {"namespace": _ADMISSION_LOCK_NAMESPACE, "scope_id": 0},
    )
    global_inflight = (
        db.query(AnalysisTask)
        .filter(AnalysisTask.status.in_(_INFLIGHT_TASK_STATUSES))
        .count()
    )
    if global_inflight >= settings.analysis_task_global_inflight_limit:
        raise TaskAdmissionLimitError(
            scope="global",
            limit=settings.analysis_task_global_inflight_limit,
            retry_after_seconds=settings.analysis_task_admission_retry_after_seconds,
        )

    db.execute(
        text("SELECT pg_advisory_xact_lock(:namespace, :scope_id)"),
        {"namespace": _ADMISSION_LOCK_NAMESPACE, "scope_id": company_id},
    )
    company_inflight = (
        db.query(AnalysisTask)
        .filter(
            AnalysisTask.company_id == company_id,
            AnalysisTask.status.in_(_INFLIGHT_TASK_STATUSES),
        )
        .count()
    )
    if company_inflight >= settings.analysis_task_company_inflight_limit:
        raise TaskAdmissionLimitError(
            scope="company",
            limit=settings.analysis_task_company_inflight_limit,
            retry_after_seconds=settings.analysis_task_admission_retry_after_seconds,
        )


def create_task(
    db: Session,
    user_id: int,
    question: str,
    *,
    conversation_id: int | None = None,
    input_message_id: int | None = None,
    context_snapshot: dict | None = None,
    company_id: int | None = None,
    data_source_id: int | None = None,
    schema_snapshot_id: int | None = None,
    document_ids: list[int] | None = None,
    input_artifact_version_ids: list[int] | None = None,
    parent_task_id: int | None = None,
    request_id: str | None = None,
) -> AnalysisTask:
    settings = get_settings()
    if company_id is not None:
        _admit_task(db, company_id=company_id, settings=settings)
    config_snapshot = build_config_snapshot(settings)
    record = AnalysisTask(
        user_id=user_id,
        question=question,
        status="queued",
        conversation_id=conversation_id,
        input_message_id=input_message_id,
        context_snapshot=context_snapshot,
        company_id=company_id,
        data_source_id=data_source_id,
        schema_snapshot_id=schema_snapshot_id,
        parent_task_id=parent_task_id,
        request_id=request_id,
        trace_context=current_traceparent(),
        config_snapshot=config_snapshot,
        config_snapshot_hash=config_snapshot_hash(config_snapshot),
        workflow_policy_snapshot=workflow_policy_snapshot(
            settings.workflow_release_version
        ),
        model_policy_snapshot={
            "primary_model": f"{settings.llm_provider}:{settings.llm_model}",
            "fallback_models": [],
            **({"tier_models": tiers} if (tiers := settings.tier_models()) else {}),
            "require_json": False,
            "allow_tool_calling": False,
            "timeout_seconds": settings.llm_timeout_seconds,
            "max_output_tokens": settings.llm_max_output_tokens,
            "max_attempts": 3,
            "model_pricing": {
                "version": settings.model_price_table_version,
                "entries": deepcopy(settings.model_price_table),
            },
        },
        model_budget_snapshot=configured_model_budget(
            settings,
            state_extract=STATE_SNAPSHOT_KEY in (context_snapshot or {}),
            # Only a conversation's task leaves messages to summarize.
            summary=settings.conversation_summary_mode != "off"
            and context_snapshot is not None,
            unfinished_explanation=settings.unfinished_explanation_enabled,
            content_check=settings.content_check_mode != "off",
        ),
    )
    db.add(record)
    db.flush()
    for document_id in document_ids or []:
        db.add(AnalysisTaskDocument(task_id=record.id, document_id=document_id))
    for position, artifact_version_id in enumerate(input_artifact_version_ids or []):
        db.add(
            AnalysisTaskInputArtifactVersion(
                task_id=record.id,
                artifact_version_id=artifact_version_id,
                position=position,
            )
        )
    db.refresh(record)
    return record


def get_task_document_ids(db: Session, *, task_id: int) -> list[int]:
    return [
        document_id
        for (document_id,) in (
            db.query(AnalysisTaskDocument.document_id)
            .filter(AnalysisTaskDocument.task_id == task_id)
            .order_by(AnalysisTaskDocument.document_id)
            .all()
        )
    ]


def get_task_input_artifact_version_ids(db: Session, *, task_id: int) -> list[int]:
    return [
        artifact_version_id
        for (artifact_version_id,) in (
            db.query(AnalysisTaskInputArtifactVersion.artifact_version_id)
            .filter(AnalysisTaskInputArtifactVersion.task_id == task_id)
            .order_by(AnalysisTaskInputArtifactVersion.position)
            .all()
        )
    ]


def get_task_by_id(db: Session, task_id: int, user_id: int) -> AnalysisTask | None:
    return (
        db.query(AnalysisTask)
        .filter(
            AnalysisTask.id == task_id,
            AnalysisTask.user_id == user_id,
        )
        .first()
    )


def get_tasks(db: Session, user_id: int) -> list[AnalysisTask]:
    return (
        db.query(AnalysisTask)
        .filter(
            AnalysisTask.user_id == user_id,
        )
        .order_by(AnalysisTask.id.desc())
        .all()
    )


def lock_for_cancel(db: Session, task: AnalysisTask) -> str | None:
    """W0-13: row-lock and re-read the task; why it cannot be cancelled, or None.

    The lock makes a cancel and a concurrent finish, approval or rejection
    leave one winner: whoever commits second sees the first one's status.
    """
    db.refresh(task, with_for_update=True)
    if task.status not in {"queued", "running", "retrying"}:
        return f"task {task.id} cannot be cancelled from status {task.status}"
    if (task.result_data or {}).get("review_publish_only"):
        # An approved report waiting to be published; cancelling would leave
        # the review approved and the task cancelled.
        return f"task {task.id} is publishing an approved report"
    return None


def _requeue_waiting(db: Session, task: AnalysisTask, result_data: dict | None) -> None:
    require_task_transition(task.status, "queued")
    task.status = "queued"
    task.stage = "queued"
    task.completed_at = None
    task.result_summary = None
    task.result_data = result_data


@dataclass(frozen=True)
class BudgetApproval:
    """An admin's yes; ``approver_id`` is only for the audit trail."""

    request_id: int
    approver_id: int


def extend_task_budget(
    db: Session,
    task: AnalysisTask,
    *,
    company_id: int,
    approval: BudgetApproval | None = None,
) -> bool:
    """W4-3 (#341): one more budget segment for a waiting task, which goes on from
    its checkpoint.  Room in the monthly caps now is no promise for later calls.

    False when the member's cap has no room and the task now waits for an admin,
    whose ``approval`` lifts that cap for this segment only.
    """
    settings = get_settings()
    _admit_task(db, company_id=company_id, settings=settings)
    db.refresh(task, with_for_update=True)
    if approval is None:
        if not (task.budget_wait or {}).get("can_extend"):
            raise ValueError("当前任务不能继续尝试，请刷新页面查看最新状态。")
        try:
            add_budget_segment(db, task=task)
        except ModelBudgetExceeded as exc:
            if exc.layer != "member" or not settings.task_budget_approval_enabled:
                raise
            request_approval(db, task)
            return False
    else:
        asked = open_approval(task)
        if (
            asked is None
            or asked["id"] != approval.request_id
            or has_expired(db, asked)
        ):
            raise ApprovalClosed
        if (
            not settings.task_budget_extension_enabled
            or not settings.task_budget_approval_enabled
            or budget_extensions_left(task) <= 0
        ):
            raise ValueError("追加预算的审批已关闭，不能批准；可以拒绝。")
        add_budget_segment(db, task=task, approval_id=approval.request_id)
        record_step(
            db,
            task,
            "approved",
            actor_id=approval.approver_id,
            amount=asked["amount"],
            request_id=approval.request_id,
        )
    _requeue_waiting(db, task, None)
    return True


def wrap_up_task(db: Session, task: AnalysisTask) -> None:
    """W4-3 (#341): end a waiting task as if it could not have gone on."""
    db.refresh(task, with_for_update=True)
    if task.budget_wait is None:
        raise ValueError("当前任务没有在等待选择，请刷新页面查看最新状态。")
    result = task.result_data or {}
    waiting = dict(result[BUDGET_EXTENSION_KEY])
    if (asked := waiting.pop("approval", None)) is not None:
        record_step(
            db,
            task,
            "withdrawn",
            actor_id=task.user_id,
            amount=asked["amount"],
            request_id=asked["id"],
        )
    _requeue_waiting(
        db,
        task,
        {**result, BUDGET_EXTENSION_KEY: {**waiting, "wrap_up": True}},
    )


def first_unfinished_reply_id(
    db: Session, *, conversation_id: int, after_message_id: int
) -> int | None:
    """#302: the oldest reply after ``after_message_id`` whose text is still to come.

    Not one that waits for the user: they may never come back to it.
    """
    return (
        db.query(func.min(ConversationMessage.id))
        .join(AnalysisTask, AnalysisTask.id == ConversationMessage.analysis_task_id)
        .filter(
            ConversationMessage.conversation_id == conversation_id,
            ConversationMessage.id > after_message_id,
            AnalysisTask.status.in_((*_INFLIGHT_TASK_STATUSES, "awaiting_review")),
        )
        .scalar()
    )


def close_answered_questions(
    db: Session, *, conversation_id: int, answer_message_id: int
) -> list[AnalysisTask]:
    """#262: complete the tasks whose question back this user message answers.

    Those are the ones asked since the user's previous message.  Older ones were
    already answered before this existed, and their rows are left as they are.
    """
    previous_message_at = (
        select(func.max(ConversationMessage.created_at))
        .where(
            ConversationMessage.conversation_id == conversation_id,
            ConversationMessage.role == "user",
            ConversationMessage.id < answer_message_id,
        )
        .scalar_subquery()
    )
    tasks = (
        db.query(AnalysisTask)
        .filter(
            AnalysisTask.conversation_id == conversation_id,
            AnalysisTask.status.in_(WAITING_FOR_USER),
            # Never set on a task that waits for budget (#341).
            AnalysisTask.clarification_status == "waiting",
            AnalysisTask.completed_at >= previous_message_at,
        )
        .order_by(AnalysisTask.id)
        .with_for_update()
        .all()
    )
    for task in tasks:
        require_task_transition(task.status, "completed")
        task.status = "completed"
        task.clarification_status = "answered"
    return tasks


def cancel_task(db: Session, task: AnalysisTask):
    require_task_transition(task.status, "cancelled")
    execution_id = task.active_execution_id
    task.status = "cancelled"
    task.completed_at = database_now(db)
    task.active_execution_id = None
    if execution_id is not None:
        attempt = (
            db.query(TaskExecutionAttempt)
            .filter(
                TaskExecutionAttempt.task_id == task.id,
                TaskExecutionAttempt.execution_id == execution_id,
                TaskExecutionAttempt.status == "running",
            )
            .one_or_none()
        )
        if attempt is not None:
            attempt.status = "cancelled"
            attempt.finished_at = database_now(db)
            # Its Worker may still get the answer and its real cost, so the call
            # stays reserved; settle_cancelled_calls closes it if the Worker died.
            db.query(ModelCallRecord).filter_by(
                execution_attempt_id=attempt.id, billing_status="reserved"
            ).update(
                {ModelCallRecord.error_code: CANCELLED_BEFORE_SETTLEMENT},
                synchronize_session=False,
            )
    cancel_unclaimed_analysis_task_event(db, task_id=task.id)
    db.flush()
    return task
