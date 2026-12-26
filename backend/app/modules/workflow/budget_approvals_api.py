"""W4-3 (#341): owners and admins answer their company's requests for a budget
segment over a member's monthly cap.

A request shows who asks and for how much, not the question, nor what the member has
spent: an admin sees neither anywhere else.
"""

from datetime import datetime
from decimal import Decimal

from app.core.exceptions import TaskAdmissionLimitError, TaskCapacityAdmissionError
from app.db.session import get_db
from app.modules.conversations.service import (
    ConversationDocumentScopeError,
    ConversationInputArtifactScopeError,
    resume_waiting_task_service,
)
from app.modules.identity.models import User
from app.modules.organizations.access import CurrentCompanyContext, require_admin
from app.modules.organizations.models import CompanyMember
from app.modules.organizations.roles import may_analyze
from app.modules.runtime.model_governance import (
    BUDGET_EXTENSION_KEY,
    ModelBudgetExceeded,
)
from app.modules.workflow.delivery.outbox import publish_analysis_task_event
from app.modules.workflow.lifecycle.budget_approval import (
    ApprovalClosed,
    end_unapproved,
    has_expired,
    open_approval,
    open_requests,
)
from app.modules.workflow.models import AnalysisTask
from app.modules.workflow.repository import BudgetApproval
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy.orm import Session

router = APIRouter(prefix="/budget-approvals", tags=["budget-approvals"])

_ASKER_CHANGED = "申请人的权限，或这次分析用到的资料已变化，不能批准。"
_GONE = "没有这个申请，或它已处理、已撤回。"


class BudgetApprovalOut(BaseModel):
    id: int
    task_id: int
    user_name: str
    amount: Decimal
    requested_at: datetime
    expires_at: datetime


class BudgetDecisionOut(BaseModel):
    task_id: int
    status: str


def _may_answer(context: CurrentCompanyContext, task: AnalysisTask) -> bool:
    """An admin may not lift the cap the owner set on them; an owner sets caps."""
    return context.role == "owner" or task.user_id != context.user.id


def _requested(
    db: Session, context: CurrentCompanyContext, request_id: int
) -> AnalysisTask:
    task = (
        open_requests(db)
        .filter(
            AnalysisTask.company_id == context.company.id,
            AnalysisTask.result_data[
                (BUDGET_EXTENSION_KEY, "approval", "id")
            ].as_integer()
            == request_id,
        )
        .one_or_none()
    )
    if task is None:
        raise HTTPException(status_code=404, detail=_GONE)
    if not _may_answer(context, task):
        raise HTTPException(status_code=403, detail="不能处理自己的申请。")
    return task


def _asker(
    db: Session, context: CurrentCompanyContext, task: AnalysisTask
) -> CurrentCompanyContext:
    """The task goes on under its asker's rights, as they are now.

    Locked until the approval commits: update_member, which also deactivates the
    account, waits for it, or this waits and reads what it changed.
    """
    membership = (
        db.query(CompanyMember)
        .filter_by(company_id=context.company.id, user_id=task.user_id)
        .populate_existing()
        .with_for_update(read=True)
        .one_or_none()
    )
    user = db.get(User, task.user_id, populate_existing=True)
    if (
        user is None
        or not user.is_active
        or membership is None
        or membership.status != "approved"
        or not may_analyze(membership.role)
    ):
        raise HTTPException(status_code=409, detail=_ASKER_CHANGED)
    return CurrentCompanyContext(
        user=user, company=context.company, membership=membership
    )


@router.get("", response_model=list[BudgetApprovalOut])
def list_budget_approvals(
    context: CurrentCompanyContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    rows = (
        open_requests(db)
        .join(User, User.id == AnalysisTask.user_id)
        .filter(AnalysisTask.company_id == context.company.id)
        .order_by(AnalysisTask.id)
        .with_entities(AnalysisTask, User.name)
        .all()
    )
    return [
        BudgetApprovalOut(task_id=task.id, user_name=name, **approval)
        for task, name in rows
        if _may_answer(context, task)
        and (approval := open_approval(task)) is not None
        and not has_expired(db, approval)
    ]


@router.post(
    "/{request_id}/approve",
    response_model=BudgetDecisionOut,
    status_code=status.HTTP_202_ACCEPTED,
)
def approve_budget_request(
    request_id: int,
    context: CurrentCompanyContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    task = _requested(db, context, request_id)
    assert task.conversation_id is not None, "only a conversation's task waits"
    try:
        resumed = resume_waiting_task_service(
            db,
            conversation_id=task.conversation_id,
            task_id=task.id,
            context=_asker(db, context, task),
            extend=True,
            approval=BudgetApproval(request_id=request_id, approver_id=context.user.id),
        )
    except (TaskAdmissionLimitError, TaskCapacityAdmissionError) as exc:
        raise HTTPException(
            status_code=503,
            detail="现在排队的分析太多，请稍后再批准。",
            headers={"Retry-After": str(exc.retry_after_seconds)},
        ) from exc
    except ModelBudgetExceeded as exc:
        # No approval passes the company's cap; the platform's is not named.
        whose = "公司本月" if exc.layer == "company" else "本月"
        raise HTTPException(
            status_code=409, detail=f"{whose}的模型额度不够，不能批准。"
        ) from exc
    except (
        ConversationDocumentScopeError,
        ConversationInputArtifactScopeError,
    ) as exc:
        # Its own text may name a document this admin may not see.
        raise HTTPException(status_code=409, detail=_ASKER_CHANGED) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if resumed is None:
        raise HTTPException(status_code=404, detail=_GONE)
    task, event_id = resumed
    assert event_id is not None, "an approved segment is queued"
    publish_analysis_task_event(db, event_id=event_id)
    return BudgetDecisionOut(task_id=task.id, status=task.status)


@router.post("/{request_id}/reject", response_model=BudgetDecisionOut)
def reject_budget_request(
    request_id: int,
    context: CurrentCompanyContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    task = _requested(db, context, request_id)
    try:
        end_unapproved(
            db,
            task,
            request_id=request_id,
            reason="budget_approval_rejected",
            actor_id=context.user.id,
        )
        db.commit()
    except ApprovalClosed as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return BudgetDecisionOut(task_id=task.id, status=task.status)
