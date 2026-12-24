"""Deterministic human-review policy and approval state transitions."""

from dataclasses import dataclass
from datetime import datetime, timezone

from app.modules.conversations.repository import get_assistant_message_by_task_id
from app.modules.documents.chunk_repository import standing_citations
from app.modules.documents.chunks import DocumentChunk
from app.modules.documents.models import Documents
from app.modules.documents.repository import visible_document_ids
from app.modules.identity.models import User
from app.modules.reporting.schemas import FinalAnalysisReport, is_review_text
from app.modules.reporting.validation import ReportValidationError, validate_report
from app.modules.reviews.models import ReviewRequest
from app.modules.workflow.delivery.outbox import create_analysis_task_event
from app.modules.workflow.lifecycle.task_state import require_task_transition
from app.modules.workflow.models import (
    AnalysisTask,
    AnalysisTaskDocument,
    AnalysisTaskInputArtifactVersion,
)
from pydantic import ValidationError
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
    # W0-2b: partial reports follow the same policy (they used to skip it).
    if report.status not in ("completed", "partial") or review_policy == "off":
        return None
    if review_policy == "strict" and (
        bool(report.hypotheses) or render_mode == "report"
    ):
        return "review_policy_strict"
    if suspected_data_present and render_mode == "report":
        return "suspected_data_formal_report"
    return None


def _cited_chunk_ids(draft: dict) -> set[int]:
    cited = {c.get("chunk_id") for c in draft.get("document_citations") or []}
    for item in (draft.get("hypotheses") or []) + (
        draft.get("document_findings") or []
    ):
        cited.update(item.get("citation_chunk_ids") or [])
    return {chunk_id for chunk_id in cited if isinstance(chunk_id, int)}


def _has_input_artifacts(db: Session, task_id: int) -> bool:
    return (
        db.query(AnalysisTaskInputArtifactVersion.task_id)
        .filter(AnalysisTaskInputArtifactVersion.task_id == task_id)
        .first()
        is not None
    )


def may_read_sources(
    db: Session, *, task: AnalysisTask, report: dict, user_id: int
) -> bool:
    """May this user read every document whose words the report may carry?

    Asked besides the check on citations: a report can lose its citations and
    keep what the review model wrote after reading the documents.  Its evidence
    rows name only what the answer cited, so with such text all the documents
    frozen for the task count, as they do for a row without a document id.
    Retired documents count too: retiring one hides nothing.
    """
    result = task.result_data or {}
    knowledge = result.get("knowledge_result") or {}
    evidences = knowledge.get("evidences") or []
    documents_read = (
        evidences
        # That code's answer is a fixed sentence, not drawn from a document.
        or (
            knowledge.get("answer")
            and knowledge.get("error_code") != "insufficient_evidence"
        )
        # The loop may have searched and kept only its data.
        or "action_loop" in ((result.get("data_result") or {}).get("attempts") or {})
    )
    document_ids = {evidence.get("document_id") for evidence in evidences}
    if None in document_ids or (
        documents_read
        and any(
            is_review_text(item.get("code")) for item in report.get("limitations") or []
        )
    ):
        document_ids.discard(None)
        document_ids.update(
            document_id
            for (document_id,) in db.query(AnalysisTaskDocument.document_id).filter(
                AnalysisTaskDocument.task_id == task.id
            )
        )
    if not document_ids:
        return True
    return task.company_id is not None and document_ids <= visible_document_ids(
        db,
        company_id=task.company_id,
        user_id=user_id,
        document_ids=document_ids,
        include_retired=True,
    )


