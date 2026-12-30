"""Conversation HTTP API."""

from typing import Annotated

from app.core.exceptions import TaskAdmissionLimitError, TaskCapacityAdmissionError
from app.db.session import get_db
from app.modules.conversations.idempotency import (
    ConversationMessageIdempotencyConflictError,
    InvalidIdempotencyKeyError,
)
from app.modules.conversations.repository import get_assistant_message_by_task_id
from app.modules.conversations.review_hold import held_messages, held_text
from app.modules.conversations.schemas import (
    ConversationCreate,
    ConversationMessageAccepted,
    ConversationMessageCreate,
    ConversationMessageOut,
    ConversationOut,
    ConversationTaskRetryAccepted,
    ExcludedDocument,
    ReportFeedbackCreate,
    ReportFeedbackOut,
)
from app.modules.conversations.service import (
    ConversationDocumentScopeError,
    ConversationInputArtifactScopeError,
    DataSourceNotReadyError,
    cancel_conversation_task_service,
    create_conversation_service,
    create_conversation_task_service,
    get_conversation_messages_service,
    get_conversation_service,
    get_conversation_task_service,
    get_conversations_service,
    resume_waiting_task_service,
    retry_conversation_task_service,
    task_can_retry,
)
from app.modules.organizations.access import (
    CurrentCompanyContext,
    enforce_analysis_rate_limit,
    get_current_company_context,
    require_analysis_permission,
)
from app.modules.runtime.model_governance import ModelBudgetExceeded
from app.modules.runtime.tools.registry import default_registry
from app.modules.runtime.writes import service as writes_service
from app.modules.runtime.writes.feedback_snapshot import extract_trace_id
from app.modules.runtime.writes.platform_models import ReportFeedback
from app.modules.workflow.audit.model_call import ModelCallRecord
from app.modules.workflow.delivery.outbox import publish_analysis_task_event
from app.modules.workflow.lifecycle.checkpoint import WorkflowCheckpoint
from app.modules.workflow.lifecycle.execution_attempt import TaskExecutionAttempt
from app.modules.workflow.schemas import (
    ConversationTaskOut,
    ConversationTaskReviewOut,
)
from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy import func
from sqlalchemy.orm import Session

router = APIRouter()


def _error_response(
    *,
    status_code: int,
    code: str,
    message: str,
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"code": code, "message": message, "details": []},
    )


def _task_observability(db: Session, task) -> dict:
    checkpoint = (
        db.query(WorkflowCheckpoint)
        .join(
            TaskExecutionAttempt,
            WorkflowCheckpoint.execution_attempt_id == TaskExecutionAttempt.id,
        )
        .filter(TaskExecutionAttempt.task_id == task.id)
        .order_by(WorkflowCheckpoint.id.desc())
        .first()
    )
    calls, tokens, cost = (
        db.query(
            func.count(ModelCallRecord.id),
            func.coalesce(
                func.sum(
                    ModelCallRecord.prompt_tokens + ModelCallRecord.completion_tokens
                ),
                0,
            ),
            func.coalesce(func.sum(ModelCallRecord.cost), 0),
        )
        .filter(ModelCallRecord.task_id == task.id)
        .one()
    )
    unknown_cost_calls = (
        db.query(func.count(ModelCallRecord.id))
        .filter(
            ModelCallRecord.task_id == task.id,
            ModelCallRecord.billing_status == "unknown",
        )
        .scalar()
    )
    return {
        "request_id": task.request_id,
        "active_execution_id": task.active_execution_id,
        "latest_checkpoint": (
            {
                "completed_node": checkpoint.completed_node,
                "next_node": checkpoint.next_node,
                "error_code": checkpoint.error_code,
                "recovery_instruction": checkpoint.recovery_instruction,
                "created_at": checkpoint.created_at,
            }
            if checkpoint is not None
            else None
        ),
        "model_usage": {
            "calls": calls,
            "tokens": int(tokens),
            "cost": None if unknown_cost_calls else str(cost),
            "cost_status": "unknown" if unknown_cost_calls else "settled",
            "unknown_cost_calls": unknown_cost_calls,
            "budget": task.model_budget_snapshot,
            "usage": task.model_budget_usage,
        },
    }


