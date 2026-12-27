"""Deterministic human-review policy and approval state transitions."""

from collections import defaultdict
from collections.abc import Collection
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
from app.modules.runtime.tools.evidence import DOCUMENT_TOOLS, EARLIER_RESULT_TOOLS
from app.modules.workflow.delivery.outbox import create_analysis_task_event
from app.modules.workflow.lifecycle.task_state import require_task_transition
from app.modules.workflow.models import (
    AnalysisTask,
    AnalysisTaskDocument,
    AnalysisTaskInputArtifactVersion,
)
from pydantic import ValidationError
from sqlalchemy import text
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

    off: never. strict: any hypothesis, direction or formal report. auto (default, and any
    unknown value): only a formal report built on data marked as suspected.
    A hypothesis alone no longer waits for review; it is published labelled
    "待核验" with its support level.
    """
    # shortcut: no irreversible external write exists yet; when one is added it
    # must always require review, whatever the policy.
    # W0-2b: partial reports follow the same policy (they used to skip it).
    if review_policy == "off":
        return None
    if review_policy == "strict" and (
        bool(report.hypotheses)
        or any(item.kind == "direction" for item in report.recommendations)
        or render_mode == "report"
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


# Who drew on whom, from the given tasks back to the first: the earlier results
# their tools returned, the task before in the conversation (the Planner reads its
# answers) and the tasks their memories came from.  UNION drops repeats, so tasks
# that name each other end the search.  An id that names no task stays in the
# result: the caller must see that a source is missing.
# SQL, not the models: reviews may not import workflow.audit (.importlinter).
# If deleting a conversation is ever added, its link is lost with it
# (conversation_id becomes NULL).
_LINKS = text("""
WITH RECURSIVE link(task_id, source_id) AS (
    SELECT given.id, given.id FROM unnest(CAST(:task_ids AS integer[])) AS given(id)
    UNION
    SELECT link.source_id, source.id
    FROM link CROSS JOIN LATERAL (
        (
            SELECT earlier.id
            FROM analysis_tasks AS task
            JOIN analysis_tasks AS earlier
              ON earlier.conversation_id = task.conversation_id
             AND earlier.id < task.id
            WHERE task.id = link.source_id
            ORDER BY earlier.id DESC LIMIT 1
        )
        UNION ALL
        SELECT CAST(result_id #>> '{}' AS integer)
        FROM tool_call_records AS call
        CROSS JOIN LATERAL jsonb_path_query(
            call.metadata_json, '$.source_task_ids[*]'
        ) AS result_id
        WHERE call.task_id = link.source_id
        UNION ALL
        SELECT CAST(memory ->> 'source_task_id' AS integer)
        FROM workflow_events AS event
        CROSS JOIN LATERAL jsonb_path_query(
            event.details,
            '$.planner_memory.fragments[*] ? (@.decision == "selected")'
        ) AS memory
        WHERE event.task_id = link.source_id
          AND event.event_type = 'context_selected'
    ) AS source(id)
)
SELECT task_id, source_id FROM link
""")
_SUCCEEDED_CALLS = text(
    "SELECT task_id, tool_name, metadata_json FROM tool_call_records "
    "WHERE status = 'succeeded' AND task_id = ANY(:task_ids)"
)


def _holds_document_words(knowledge: dict) -> bool:
    return bool(
        knowledge.get("evidences")
        # That code's answer is a fixed sentence, not drawn from a document.
        or (
            knowledge.get("answer")
            and knowledge.get("error_code") != "insufficient_evidence"
        )
    )


def readable_tasks(
    db: Session, *, company_id: int, user_id: int, task_ids: Collection[int]
) -> set[int]:
    """The tasks among these whose every source this user may read now.

    What a model wrote may repeat anything the models of the task read, cited or
    not, so the documents recorded with each tool call count, and those behind
    every earlier task it drew on.  Where the record cannot say what was read
    (calls from before it was kept), all the documents frozen for that task
    count.  Private attachments, earlier results that cannot be named, and
    documents read with no frozen scope on record leave a task to its asker alone.  Retired documents count: retiring hides nothing.
    """
    if not task_ids:
        return set()
    drawn_on_by: dict[int | None, set[int]] = defaultdict(set)
    for task_id, source_id in db.execute(_LINKS, {"task_ids": list(task_ids)}):
        drawn_on_by[source_id].add(task_id)
    ids = [source_id for source_id in drawn_on_by if source_id is not None]

    documents: dict[int, set[int]] = defaultdict(set)
    recorded, whole_scope, read_unknown, asker_only = set(), set(), set(), set()
    for task_id, tool_name, metadata in db.execute(_SUCCEEDED_CALLS, {"task_ids": ids}):
        if tool_name in DOCUMENT_TOOLS:
            recorded.add(task_id)
            if "document_ids" in metadata:
                documents[task_id].update(metadata["document_ids"])
            elif metadata.get("result_status") != "insufficient_evidence":
                read_unknown.add(task_id)
        elif tool_name in EARLIER_RESULT_TOOLS and "source_task_ids" not in metadata:
            asker_only.add(task_id)

    asker_of = {}
    for task_id, asker_id, knowledge, loop_calls, loop_data in db.query(
        AnalysisTask.id,
        AnalysisTask.user_id,
        AnalysisTask.result_data["knowledge_result"],
        AnalysisTask.model_budget_usage[("calls_by_node", "action_loop")],
        AnalysisTask.result_data[("data_result", "attempts", "action_loop")],
    ).filter(AnalysisTask.id.in_(ids), AnalysisTask.company_id == company_id):
        asker_of[task_id] = asker_id
        if task_id not in recorded and _holds_document_words(knowledge or {}):
            read_unknown.add(task_id)
        # The action loop's prompt lists the titles of all the task's documents.
        if loop_calls or loop_data:
            whole_scope.add(task_id)
    whole_scope |= read_unknown
    for task_id, document_id in db.query(
        AnalysisTaskDocument.task_id, AnalysisTaskDocument.document_id
    ).filter(AnalysisTaskDocument.task_id.in_(whole_scope)):
        documents[task_id].add(document_id)
        read_unknown.discard(task_id)
    # What is left read documents, and not even the scope it had is on record.
    asker_only |= read_unknown
    asker_only.update(
        task_id
        for (task_id,) in db.query(AnalysisTaskInputArtifactVersion.task_id).filter(
            AnalysisTaskInputArtifactVersion.task_id.in_(ids)
        )
    )

    visible = visible_document_ids(
        db,
        company_id=company_id,
        user_id=user_id,
        document_ids=set().union(*documents.values()),
        include_retired=True,
    )
    readable = {
        task_id
        for task_id, asker_id in asker_of.items()
        if (task_id not in asker_only or asker_id == user_id)
        and documents[task_id] <= visible
    }
    # A source that is gone, or another company's, is not in asker_of: closed too.
    closed = drawn_on_by.keys() - readable
    pending = list(closed)
    while pending:
        reached = drawn_on_by[pending.pop()] - closed
        closed |= reached
        pending.extend(reached)
    return set(task_ids) - closed


def may_read_sources(
    db: Session,
    *,
    task: AnalysisTask,
    report: dict,
    user_id: int,
    readable: set[int] | None = None,
) -> bool:
    """May this user read every document whose words the report may carry?

    Asked besides the check on citations: what a model wrote after reading a
    document can stay in the report without citing it.  readable_tasks checks
    what was recorded as read.  With text the review model wrote, all the
    documents frozen for the task count, as they do for an evidence row without
    a document id.  Retired documents count too: retiring one hides nothing.

    readable: for a list, readable_tasks of all its tasks for this same company
    and user, asked once instead of once per task.
    """
    if task.company_id is None:
        return False
    result = task.result_data or {}
    knowledge = result.get("knowledge_result") or {}
    evidences = knowledge.get("evidences") or []
    documents_read = (
        _holds_document_words(knowledge)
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
    if document_ids and not document_ids <= visible_document_ids(
        db,
        company_id=task.company_id,
        user_id=user_id,
        document_ids=document_ids,
        include_retired=True,
    ):
        return False
    if readable is None:
        readable = readable_tasks(
            db, company_id=task.company_id, user_id=user_id, task_ids=[task.id]
        )
    return task.id in readable


def reviewer_may_see(
    db: Session,
    *,
    task: AnalysisTask,
    reviewer_id: int,
    readable: set[int] | None = None,
) -> bool:
    """W0-2b: a reviewer sees, approves or rejects a draft only if they may read
    everything it cites or draws on: every such document now, and the asker's
    private attachments (only the asker may read those).  readable: as in
    may_read_sources."""
    if task.company_id is None:
        return False
    if reviewer_id != task.user_id and _has_input_artifacts(db, task.id):
        return False
    draft = (task.result_data or {}).get("report_draft") or {}
    if not may_read_sources(
        db, task=task, report=draft, user_id=reviewer_id, readable=readable
    ):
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

    Those of its frozen documents, unless retired since.  The report's own
    citations count by their recorded text, not their id: an edited document keeps
    its old chunks until it is indexed again.  Reports from before W2-2 recorded
    none and still go by id.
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
    citations = report.get("document_citations") or []
    present -= {
        citation.get("chunk_id") for citation in citations if citation.get("source")
    }
    by_text = [
        citation
        for citation in citations
        if citation.get("chunk_id") not in present
        and citation.get("document_id") in document_ids
    ]
    return present | set(
        standing_citations(db, company_id=company_id, citations=by_text)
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
    _validated_draft(db, task)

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
