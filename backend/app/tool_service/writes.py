"""T11c and T11d: the handlers of the platform's write tools.

They live here, outside the module layers, because they read AnalysisTask
(workflow) while the write framework sits in runtime.  The processes that
apply writes (the API and the worker) call register_platform_writes() once.
Every handler runs under the initiator's permission as it stands now: only
the caller's company, only reports the initiator may read (report_readable_by,
the T11b rule), only documents the initiator may change (the same rule as the
documents API: an analyst only their own uploads).  A WriteRejected rolls the
savepoint back and names the reason on the row.
"""

import re
from collections import Counter, defaultdict
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, cast

from sqlalchemy import event
from sqlalchemy.orm import Session

from app.core.exceptions import (
    DocumentTooLargeError,
    EmptyDocumentError,
    InsufficientStorageError,
    InvalidDocumentNameError,
    UnsupportedDocumentTypeError,
)
from app.core.settings import Settings, get_settings
from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
from app.modules.documents.ingestion import (
    check_passages,
    read_document_groups,
    title_from_name,
)
from app.modules.documents.models import Documents
from app.modules.documents.repository import (
    add_uploaded_document,
    allowed_min_view_roles,
    get_document_by_sha256,
    get_document_for_mutation,
)
from app.modules.documents.storage import save_document_file
from app.modules.documents.versioning import register_document_version
from app.modules.input_artifacts.processing.scanner import ClamDScanner, ScanResult
from app.modules.memory.core_blocks import (
    CoreMemoryError,
    apply_core_memory_edit,
    get_core_memory_block,
    hmac_sha256_text,
    restore_core_memory_content,
    scrub_core_memory_write_operations,
    scrub_memory_forget_write_operations,
    validate_core_memory_edit,
)
from app.modules.memory.models import AnalysisMemory
from app.modules.memory.service import (
    MemoryTransitionError,
    forget_memory,
    memory_embedding_text,
    persist_report_memory,
    restore_forgotten_memory,
    undo_memory_write,
)
from app.modules.organizations.models import CompanyMember, SchemaSnapshot
from app.modules.reporting.schemas import FinalAnalysisReport
from app.modules.runtime.writes import service
from app.modules.runtime.writes.feedback_snapshot import (
    extract_trace_id,
    mark_feedback_snapshot_undone,
    write_feedback_snapshot,
)
from app.modules.runtime.writes.models import WriteOperation
from app.modules.runtime.writes.platform_models import (
    DataFixProposal,
    DataSuspicion,
    ReportFeedback,
    ReportFeedbackSnapshot,
    SavedReport,
)
from app.modules.workflow.audit.events_models import WorkflowEvent
from app.modules.workflow.audit.model_call import ModelCallRecord
from app.modules.workflow.audit.tool_call import ToolCallRecord
from app.modules.workflow.delivery.outbox import (
    create_memory_embedding_event,
    request_missing_memory_vector,
)
from app.modules.workflow.models import (
    AnalysisTask,
    AnalysisTaskDocument,
    AnalysisTaskInputArtifactVersion,
)
from app.tool_service.history import report_readable_by
from app.utils.document_chunk import ChunkText, file_paragraph_groups
from app.utils.docx_blocks import DOCX_EXTENSION, DOCX_LIMIT_REASONS, DocxTextError
from app.utils.html_blocks import HTML_EXTENSIONS, HTML_LIMIT_REASONS, HtmlTextError
from app.utils.pdf_text import (
    MIN_PAGE_LETTERS,
    PdfTextError,
    extract_pdf_pages,
    is_pdf_file_header,
    letter_count,
)

_DATE_FIELDS = {"effective_from", "effective_to"}
_VERSION_FIELDS = (
    "version_group",
    "version_number",
    "effective_from",
    "effective_to",
    "superseded_by_document_id",
)


def _readable_task(
    db: Session, operation: WriteOperation, key: str = "task_id"
) -> AnalysisTask:
    """The task the arguments name, if the initiator may read its report now."""
    task = db.get(AnalysisTask, operation.arguments[key])
    if task is None or not report_readable_by(
        db, company_id=operation.company_id, actor_id=operation.actor_id, task=task
    ):
        raise service.WriteRejected("report_not_readable")
    return task


# --- T11c: reports -----------------------------------------------------------


def save_report(db: Session, operation: WriteOperation) -> dict[str, Any]:
    """Save the named report for the initiator under the given title."""
    task = _readable_task(db, operation)
    existing = (
        db.query(SavedReport)
        .filter_by(user_id=operation.actor_id, task_id=task.id, deleted_at=None)
        .first()
    )
    if existing is not None:
        return {"saved_report_id": existing.id, "already_saved": True}
    row = SavedReport(
        company_id=operation.company_id,
        user_id=operation.actor_id,
        task_id=task.id,
        title=operation.arguments["title"],
        write_operation_id=operation.id,
    )
    db.add(row)
    db.flush()
    return {"saved_report_id": row.id, "already_saved": False}


def _task_prompt_set_version(db: Session, *, task_id: int) -> str | None:
    rows = (
        db.query(ModelCallRecord.prompt_version)
        .filter(
            ModelCallRecord.task_id == task_id,
            ModelCallRecord.prompt_version.is_not(None),
        )
        .order_by(ModelCallRecord.id.desc())
        .all()
    )
    fallback: str | None = None
    for (version,) in rows:
        if not isinstance(version, str) or not version.strip():
            continue
        cleaned = version.strip()
        if cleaned.startswith("prompts@"):
            return cleaned
        if fallback is None:
            fallback = cleaned
    return fallback