def _conversation_task_out(db: Session, task) -> ConversationTaskOut:
    assistant_message = get_assistant_message_by_task_id(db, task_id=task.id)
    result_data = task.result_data or {}
    review_request = task.review_request
    review: ConversationTaskReviewOut | None = None
    if review_request is not None:
        review = ConversationTaskReviewOut.model_validate(
            {
                "id": review_request.id,
                "status": review_request.status,
                "reason_code": review_request.reason_code,
                "decision_note": review_request.decision_note,
                "reviewed_at": review_request.reviewed_at,
            }
        )
    # W0-2a: a pending or rejected draft stays with the reviewers.
    hidden = held_text(review.status if review is not None else None)
    return ConversationTaskOut(
        id=task.id,
        conversation_id=task.conversation_id,
        status=task.status,
        stage=task.stage,
        attempt_count=task.attempt_count,
        duration_ms=task.duration_ms,
        error_type=task.error_type,
        error_message=task.error_message,
        result_summary=hidden or task.result_summary,
        assistant_message_id=assistant_message.id if assistant_message else None,
        assistant_content=(hidden or assistant_message.content)
        if assistant_message
        else None,
        report=task.report,
        report_draft=None if hidden else result_data.get("report_draft"),
        render_mode=result_data.get("render_mode")
        if result_data.get("render_mode") in ("answer", "report")
        else None,
        render_reason=result_data.get("render_reason"),
        answer_result=result_data.get("answer_result"),
        unfinished_explanation=task.unfinished_explanation,
        can_retry=task_can_retry(task),
        budget_wait=task.budget_wait,
        review=review,
        trace_id=extract_trace_id(getattr(task, "trace_context", None)),
        observability=_task_observability(db, task),
        created_at=task.created_at,
        updated_at=task.updated_at,
    )


@router.post(
    "/conversations",
    response_model=ConversationOut,
    status_code=status.HTTP_201_CREATED,
)
def create_conversation_endpoint(
    request_model: ConversationCreate,
    context: CurrentCompanyContext = Depends(require_analysis_permission),
    db: Session = Depends(get_db),
):
    try:
        return create_conversation_service(
            db,
            context=context,
            title=request_model.title,
            data_source_id=request_model.data_source_id,
        )
    except DataSourceNotReadyError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except (PermissionError, ValueError):
        raise HTTPException(status_code=404, detail="company or data source not found")


@router.get("/conversations", response_model=list[ConversationOut])
def list_conversations_endpoint(
    context: CurrentCompanyContext = Depends(get_current_company_context),
    db: Session = Depends(get_db),
):
    return get_conversations_service(db, context=context)


@router.get("/conversations/{conversation_id}", response_model=ConversationOut)
def get_conversation_endpoint(
    conversation_id: int,
    context: CurrentCompanyContext = Depends(get_current_company_context),
    db: Session = Depends(get_db),
):
    conversation = get_conversation_service(
        db,
        conversation_id=conversation_id,
        context=context,
    )
    if conversation is None:
        raise HTTPException(status_code=404, detail="conversation not found")
    return conversation


@router.get(
    "/conversations/{conversation_id}/messages",
    response_model=list[ConversationMessageOut],
)
def list_conversation_messages_endpoint(
    conversation_id: int,
    context: CurrentCompanyContext = Depends(get_current_company_context),
    db: Session = Depends(get_db),
):
    messages = get_conversation_messages_service(
        db,
        conversation_id=conversation_id,
        context=context,
    )
    if messages is None:
        raise HTTPException(status_code=404, detail="conversation not found")
    hidden = held_messages(db, messages)
    # Copies, so the masked text is never flushed back to the rows.
    return [
        ConversationMessageOut.model_validate(message).model_copy(
            update={"content": hidden[message.id]}
        )
        if message.id in hidden
        else message
        for message in messages
    ]


@router.get(
    "/conversations/{conversation_id}/tasks/{task_id}",
    response_model=ConversationTaskOut,
)
def get_conversation_task_endpoint(
    conversation_id: int,
    task_id: int,
    context: CurrentCompanyContext = Depends(get_current_company_context),
    db: Session = Depends(get_db),
):
    task = get_conversation_task_service(
        db,
        conversation_id=conversation_id,
        task_id=task_id,
        context=context,
    )
    if task is None:
        raise HTTPException(status_code=404, detail="task not found")
    return _conversation_task_out(db, task)