def reviewer_may_see(db: Session, *, task: AnalysisTask, reviewer_id: int) -> bool:
    """W0-2b: a reviewer sees, approves or rejects a draft only if they may read
    everything it cites or draws on: every such document now, and the asker's
    private attachments (only the asker may read those)."""
    if task.company_id is None:
        return False
    if reviewer_id != task.user_id and _has_input_artifacts(db, task.id):
        return False
    draft = (task.result_data or {}).get("report_draft") or {}
    if not may_read_sources(db, task=task, report=draft, user_id=reviewer_id):
        return False
    chunk_ids = _cited_chunk_ids(draft)
    if not chunk_ids:
        return True
    # A chunk re-split or deleted while the draft waited is no longer in the
    # table; the document id the draft recorded for it still says whose it is.
    document_of = {
        citation.get("chunk_id"): citation.get("document_id")
        for citation in draft.get("document_citations") or []
        if isinstance(citation.get("document_id"), int)
    }
    document_of.update(
        db.query(DocumentChunk.id, DocumentChunk.document_id)
        .filter(DocumentChunk.id.in_(chunk_ids))
        .all()
    )
    if not chunk_ids <= document_of.keys():
        return False  # a citation whose document is unknown shows nothing
    document_ids = {document_of[chunk_id] for chunk_id in chunk_ids}
    # Retired documents still count: whoever may read one may see and reject
    # the draft; approving it fails validation and sends it back.
    return document_ids <= visible_document_ids(
        db,
        company_id=task.company_id,
        user_id=reviewer_id,
        document_ids=document_ids,
        include_retired=True,
    )


def citable_chunk_ids(
    db: Session, *, task_id: int, company_id: int | None, report: dict
) -> set[int]:
    """The chunk ids this task's report may cite now; an empty scope denies all.

    Those of its frozen documents, unless retired since, plus the report's own
    citations that only lost their id because the document was indexed again.
    """
    document_ids = {
        document_id
        for (document_id,) in db.query(AnalysisTaskDocument.document_id)
        .filter(AnalysisTaskDocument.task_id == task_id)
        .all()
    }
    present = {
        chunk_id
        for (chunk_id,) in db.query(DocumentChunk.id)
        .join(Documents, Documents.id == DocumentChunk.document_id)
        .filter(
            DocumentChunk.document_id.in_(document_ids),
            Documents.retired_at.is_(None),
        )
        .all()
    }
    replaced = [
        citation
        for citation in report.get("document_citations") or []
        if citation.get("chunk_id") not in present
        and citation.get("document_id") in document_ids
    ]
    return present | set(
        standing_citations(db, company_id=company_id, citations=replaced)
    )


def _validated_draft(db: Session, task: AnalysisTask) -> FinalAnalysisReport:
    """W0-2b: approval runs the same check publishing will, on today's documents.

    A document edited or retired while the draft waited makes its citations
    fail here, so the draft goes back for a new run instead of failing after
    approval.
    """
    draft = (task.result_data or {}).get("report_draft")
    if draft is None:
        raise ValueError("there is no report draft to approve")
    allowed = citable_chunk_ids(
        db, task_id=task.id, company_id=task.company_id, report=draft
    )
    try:
        return validate_report(draft, allowed_chunk_ids=allowed)
    except (ReportValidationError, ValidationError, ValueError) as exc:
        raise ValueError(
            "the cited documents changed while the draft waited; run it again"
        ) from exc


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
    if not reviewer_may_see(db, task=task, reviewer_id=reviewer.id):
        raise PermissionError("reviewer may not read everything the draft cites")
    report = _validated_draft(db, task)
    if report.status not in ("completed", "partial"):
        raise ValueError("only a completed or partial report draft can be approved")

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
    # Decision 5 (2026-12-20): during the pilot an admin may approve their own
    # report; it is recorded.  shortcut: refuse it here at formal launch.
    task.result_data = {
        **(task.result_data or {}),
        "review_decision": {"self_approved": reviewer.id == task.user_id},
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
    if not reviewer_may_see(db, task=task, reviewer_id=reviewer.id):
        raise PermissionError("reviewer may not read everything the draft cites")

    now = datetime.now(timezone.utc)
    request.status = "rejected"
    request.reviewer_id = reviewer.id
    request.decision_note = note
    request.reviewed_at = now
    # Decision 42 step 2a-1: a rejected draft delivered nothing, so incomplete.
    require_task_transition(task.status, "incomplete")
    task.status = "incomplete"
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
        # Decision 42 step 1: literal, so reviews never imports workflow.
        "answer_result": {
            "kind": "cannot_answer",
            "reason_code": "human_review_rejected",
        },
    }
    message = get_assistant_message_by_task_id(db, task_id=task.id)
    if message is not None:
        message.status = "incomplete"
        message.content = task.result_summary
    db.commit()
    db.refresh(task)
    return task
