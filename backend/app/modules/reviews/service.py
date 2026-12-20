"""Deterministic human-review policy and approval state transitions."""

from dataclasses import dataclass
from datetime import datetime, timezone

from app.modules.conversations.repository import get_assistant_message_by_task_id
from app.modules.identity.models import User
from app.modules.reporting.schemas import FinalAnalysisReport
from app.modules.reviews.models import ReviewRequest
from app.modules.workflow.delivery.outbox import create_analysis_task_event
from app.modules.workflow.lifecycle.task_state import require_task_transition
from app.modules.workflow.models import AnalysisTask
from sqlalchemy.orm import Session

HIGH_RISK_REASON = "causal_hypothesis_requires_human_review"


@dataclass(frozen=True)
class ApprovedReviewBundle:
    task: AnalysisTask
    outbox_event_id: int


def human_review_reason(
    report: FinalAnalysisReport,
    *,
    review_policy: str,
    render_mode: str,
    suspected_data_present: bool,
) -> str | None:
    """P0.5 review policy; code decides, never the Reviewer model.

    off: never. strict: any hypothesis or formal report. auto (default, and any
    unknown value): only a formal report built on data marked as suspected.
    A hypothesis alone no longer waits for review; it is published labelled
    "待核验" with its support level.
    """
    # shortcut: no irreversible external write exists yet; when one is added it
    # must always require review, whatever the policy.
    if report.status != "completed" or review_policy == "off":
        return None
    if review_policy == "strict" and (
        bool(report.hypotheses) or render_mode == "report"
    ):
        return "review_policy_strict"
    if suspected_data_present and render_mode == "report":
        return "suspected_data_formal_report"
    return None


def create_review_request(
    db: Session, *, task: AnalysisTask, reason_code: str = HIGH_RISK_REASON
) -> ReviewRequest:
    if task.company_id is None:
        raise ValueError("human review requires a company-scoped task")
    request = ReviewRequest(
        task_id=task.id,
        company_id=task.company_id,
        reason_code=reason_code,
    )
    db.add(request)
    return request


def _locked_request(
    db: Session, *, request_id: int, company_id: int
) -> tuple[ReviewRequest | None, AnalysisTask | None]:
    """W0-13: the request and its task, row-locked and re-read.

    Locks the task first, then the request (the order every writer of a task
    uses), so a concurrent decision, cancel or worker waits and then sees the
    committed outcome instead of overwriting it.
    """
    found = (
        db.query(ReviewRequest.task_id)
        .filter(ReviewRequest.id == request_id, ReviewRequest.company_id == company_id)
        .first()
    )
    if found is None:
        return None, None
    task = (
        db.query(AnalysisTask)
        .filter(AnalysisTask.id == found.task_id)
        .populate_existing()
        .with_for_update()
        .one_or_none()
    )
    request = (
        db.query(ReviewRequest)
        .filter(ReviewRequest.id == request_id)
        .populate_existing()
        .with_for_update()
        .one()
    )
    return request, task


def approve_review_request(
    db: Session, *, request_id: int, company_id: int, reviewer: User, note: str | None
) -> ApprovedReviewBundle | None:
    request, task = _locked_request(db, request_id=request_id, company_id=company_id)
    if request is None:
        return None
    if (
        task is None
        or request.status != "pending"
        or task.status != "awaiting_review"
        or task.company_id != company_id
    ):
        raise ValueError("review request is not awaiting approval")
    draft = (task.result_data or {}).get("report_draft")
    report = FinalAnalysisReport.model_validate(draft)
    if report.status != "completed":
        raise ValueError("only a completed report draft can be approved")

    now = datetime.now(timezone.utc)
    request.status = "approved"
    request.reviewer_id = reviewer.id
    request.decision_note = note
    request.reviewed_at = now
    require_task_transition(task.status, "queued")
    task.status = "queued"
    task.stage = "queued"
    task.completed_at = None
    task.error_type = None
    task.error_message = None
    task.result_data = {
        **(task.result_data or {}),
        "review_publish_only": True,
        "publication": {
            "decision": "awaiting_human_review",
            "report_location": "report_draft",
            "reason_code": "approved_pending_publish",
        },
    }
    message = get_assistant_message_by_task_id(db, task_id=task.id)
    if message is not None:
        message.status = "queued"
        message.content = "审核已批准，正在发布已验证的报告。"
    event = create_analysis_task_event(db, task_id=task.id)
    db.commit()
    db.refresh(task)
    return ApprovedReviewBundle(task=task, outbox_event_id=event.id)


def reject_review_request(
    db: Session, *, request_id: int, company_id: int, reviewer: User, note: str | None
) -> AnalysisTask | None:
    request, task = _locked_request(db, request_id=request_id, company_id=company_id)
    if request is None:
        return None
    if (
        task is None
        or request.status != "pending"
        or task.status != "awaiting_review"
        or task.company_id != company_id
    ):
        raise ValueError("review request is not awaiting rejection")

    now = datetime.now(timezone.utc)
    request.status = "rejected"
    request.reviewer_id = reviewer.id
    request.decision_note = note
    request.reviewed_at = now
    require_task_transition(task.status, "partial")
    task.status = "partial"
    task.stage = "completed"
    task.completed_at = now
    task.error_type = "human_review_rejected"
    task.error_message = "报告草稿未获人工批准，未发布正式结论。"
    task.result_summary = "人工审核未通过，报告未发布。"
    task.result_data = {
        **(task.result_data or {}),
        "review_publish_only": False,
        "review": {"status": "rejected", "reason_code": request.reason_code},
        "publication": {
            "decision": "not_published",
            "report_location": "report_draft",
            "reason_code": "human_review_rejected",
        },
    }
    message = get_assistant_message_by_task_id(db, task_id=task.id)
    if message is not None:
        message.status = "partial"
        message.content = task.result_summary
    db.commit()
    db.refresh(task)
    return task