@router.post(
    "/conversations/{conversation_id}/tasks/{task_id}/cancel",
    response_model=ConversationTaskOut,
)
def cancel_conversation_task_endpoint(
    conversation_id: int,
    task_id: int,
    context: CurrentCompanyContext = Depends(get_current_company_context),
    db: Session = Depends(get_db),
):
    try:
        task = cancel_conversation_task_service(
            db,
            conversation_id=conversation_id,
            task_id=task_id,
            context=context,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    if task is None:
        raise HTTPException(status_code=404, detail="task not found")
    return _conversation_task_out(db, task)


# Which monthly cap has no room for one more budget segment.  The platform's is
# not named: a company does not see it.
_NO_ROOM = {
    "member": "你本月的模型额度不够再试一次，请联系公司所有者调整额度。",
    "company": "公司本月的模型额度不够再试一次，请联系公司所有者。",
}


@router.post(
    "/conversations/{conversation_id}/tasks/{task_id}/extend-budget",
    response_model=ConversationTaskOut,
    status_code=status.HTTP_202_ACCEPTED,
)
def extend_task_budget_endpoint(
    conversation_id: int,
    task_id: int,
    context: CurrentCompanyContext = Depends(require_analysis_permission),
    db: Session = Depends(get_db),
):
    """W4-3 (#341): go on with a task that waits for budget, or ask an admin when
    that takes more than the member's cap (``budget_wait.approval_expires_at``).

    A later call may still be refused when others spend the month's rest first.
    """
    enforce_analysis_rate_limit(context)
    try:
        resumed = resume_waiting_task_service(
            db,
            conversation_id=conversation_id,
            task_id=task_id,
            context=context,
            extend=True,
        )
    except TaskAdmissionLimitError as exc:
        raise HTTPException(
            status_code=429,
            detail="analysis task admission limit reached",
            headers={"Retry-After": str(exc.retry_after_seconds)},
        ) from exc
    except TaskCapacityAdmissionError as exc:
        raise HTTPException(
            status_code=503,
            detail="analysis task capacity is unavailable",
            headers={"Retry-After": str(exc.retry_after_seconds)},
        ) from exc
    except ModelBudgetExceeded as exc:
        raise HTTPException(
            status_code=409,
            detail=_NO_ROOM.get(exc.layer, "本月的模型额度不够再试一次。"),
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return _resumed_out(db, resumed)


@router.post(
    "/conversations/{conversation_id}/tasks/{task_id}/decline-budget",
    response_model=ConversationTaskOut,
    status_code=status.HTTP_202_ACCEPTED,
)
def decline_task_budget_endpoint(
    conversation_id: int,
    task_id: int,
    context: CurrentCompanyContext = Depends(require_analysis_permission),
    db: Session = Depends(get_db),
):
    """W4-3 (#341): end a task that waits for budget with what it already has.

    That may still pay for one call, the unfinished explanation.
    """
    try:
        resumed = resume_waiting_task_service(
            db,
            conversation_id=conversation_id,
            task_id=task_id,
            context=context,
            extend=False,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return _resumed_out(db, resumed)


def _resumed_out(db: Session, resumed) -> ConversationTaskOut:
    if resumed is None:
        raise HTTPException(status_code=404, detail="task not found")
    task, event_id = resumed
    if event_id is not None:
        publish_analysis_task_event(db, event_id=event_id)
    return _conversation_task_out(db, task)


@router.post(
    "/conversations/{conversation_id}/tasks/{task_id}/retry",
    response_model=ConversationTaskRetryAccepted,
    status_code=status.HTTP_202_ACCEPTED,
)
def retry_conversation_task_endpoint(
    conversation_id: int,
    task_id: int,
    request: Request,
    context: CurrentCompanyContext = Depends(require_analysis_permission),
    db: Session = Depends(get_db),
):
    enforce_analysis_rate_limit(context)
    try:
        bundle = retry_conversation_task_service(
            db,
            conversation_id=conversation_id,
            task_id=task_id,
            context=context,
            request_id=request.state.request_id,
        )
    except TaskAdmissionLimitError as exc:
        raise HTTPException(
            status_code=429,
            detail="analysis task admission limit reached",
            headers={"Retry-After": str(exc.retry_after_seconds)},
        ) from exc
    except TaskCapacityAdmissionError as exc:
        raise HTTPException(
            status_code=503,
            detail="analysis task capacity is unavailable",
            headers={"Retry-After": str(exc.retry_after_seconds)},
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    if bundle is None:
        raise HTTPException(status_code=404, detail="task not found")

    publish_analysis_task_event(db, event_id=bundle.outbox_event_id)
    return ConversationTaskRetryAccepted(
        task_id=bundle.task.id,
        status="queued",
        assistant_message=ConversationMessageOut.model_validate(
            bundle.assistant_message
        ),
    )


@router.post(
    "/conversations/{conversation_id}/tasks/{task_id}/feedback",
    response_model=ReportFeedbackOut,
    status_code=status.HTTP_200_OK,
)
def submit_task_feedback_endpoint(
    conversation_id: int,
    task_id: int,
    payload: ReportFeedbackCreate,
    context: CurrentCompanyContext = Depends(get_current_company_context),
    db: Session = Depends(get_db),
):
    task = get_conversation_task_service(
        db,
        conversation_id=conversation_id,
        task_id=task_id,
        context=context,
    )
    if task is None:
        raise HTTPException(status_code=404, detail="task not found")
    if task.status not in {"completed", "partial"} or not task.report:
        raise HTTPException(status_code=409, detail="report is not ready for feedback")
    definition = default_registry().get("feedback_submit")
    assert definition is not None, "feedback_submit is registered in the catalog"
    savepoint = db.begin_nested()
    operation = writes_service.propose(
        db,
        company_id=context.company.id,
        task_id=task.id,
        actor_id=context.user.id,
        definition=definition,
        arguments={
            "task_id": task.id,
            "kind": payload.kind,
            "comment": payload.comment,
        },
        key_extra=f"user:{context.user.id}",
    )
    if operation.status != "applied":
        error_code = operation.error_code
        savepoint.rollback()
        if error_code == "report_not_readable":
            raise HTTPException(
                status_code=403, detail="report feedback is not permitted"
            )
        raise HTTPException(status_code=409, detail="feedback could not be recorded")
    feedback_id = (operation.result or {}).get("feedback_id")
    if not isinstance(feedback_id, int):
        savepoint.rollback()
        raise HTTPException(status_code=409, detail="feedback could not be recorded")
    feedback_row = (
        db.query(ReportFeedback.id, ReportFeedback.trace_id)
        .filter(ReportFeedback.id == feedback_id, ReportFeedback.deleted_at.is_(None))
        .first()
    )
    if feedback_row is None:
        savepoint.rollback()
        raise HTTPException(status_code=409, detail="feedback could not be recorded")
    savepoint.commit()
    db.commit()
    return ReportFeedbackOut(
        write_operation_id=operation.id,
        feedback_id=feedback_id,
        task_id=task.id,
        kind=payload.kind,
        comment=payload.comment,
        status=operation.status,
        trace_id=feedback_row.trace_id,
    )


@router.post(
    "/conversations/{conversation_id}/messages",
    response_model=ConversationMessageAccepted,
    status_code=status.HTTP_202_ACCEPTED,
)
def create_conversation_message_endpoint(
    conversation_id: int,
    request_model: ConversationMessageCreate,
    request: Request,
    response: Response,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    context: CurrentCompanyContext = Depends(require_analysis_permission),
    db: Session = Depends(get_db),
) -> ConversationMessageAccepted | JSONResponse:
    enforce_analysis_rate_limit(context)
    try:
        bundle = create_conversation_task_service(
            db,
            conversation_id=conversation_id,
            context=context,
            content=request_model.content,
            document_ids=request_model.document_ids,
            artifact_version_ids=request_model.artifact_version_ids,
            analysis_depth=request_model.analysis_depth,
            request_id=request.state.request_id,
            idempotency_key=idempotency_key,
        )
    except InvalidIdempotencyKeyError:
        return _error_response(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            code="invalid_idempotency_key",
            message="请求头 Idempotency-Key 无效，长度需在 1 到 128 个字符之间。",
        )
    except ConversationMessageIdempotencyConflictError:
        return _error_response(
            status_code=status.HTTP_409_CONFLICT,
            code="idempotency_key_conflict",
            message="幂等键已被不同消息内容使用。",
        )
    except (ConversationDocumentScopeError, ConversationInputArtifactScopeError) as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except DataSourceNotReadyError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except TaskAdmissionLimitError as exc:
        raise HTTPException(
            status_code=429,
            detail="analysis task admission limit reached",
            headers={"Retry-After": str(exc.retry_after_seconds)},
        ) from exc
    except TaskCapacityAdmissionError as exc:
        raise HTTPException(
            status_code=503,
            detail="analysis task capacity is unavailable",
            headers={"Retry-After": str(exc.retry_after_seconds)},
        ) from exc
    if bundle is None:
        raise HTTPException(status_code=404, detail="conversation not found")

    assistant_message = ConversationMessageOut.model_validate(bundle.assistant_message)
    if bundle.replayed:
        response.status_code = status.HTTP_200_OK
        response.headers["Idempotency-Replayed"] = "true"
        hidden = held_messages(db, [bundle.assistant_message])
        if bundle.assistant_message.id in hidden:
            assistant_message = assistant_message.model_copy(
                update={"content": hidden[bundle.assistant_message.id]}
            )
    else:
        publish_analysis_task_event(db, event_id=bundle.outbox_event_id)

    return ConversationMessageAccepted(
        task_id=bundle.task.id,
        status="queued",
        user_message=ConversationMessageOut.model_validate(bundle.user_message),
        assistant_message=assistant_message,
        excluded_documents=[
            ExcludedDocument(**item) for item in bundle.excluded_documents
        ],
    )