def _report_metadata(report: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(report, dict):
        return None
    limitations: list[str] = []
    for item in report.get("limitations") or []:
        if isinstance(item, str):
            limitations.append(item)
        elif isinstance(item, dict):
            msg = item.get("message") or item.get("statement")
            if isinstance(msg, str):
                limitations.append(msg)
    data_evidence = [
        {
            "evidence_id": ev.get("evidence_id"),
            "purpose": ev.get("purpose"),
            "columns": list(ev.get("columns") or []),
            "row_count": len(ev.get("rows") or []),
        }
        for ev in (report.get("data_evidence") or [])
        if isinstance(ev, dict)
    ]
    document_citations = [
        {
            "chunk_id": cit.get("chunk_id"),
            "document_id": cit.get("document_id"),
            "score": cit.get("score"),
            "source": cit.get("source"),
        }
        for cit in (report.get("document_citations") or [])
        if isinstance(cit, dict)
    ]
    return {
        "confirmed_facts_count": len(report.get("confirmed_facts") or []),
        "hypotheses_count": len(report.get("hypotheses") or []),
        "recommendations_count": len(report.get("recommendations") or []),
        "document_findings_count": len(report.get("document_findings") or []),
        "limitations": limitations,
        "data_evidence": data_evidence,
        "document_citations": document_citations,
    }


def build_feedback_snapshot_payload(
    db: Session, *, task: AnalysisTask, feedback: ReportFeedback
) -> dict[str, Any]:
    """Assemble a platform-DB-only metadata snapshot (no business rows / Langfuse)."""
    doc_ids = [
        doc_id
        for (doc_id,) in db.query(AnalysisTaskDocument.document_id)
        .filter(AnalysisTaskDocument.task_id == task.id)
        .order_by(AnalysisTaskDocument.document_id)
        .all()
    ]
    artifact_versions = [
        {"artifact_version_id": row.artifact_version_id, "position": row.position}
        for row in db.query(AnalysisTaskInputArtifactVersion)
        .filter(AnalysisTaskInputArtifactVersion.task_id == task.id)
        .order_by(AnalysisTaskInputArtifactVersion.position)
        .all()
    ]
    tool_calls = [
        {
            "tool_name": call.tool_name,
            "tool_contract_version": call.tool_contract_version,
            "status": call.status,
            "error_code": call.error_code,
            "error_class": call.error_class,
            "attempt_no": call.attempt_no,
            "duration_ms": call.duration_ms,
            "metadata": call.metadata_json,
        }
        for call in reversed(
            db.query(ToolCallRecord)
            .filter(ToolCallRecord.task_id == task.id)
            .order_by(ToolCallRecord.id.desc())
            .limit(50)
            .all()
        )
    ]
    workflow_events = [
        {
            "sequence": ev.sequence,
            "event_type": ev.event_type,
            "node_name": ev.node_name,
            "tool_name": ev.tool_name,
            "status": ev.status,
            "error_code": ev.error_code,
            "duration_ms": ev.duration_ms,
            "details": ev.details,
        }
        for ev in reversed(
            db.query(WorkflowEvent)
            .filter(WorkflowEvent.task_id == task.id)
            .order_by(WorkflowEvent.id.desc())
            .limit(100)
            .all()
        )
    ]
    model_calls = [
        {
            "node_name": mc.node_name,
            "provider": mc.provider,
            "model_name": mc.model_name,
            "prompt_version": mc.prompt_version,
            "pricing_key": mc.pricing_key,
            "billing_status": mc.billing_status,
            "prompt_tokens": mc.prompt_tokens,
            "completion_tokens": mc.completion_tokens,
            "reserved_prompt_tokens": mc.reserved_prompt_tokens,
            "reserved_completion_tokens": mc.reserved_completion_tokens,
            "cost": str(mc.cost) if mc.cost is not None else None,
            "duration_ms": mc.duration_ms,
            "result_category": mc.result_category,
            "error_code": mc.error_code,
            "resource_usage": mc.resource_usage,
        }
        for mc in reversed(
            db.query(ModelCallRecord)
            .filter(ModelCallRecord.task_id == task.id)
            .order_by(ModelCallRecord.id.desc())
            .limit(50)
            .all()
        )
    ]
    result_data = task.result_data if isinstance(task.result_data, dict) else {}
    return {
        "feedback": {
            "id": feedback.id,
            "kind": feedback.kind,
            "comment": feedback.comment,
            "trace_id": feedback.trace_id,
            "prompt_set_version": feedback.prompt_set_version,
            "config_snapshot_hash": feedback.config_snapshot_hash,
        },
        "task": {
            "id": task.id,
            "conversation_id": task.conversation_id,
            "user_id": task.user_id,
            "company_id": task.company_id,
            "data_source_id": task.data_source_id,
            "schema_snapshot_id": task.schema_snapshot_id,
            "parent_task_id": task.parent_task_id,
            "status": task.status,
            "stage": task.stage,
            "attempt_count": task.attempt_count,
            "duration_ms": task.duration_ms,
            "error_type": task.error_type,
            "request_id": task.request_id,
            "trace_id": feedback.trace_id,
            "question": task.question,
            "resolved_question": task.resolved_question,
            "config_snapshot_hash": task.config_snapshot_hash,
            "config_snapshot": task.config_snapshot,
            "workflow_policy_snapshot": task.workflow_policy_snapshot,
            "model_policy_snapshot": task.model_policy_snapshot,
            "model_budget_usage": task.model_budget_usage,
            "tool_budget_usage": task.tool_budget_usage,
            "render_mode": result_data.get("render_mode"),
            "render_reason": result_data.get("render_reason"),
            "answer_result": result_data.get("answer_result"),
        },
        "scope": {
            "document_ids": doc_ids,
            "artifact_versions": artifact_versions,
        },
        "report_meta": _report_metadata(task.report),
        "tool_calls": tool_calls,
        "workflow_events": workflow_events,
        "model_calls": model_calls,
    }


def ensure_feedback_snapshot(
    db: Session, *, feedback: ReportFeedback, task: AnalysisTask
) -> bool:
    return write_feedback_snapshot(
        db,
        feedback_id=feedback.id,
        company_id=feedback.company_id,
        user_id=feedback.user_id,
        conversation_id=task.conversation_id,
        task_id=task.id,
        trace_id=feedback.trace_id,
        build_payload=lambda: build_feedback_snapshot_payload(
            db, task=task, feedback=feedback
        ),
    )


def ensure_feedback_snapshot_for_operation(
    db: Session, operation: WriteOperation
) -> None:
    feedback_id = (operation.result or {}).get("feedback_id")
    if not isinstance(feedback_id, int):
        return
    if (
        db.query(ReportFeedbackSnapshot.id)
        .filter(ReportFeedbackSnapshot.feedback_id == feedback_id)
        .first()
        is not None
    ):
        return
    row = db.get(ReportFeedback, feedback_id)
    if row is None or row.deleted_at is not None:
        return
    task = db.get(AnalysisTask, row.task_id)
    if task is None:
        return
    ensure_feedback_snapshot(db, feedback=row, task=task)


def submit_feedback(db: Session, operation: WriteOperation) -> dict[str, Any]:
    task = _readable_task(db, operation)
    trace_id = extract_trace_id(task.trace_context)
    prompt_set_version = _task_prompt_set_version(db, task_id=task.id)
    row = ReportFeedback(
        company_id=operation.company_id,
        user_id=operation.actor_id,
        task_id=task.id,
        kind=operation.arguments["kind"],
        comment=operation.arguments.get("comment", ""),
        trace_id=trace_id,
        prompt_set_version=prompt_set_version,
        config_snapshot_hash=task.config_snapshot_hash,
        write_operation_id=operation.id,
    )
    db.add(row)
    db.flush()
    ensure_feedback_snapshot(db, feedback=row, task=task)
    return {"feedback_id": row.id}


def undo_feedback(db: Session, operation: WriteOperation) -> None:
    now = datetime.now(UTC)
    feedback_ids = [
        fid
        for (fid,) in db.query(ReportFeedback.id)
        .filter(
            ReportFeedback.write_operation_id == operation.id,
            ReportFeedback.deleted_at.is_(None),
        )
        .all()
    ]
    if not feedback_ids:
        return
    db.query(ReportFeedback).filter(
        ReportFeedback.id.in_(feedback_ids), ReportFeedback.deleted_at.is_(None)
    ).update({"deleted_at": now}, synchronize_session=False)
    mark_feedback_snapshot_undone(db, feedback_ids=feedback_ids, undone_at=now)


def _soft_delete(model: type[SavedReport] | type[ReportFeedback]):
    def undo(db: Session, operation: WriteOperation) -> None:
        # Only the row this write made; an "already saved" write made none.
        db.query(model).filter(
            model.write_operation_id == operation.id, model.deleted_at.is_(None)
        ).update({"deleted_at": datetime.now(UTC)})

    return undo


# --- T11d: documents ---------------------------------------------------------


def _initiator_role(db: Session, operation: WriteOperation) -> str:
    membership = (
        db.query(CompanyMember)
        .filter_by(
            company_id=operation.company_id,
            user_id=operation.actor_id,
            status="approved",
        )
        .one_or_none()
    )
    if membership is None:
        raise service.WriteRejected("initiator_not_member")
    return membership.role


def _writable_document(db: Session, operation: WriteOperation) -> Documents:
    """A live document of the company the initiator may change now."""
    document = get_document_for_mutation(
        db,
        document_id=operation.arguments["document_id"],
        company_id=operation.company_id,
        role=_initiator_role(db, operation),
        actor_user_id=operation.actor_id,
    )
    if document is None or document.retired_at is not None:
        raise service.WriteRejected("document_not_writable")
    return document


def _check_visibility(db: Session, operation: WriteOperation, role: str | None) -> None:
    # The same rule as an upload: nobody grants a visibility above their own.
    if role is not None and role not in allowed_min_view_roles(
        _initiator_role(db, operation)
    ):
        raise service.WriteRejected("document_visibility_not_allowed")


def _enqueue_indexing(document_id: int, company_id: int) -> None:
    from app.modules.documents.tasks import process_document_task

    cast(Any, process_document_task).delay(document_id, company_id)


_PENDING_INDEXING_KEY = "pending_document_indexing"


def _index_after_commit(db: Session, document: Documents) -> None:
    """Chunk and embed in the worker once the row is committed, never inline."""
    document_id, company_id = document.id, document.company_id
    assert company_id is not None
    db.info.setdefault(_PENDING_INDEXING_KEY, []).append((document_id, company_id))


@event.listens_for(Session, "after_commit")
def _dispatch_pending_indexing(session: Session) -> None:
    # W0-12 (antigravity #2009): releasing the write's savepoint fires this
    # too, before the outer transaction commits and the worker can see the row.
    if session.in_nested_transaction():
        return
    for document_id, company_id in session.info.pop(_PENDING_INDEXING_KEY, None) or []:
        _enqueue_indexing(document_id, company_id)


@event.listens_for(Session, "after_rollback")
def _clear_pending_indexing(session: Session) -> None:
    if not session.in_nested_transaction():
        session.info.pop(_PENDING_INDEXING_KEY, None)


_INVALID_REASONS = {
    *DOCX_LIMIT_REASONS,
    *HTML_LIMIT_REASONS,
    "docx_macros",
    "pdf_page_budget_exceeded",
    "pdf_text_budget_exceeded",
    "pdf_timeout",
}


def _scan_imported_file(file_path: Path, settings: Settings) -> ScanResult:
    return ClamDScanner(
        host=settings.input_artifact_clamd_host,
        port=settings.input_artifact_clamd_port,
        timeout_seconds=settings.input_artifact_clamd_timeout_seconds,
    ).scan_file(file_path)


def _is_mostly_scanned(groups: Sequence[ChunkText], page_count: int) -> bool:
    """Whether more than half of a PDF's pages may be scans, by their little text.

    A stamp, a page number or a scanner's name; a very short document looks the same.
    Lines repeated on most pages do not count: indexing drops them (pdf_blocks).
    """

    def look(line: str) -> str:
        return re.sub(r"\d+", "#", line.strip())

    pages: defaultdict[int | None, list[str]] = defaultdict(list)
    for group in groups:
        pages[group.page_number] += group.content.split("\n")
    counts = Counter(seen for lines in pages.values() for seen in set(map(look, lines)))
    needed = max(3, len(pages) // 2 + 1)
    full_pages = sum(
        sum(letter_count(line) for line in lines if counts[look(line)] < needed)
        >= MIN_PAGE_LETTERS
        for lines in pages.values()
    )
    # Pages without any text are in page_count only.
    return full_pages * 2 < page_count


def _imported_document(
    db: Session,
    operation: WriteOperation,
    *,
    file_name: str,
    min_view_role: str,
    name: str | None = None,
    is_new_version: bool = False,
) -> tuple[Documents, Path]:
    """Copy one file from the company's import folder into a pending document.

    Only the worker can recognize a scanned PDF, after the import is committed.  As a
    new version it would by then have replaced the old one, readable or not, so it
    may only be a document of its own.
    """
    settings = get_settings()
    folder = (settings.storage_dir / "import" / str(operation.company_id)).resolve()
    path = (folder / file_name).resolve()
    if path.parent != folder or not path.is_file():
        raise service.WriteRejected("import_file_missing")
    is_web_or_word = path.suffix.lower() in (*HTML_EXTENSIONS, DOCX_EXTENSION)
    # The same switch as passage_v2: without it both are unsupported types.
    if is_web_or_word and not settings.rag_index_passage_v2:
        raise service.WriteRejected("import_file_invalid")
    try:
        with path.open("rb") as stream:
            stored = save_document_file(
                file_stream=stream, original_name=path.name, settings=settings
            )
    except (
        DocumentTooLargeError,
        EmptyDocumentError,
        InsufficientStorageError,
        InvalidDocumentNameError,
        UnsupportedDocumentTypeError,
    ) as error:
        raise service.WriteRejected("import_file_invalid") from error
    copied_path = stored.absolute_path
    is_pdf = stored.extension == ".pdf"
    # The same switch again: without it the worker recognizes nothing.
    may_be_scan = is_pdf and settings.rag_index_passage_v2
    is_scan = False
    groups: list[ChunkText] = []
    pdf_pages: list[str] | None = None
    try:
        if is_web_or_word or is_pdf:
            scan = _scan_imported_file(copied_path, settings)
            if scan.disposition != "clean":
                code = (
                    "import_file_malware_detected"
                    if scan.disposition == "rejected"
                    else "import_scanner_unavailable"
                )
                raise service.WriteRejected(code)
            try:
                if not is_web_or_word and not is_pdf_file_header(copied_path):
                    raise PdfTextError("pdf_magic_invalid")
                if is_pdf:
                    pdf_pages = extract_pdf_pages(copied_path)
                groups = file_paragraph_groups(copied_path, pdf_pages=pdf_pages)
            except (DocxTextError, HtmlTextError, PdfTextError) as error:
                is_scan = may_be_scan and error.reason == "pdf_no_text"
                if not is_scan:
                    code = (
                        "import_file_invalid"
                        if error.reason in _INVALID_REASONS
                        else "import_file_not_text"
                    )
                    raise service.WriteRejected(code) from error
        else:
            try:
                groups = file_paragraph_groups(copied_path)
            except (UnicodeDecodeError, ValueError) as error:
                raise service.WriteRejected("import_file_not_text") from error
        # Indexing would refuse it too, but only after it replaced the old version.
        try:
            if not is_scan:
                check_passages(
                    groups,
                    document_name=title_from_name(
                        name or stored.original_name, stored.extension
                    ),
                    file_type=stored.extension,
                    with_blocks=settings.rag_index_passage_v2,
                )
                is_scan = may_be_scan and _is_mostly_scanned(
                    groups, len(pdf_pages or ())
                )
        except EmptyDocumentError as error:
            is_scan = may_be_scan
            if not is_scan:
                raise service.WriteRejected("import_file_not_text") from error
        except DocumentTooLargeError as error:
            raise service.WriteRejected("import_file_invalid") from error
        if is_scan and is_new_version:
            raise service.WriteRejected("import_scan_as_new_version")
        if get_document_by_sha256(db, stored.sha256, company_id=operation.company_id):
            raise service.WriteRejected("document_duplicate")
        document = add_uploaded_document(
            db,
            uploaded_by_user_id=operation.actor_id,
            company_id=operation.company_id,
            name=name or stored.original_name,
            file_path=stored.relative_path,
            file_type=stored.extension,
            file_size=stored.size_bytes,
            sha256=stored.sha256,
        )
        document.source = "import"
        document.min_view_role = min_view_role
        db.flush()
    except Exception:
        copied_path.unlink(missing_ok=True)
        raise
    return document, copied_path


def _plain(value: Any) -> Any:
    return value.isoformat() if isinstance(value, date) else value


def _restore(document: Documents, saved: dict[str, Any]) -> None:
    for field, value in saved.items():
        if field in _DATE_FIELDS and isinstance(value, str):
            value = date.fromisoformat(value)
        setattr(document, field, value)


def ingest_document(db: Session, operation: WriteOperation) -> dict[str, Any]:
    min_view_role = operation.arguments.get("min_view_role") or "any"
    _check_visibility(db, operation, min_view_role)
    document, _ = _imported_document(
        db,
        operation,
        file_name=operation.arguments["file_name"],
        min_view_role=min_view_role,
    )
    # N-1: what undo compares against, so it never retires an edited document.
    written = {field: _plain(getattr(document, field)) for field in _DOCUMENT_FIELDS}
    _index_after_commit(db, document)
    return {"document_id": document.id, "written": written}


_DOCUMENT_FIELDS = (
    "name",
    "min_view_role",
    "effective_from",
    "effective_to",
    "document_kind",
    "applies_to",
)


def update_document(db: Session, operation: WriteOperation) -> dict[str, Any]:
    arguments = operation.arguments
    document = _writable_document(db, operation)
    _check_visibility(db, operation, arguments.get("min_view_role"))
    if arguments.get("file_name"):
        return _new_version(db, operation, document)
    changes = {
        field: arguments[field]
        for field in _DOCUMENT_FIELDS
        if arguments.get(field) is not None
    }
    if document.version_group is not None and _DATE_FIELDS & set(changes):
        # Versions keep their dates in order; a new version moves them.
        raise service.WriteRejected("document_version_dates_locked")
    previous = {field: _plain(getattr(document, field)) for field in changes}
    _restore(document, changes)
    db.flush()
    return {"document_id": document.id, "previous": previous}


def _new_version(
    db: Session, operation: WriteOperation, document: Documents
) -> dict[str, Any]:
    arguments = operation.arguments
    if document.version_group is None:
        group_members = [document]
    else:
        group_members = (
            db.query(Documents)
            .filter_by(
                company_id=operation.company_id, version_group=document.version_group
            )
            .all()
        )
    latest = max(group_members, key=lambda member: member.version_number or 0)
    replaced = {"document_id": latest.id}
    replaced.update(
        {field: _plain(getattr(latest, field)) for field in _VERSION_FIELDS}
    )
    copied_path: Path | None = None
    try:
        if document.version_group is None:
            register_document_version(
                db,
                document=document,
                version_group=f"doc-{document.id}",
                version_number=1,
                effective_from=document.effective_from or document.created_at.date(),
                effective_to=document.effective_to,
                document_kind=document.document_kind,
                applies_to=document.applies_to,
            )
        assert latest.version_number is not None and latest.effective_from is not None
        starts = (
            date.fromisoformat(arguments["effective_from"])
            if arguments.get("effective_from")
            else max(
                datetime.now(UTC).date(), latest.effective_from + timedelta(days=1)
            )
        )
        ends = (
            date.fromisoformat(arguments["effective_to"])
            if arguments.get("effective_to")
            else None
        )
        if starts <= latest.effective_from or (ends is not None and starts > ends):
            raise ValueError("document version dates are invalid")
        new, copied_path = _imported_document(
            db,
            operation,
            file_name=arguments["file_name"],
            min_view_role=arguments.get("min_view_role") or document.min_view_role,
            name=arguments.get("name") or document.name,
            is_new_version=True,
        )
        register_document_version(
            db,
            document=new,
            version_group=latest.version_group or f"doc-{document.id}",
            version_number=latest.version_number + 1,
            effective_from=starts,
            effective_to=ends,
            document_kind=arguments.get("document_kind") or document.document_kind,
            applies_to=arguments.get("applies_to") or document.applies_to,
        )
    except ValueError as error:
        if copied_path is not None:
            copied_path.unlink(missing_ok=True)
        raise service.WriteRejected("document_version_invalid") from error
    except Exception:
        if copied_path is not None:
            copied_path.unlink(missing_ok=True)
        raise
    _index_after_commit(db, new)
    return {"document_id": new.id, "replaces": replaced}


def _changed_since() -> service.WriteConflict:
    # N-1: undo puts back what was there before the write; when the target moved
    # on since, that would silently overwrite the later change.
    return service.WriteConflict("the target changed after this write")


def undo_document_update(db: Session, operation: WriteOperation) -> None:
    result = operation.result or {}
    document = db.get(Documents, result["document_id"], with_for_update=True)
    if document is None:
        return
    if "replaces" in result:
        newer = (
            db.query(Documents.id)
            .filter(
                Documents.company_id == operation.company_id,
                Documents.version_group == document.version_group,
                Documents.version_number > (document.version_number or 0),
            )
            .first()
        )
        if document.retired_at is not None or newer is not None:
            raise _changed_since()
        # The new version leaves; the one it replaced gets its dates back.
        document.retired_at = datetime.now(UTC)
        saved = dict(result["replaces"])
        replaced = db.get(Documents, saved.pop("document_id"))
        if replaced is not None:
            _restore(replaced, saved)
    else:
        written = operation.arguments
        if any(
            _plain(getattr(document, field)) != written.get(field)
            for field in result["previous"]
        ):
            raise _changed_since()
        _restore(document, result["previous"])


def retire_document(db: Session, operation: WriteOperation) -> dict[str, Any]:
    """Retire the named document; undo brings it back.

    1. document = _writable_document(db, operation)  (raises when it is not
       the company's, not changeable by the initiator, or already retired);
    2. set document.retired_at to now (datetime.now(UTC)) and flush;
    3. return {"document_id": document.id}.
    """
    document = _writable_document(db, operation)
    document.retired_at = datetime.now(UTC)
    db.flush()
    return {"document_id": document.id}


def undo_retire(db: Session, operation: WriteOperation) -> None:
    """Clear retired_at on the document named in operation.result, unless it
    was brought back or replaced since (N-1, review #2081)."""
    document = db.get(
        Documents, (operation.result or {})["document_id"], with_for_update=True
    )
    if document is None:
        return
    if document.retired_at is None or document.superseded_by_document_id is not None:
        raise _changed_since()
    document.retired_at = None


def restore_document(db: Session, operation: WriteOperation) -> dict[str, Any]:
    """N-4: bring a retired document back (owner / admin, approved).

    The initiator's role is read now, as for every write: only owner or admin,
    and only a document their role may see.  A version that a newer upload
    replaced stays retired, or one version group would hold two current ones.
    """
    role = _initiator_role(db, operation)
    if role not in {"owner", "admin"}:
        raise service.WriteRejected("document_not_writable")
    document = get_document_for_mutation(
        db,
        document_id=operation.arguments["document_id"],
        company_id=operation.company_id,
        role=role,
        actor_user_id=operation.actor_id,
        include_retired=True,
    )
    if document is None or document.retired_at is None:
        raise service.WriteRejected("document_not_retired")
    if document.superseded_by_document_id is not None:
        raise service.WriteRejected("document_superseded")
    written = {field: _plain(getattr(document, field)) for field in _DOCUMENT_FIELDS}
    document.retired_at = None
    db.flush()
    return {"document_id": document.id, "written": written}


def undo_restore(db: Session, operation: WriteOperation) -> None:
    """Retire it again, unless it changed after the restore (N-1)."""
    result = operation.result or {}
    document = db.get(Documents, result["document_id"], with_for_update=True)
    if document is None:
        return
    edited = any(
        _plain(getattr(document, field)) != value
        for field, value in (result.get("written") or {}).items()
    )
    newer = (
        document.version_group is not None
        and db.query(Documents.id)
        .filter(
            Documents.company_id == operation.company_id,
            Documents.version_group == document.version_group,
            Documents.version_number > (document.version_number or 0),
        )
        .first()
        is not None
    )
    if document.retired_at is not None or newer or edited:
        raise _changed_since()
    document.retired_at = datetime.now(UTC)


def undo_ingest(db: Session, operation: WriteOperation) -> None:
    """Retire the imported document, unless it changed after the import (N-1)."""
    result = operation.result or {}
    document = db.get(Documents, result["document_id"], with_for_update=True)
    if document is None:
        return
    newer = (
        db.query(Documents.id)
        .filter(
            Documents.company_id == operation.company_id,
            Documents.version_group == document.version_group,
            Documents.version_number > (document.version_number or 0),
        )
        .first()
        if document.version_group is not None
        else None
    )
    # Imports applied before this check recorded no "written": only the
    # version and retirement checks apply to them.
    edited = any(
        _plain(getattr(document, field)) != value
        for field, value in (result.get("written") or {}).items()
    )
    if document.retired_at is not None or newer is not None or edited:
        raise _changed_since()
    document.retired_at = datetime.now(UTC)


def reindex_document(db: Session, operation: WriteOperation) -> dict[str, Any]:
    document = _writable_document(db, operation)
    if document.status in {"pending", "processing"}:
        raise service.WriteRejected("document_busy")
    if document.status == "completed":
        # Indexed before passages had a limit: a refused run would leave it failed
        # and out of every search, so it keeps the index it has.
        settings = get_settings()
        recognized = (document.parse_report or {}).get("ocr_pages")
        if recognized and not settings.rag_index_passage_v2:
            # Nothing would be recognized: those pages would be lost.
            raise service.WriteRejected("document_not_text")
        try:
            check_passages(
                read_document_groups(document, settings),
                document_name=title_from_name(document.name, document.file_type),
                file_type=document.file_type,
                with_blocks=settings.rag_index_passage_v2,
            )
        except DocumentTooLargeError as error:
            raise service.WriteRejected("document_too_large") from error
        except (EmptyDocumentError, PdfTextError) as error:
            # A scanned PDF: only the worker can read it, and only with the switch.
            is_scan = document.file_type == ".pdf" and (
                isinstance(error, EmptyDocumentError) or error.reason == "pdf_no_text"
            )
            if not is_scan or not settings.rag_index_passage_v2:
                raise service.WriteRejected("document_not_text") from error
    document.status = "pending"
    db.flush()
    _index_after_commit(db, document)
    return {"document_id": document.id}


# --- T11d: memory ------------------------------------------------------------


def write_memory(db: Session, operation: WriteOperation) -> dict[str, Any]:
    """Remember the facts of the initiator's own report, through the memory gate."""
    task = _readable_task(db, operation, key="source_task_id")
    if task.user_id != operation.actor_id:
        raise service.WriteRejected("report_not_own")
    try:
        report = FinalAnalysisReport.model_validate((task.result_data or {})["report"])
    except (KeyError, ValueError) as error:
        raise service.WriteRejected("report_invalid") from error
    existed = (
        db.query(AnalysisMemory.id).filter_by(source_task_id=task.id).first()
        is not None
    )
    memory = persist_report_memory(db, task=task, report=report)
    if memory is None:
        raise service.WriteRejected("memory_gate_refused")
    db.flush()
    created = not existed and memory.source_task_id == task.id
    if created:
        create_memory_embedding_event(db, task_id=task.id)
    superseded = [
        row.id
        for row in db.query(AnalysisMemory.id).filter_by(superseded_by_id=memory.id)
    ]
    return {"memory_id": memory.id, "created": created, "superseded_ids": superseded}


def undo_write_memory(db: Session, operation: WriteOperation) -> None:
    result = operation.result or {}
    memory = db.get(AnalysisMemory, result["memory_id"])
    if memory is not None and result.get("created"):
        if memory.status != "active":
            raise _changed_since()
        superseded_ids = result.get("superseded_ids", [])
        undo_memory_write(
            db,
            memory,
            superseded_ids=superseded_ids,
            actor_user_id=operation.actor_id,
        )
        for restored in db.query(AnalysisMemory).filter(
            AnalysisMemory.id.in_(superseded_ids)
        ):
            request_missing_memory_vector(db, restored)


def forget(db: Session, operation: WriteOperation) -> dict[str, Any]:
    memory = db.get(AnalysisMemory, operation.arguments["memory_id"])
    if (
        memory is None
        or memory.company_id != operation.company_id
        or memory.user_id != operation.actor_id
    ):
        raise service.WriteRejected("memory_not_found")
    reason = str(operation.arguments.get("reason") or "")
    try:
        previous = forget_memory(
            db,
            memory,
            actor_user_id=operation.decided_by_id or operation.actor_id,
            reason=reason,
        )
    except MemoryTransitionError as error:
        raise service.WriteRejected("memory_not_active") from error
    memory_text = memory_embedding_text(memory)
    # P3-2 / U8: clear free-text reasons from related write_operations in the same tx.
    scrub_memory_forget_write_operations(
        db,
        company_id=operation.company_id,
        memory_id=memory.id,
        current_operation=operation,
    )
    db.flush()
    return {
        "memory_id": memory.id,
        "previous_status": previous,
        "content_hmac_sha256": hmac_sha256_text(memory_text),
        "char_length": len(memory_text),
    }


def undo_forget(db: Session, operation: WriteOperation) -> None:
    result = operation.result or {}
    memory = db.get(AnalysisMemory, result["memory_id"])
    if memory is not None:
        try:
            restore_forgotten_memory(
                db,
                memory,
                previous_status=result["previous_status"],
                actor_user_id=operation.actor_id,
            )
        except MemoryTransitionError as error:
            raise _changed_since() from error
        request_missing_memory_vector(db, memory)


# --- P3-2: user-scoped core memory blocks -----------------------------------


def validate_core_memory_proposal(db: Session, operation: WriteOperation) -> None:
    """Reject poisoning, budget overflow, or missing/ambiguous targets at propose time."""
    args = operation.arguments
    try:
        validate_core_memory_edit(
            db,
            company_id=operation.company_id,
            user_id=operation.actor_id,
            block_key=args["block_key"],
            op=args["op"],
            entry=args.get("entry"),
            old_text=args.get("old_text"),
            new_text=args.get("new_text"),
            target_text=args.get("target_text"),
        )
    except CoreMemoryError as error:
        raise service.WriteRejected(error.code) from error


def apply_core_memory_write(db: Session, operation: WriteOperation) -> dict[str, Any]:
    """Apply an approved core_memory_edit; delete scrubs all audit plaintext in-tx."""
    args = operation.arguments
    block_key = args["block_key"]
    op = args["op"]
    try:
        block, before, after = apply_core_memory_edit(
            db,
            company_id=operation.company_id,
            user_id=operation.actor_id,
            actor_id=operation.decided_by_id or operation.actor_id,
            block_key=block_key,
            op=op,
            entry=args.get("entry"),
            old_text=args.get("old_text"),
            new_text=args.get("new_text"),
            target_text=args.get("target_text"),
        )
    except CoreMemoryError as error:
        raise service.WriteRejected(error.code) from error

    if op == "delete":
        scrub_core_memory_write_operations(
            db,
            company_id=operation.company_id,
            user_id=operation.actor_id,
            block_key=block_key,
            extra_operations=(operation,),
            exclude_reject_operation_id=operation.id,
        )
        return {
            "block_key": block_key,
            "op": "delete",
            "version": block.version,
            "content_hmac_sha256": hmac_sha256_text(before),
            "char_length": len(before),
            "redacted": True,
            "undoable": False,
        }

    return {
        "block_key": block_key,
        "op": op,
        "version": block.version,
        "before_content": before,
        "after_content": after,
        "content_hmac_sha256": hmac_sha256_text(after),
        "char_length": len(after),
    }


def undo_core_memory_write(db: Session, operation: WriteOperation) -> None:
    result = operation.result or {}
    if result.get("redacted") or "before_content" not in result:
        raise service.WriteConflict(
            "deleted core memory cannot be restored after scrub"
        )
    block = get_core_memory_block(
        db,
        company_id=operation.company_id,
        user_id=operation.actor_id,
        block_key=result["block_key"],
    )
    if block is not None:
        db.refresh(block, with_for_update=True)  # no edit slips in between
    if block is None or block.version != result.get("version"):
        raise _changed_since()
    restore_core_memory_content(
        db,
        company_id=operation.company_id,
        user_id=operation.actor_id,
        actor_id=operation.actor_id,
        block_key=result["block_key"],
        content=result["before_content"],
    )


# --- T14: business data, labelled or staged, never written -------------------


def _checked_cell(db: Session, operation: WriteOperation) -> dict[str, Any]:
    """The cell the arguments name, if it is in the task's own schema snapshot.

    The company, data source and snapshot come from the task, never from the
    model; the names are only ever compared, the business database is not read.
    """
    task = db.get(AnalysisTask, operation.task_id) if operation.task_id else None
    snapshot = (
        db.get(SchemaSnapshot, task.schema_snapshot_id)
        if task is not None and task.schema_snapshot_id is not None
        else None
    )
    if (
        task is None
        or task.company_id != operation.company_id
        or snapshot is None
        or snapshot.data_source_id != task.data_source_id
    ):
        raise service.WriteRejected("data_source_missing")
    arguments = operation.arguments
    columns = SnapshotCatalog.from_snapshot(snapshot.catalog).columns_for(
        arguments["table"]
    )
    if not {arguments["key_column"], arguments["column"]} <= columns:
        raise service.WriteRejected("data_cell_not_allowed")
    return {
        "company_id": operation.company_id,
        "data_source_id": snapshot.data_source_id,
        "table_name": arguments["table"],
        "key_column": arguments["key_column"],
        "key_value": arguments["key_value"],
        "column_name": arguments["column"],
        "write_operation_id": operation.id,
    }


def flag_suspect(db: Session, operation: WriteOperation) -> dict[str, Any]:
    row = DataSuspicion(
        **_checked_cell(db, operation), note=operation.arguments["note"]
    )
    db.add(row)
    db.flush()
    return {"suspicion_id": row.id}


def clear_suspicion(db: Session, operation: WriteOperation) -> None:
    db.query(DataSuspicion).filter(
        DataSuspicion.write_operation_id == operation.id,
        DataSuspicion.cleared_at.is_(None),
    ).update({"cleared_at": datetime.now(UTC)})


def label_proposed_fix(db: Session, operation: WriteOperation) -> None:
    """At proposal time: the cell is labelled suspect before anyone approves."""
    arguments = operation.arguments
    db.add(
        DataSuspicion(
            **_checked_cell(db, operation),
            note=f"已提议改为 {arguments.get('new_value')}：{arguments['reason']}",
        )
    )
    db.flush()


def stage_fix(db: Session, operation: WriteOperation) -> dict[str, Any]:
    """After an admin approves: stage the change for the ops script."""
    arguments = operation.arguments
    row = DataFixProposal(
        **_checked_cell(db, operation),
        expected_value=arguments.get("expected_value"),
        new_value=arguments.get("new_value"),
        reason=arguments["reason"],
        status="approved",
        approved_by_id=operation.decided_by_id,
    )
    db.add(row)
    db.flush()
    return {"data_fix_proposal_id": row.id}


def cancel_fix(db: Session, operation: WriteOperation) -> None:
    proposal = (
        db.query(DataFixProposal)
        .filter_by(write_operation_id=operation.id)
        .with_for_update()
        .one_or_none()
    )
    if proposal is not None and proposal.status != "approved":
        raise service.WriteConflict(f"data fix is already {proposal.status}")
    if proposal is not None:
        proposal.status = "cancelled"


PLATFORM_HANDLERS = {
    "report_save": service.WriteHandler(save_report, _soft_delete(SavedReport)),
    "feedback_submit": service.WriteHandler(
        submit_feedback,
        undo_feedback,
        on_replay=ensure_feedback_snapshot_for_operation,
    ),
    "doc_ingest": service.WriteHandler(ingest_document, undo_ingest),
    "doc_update": service.WriteHandler(update_document, undo_document_update),
    "doc_retire": service.WriteHandler(retire_document, undo_retire),
    "doc_restore": service.WriteHandler(restore_document, undo_restore),
    # Re-indexing changes nothing a person reads, so there is nothing to undo.
    "doc_reindex": service.WriteHandler(reindex_document),
    "memory_write": service.WriteHandler(write_memory, undo_write_memory),
    "memory_forget": service.WriteHandler(forget, undo_forget),
    "core_memory_edit": service.WriteHandler(
        apply_core_memory_write,
        undo_core_memory_write,
        on_propose=validate_core_memory_proposal,
    ),
    "data_flag_suspect": service.WriteHandler(flag_suspect, clear_suspicion),
    "propose_data_fix": service.WriteHandler(
        stage_fix, cancel_fix, on_propose=label_proposed_fix
    ),
}


def register_platform_writes() -> None:
    service.HANDLERS.update(PLATFORM_HANDLERS)
