"""Post-task prompt-injection and unsafe-content check worker (shadow mode only)."""

from __future__ import annotations

import logging

from app.core.celery_app import celery_app
from app.core.gateway.base import ModelGateway
from app.core.gateway.factory import get_model_gateway
from app.core.settings import get_settings
from app.db.session import SessionLocal, set_tenant_scope
from app.modules.documents.chunks import DocumentChunk
from app.modules.runtime.content_check import (
    ContentCheckChunk,
    ContentCheckResult,
    check_chunks,
    check_question,
    dedupe_chunk_ids,
)
from app.modules.runtime.context.policies.content_check import CONTENT_CHECK
from app.modules.runtime.model_governance import model_call_scope
from app.modules.runtime.prompts import get_prompt_registry
from app.modules.workflow.audit.events import append_workflow_event
from app.modules.workflow.audit.events_models import WorkflowEvent
from app.modules.workflow.audit.tool_call import ToolCallRecord
from app.modules.workflow.delivery.outbox import (
    CONTENT_CHECK_REQUESTED,
    claim_follow_up_event,
    settle_follow_up_event,
)
from app.modules.workflow.lifecycle.execution_attempt import TaskExecutionAttempt
from app.modules.workflow.models import AnalysisTask
from sqlalchemy import select
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

CONTENT_CHECK_EVENT_TYPE = "content_check"


def _checked_targets(db: Session, *, task_id: int) -> set[str]:
    rows = db.scalars(
        select(WorkflowEvent.details).where(
            WorkflowEvent.task_id == task_id,
            WorkflowEvent.event_type == CONTENT_CHECK_EVENT_TYPE,
        )
    ).all()
    targets: set[str] = set()
    for details in rows:
        target = (details or {}).get("target")
        if isinstance(target, str):
            targets.add(target)
    return targets


def _rag_chunk_ids(db: Session, *, task_id: int) -> list[int]:
    rows = db.scalars(
        select(ToolCallRecord.metadata_json)
        .where(
            ToolCallRecord.task_id == task_id,
            ToolCallRecord.tool_name == "rag_search",
            ToolCallRecord.status == "succeeded",
        )
        .order_by(ToolCallRecord.id.asc())
    ).all()
    ordered_ids: list[int] = []
    for meta in rows:
        raw_ids = (meta or {}).get("chunk_ids")
        if not isinstance(raw_ids, list):
            continue
        for cid in raw_ids:
            if isinstance(cid, int) and not isinstance(cid, bool):
                ordered_ids.append(cid)
    return dedupe_chunk_ids(ordered_ids)


def _record_check_event(
    db: Session,
    *,
    attempt: TaskExecutionAttempt,
    company_id: int,
    result: ContentCheckResult,
) -> None:
    id_key = "chunk_id" if result.target == "chunks" else "id"
    details = {
        "target": result.target,
        "prompt_version": result.prompt_version,
        "sent_count": result.sent_count,
        "skipped_count": result.skipped_count,
        "missing_count": result.missing_count,
        "flagged": [
            {id_key: item.id, "labels": list(item.labels)} for item in result.flagged
        ],
    }
    append_workflow_event(
        db,
        attempt=attempt,
        company_id=company_id,
        event_type=CONTENT_CHECK_EVENT_TYPE,
        node_name=CONTENT_CHECK.node,
        status="succeeded" if result.ok else "failed",
        error_code=result.error,
        details=details,
    )


def _load_company_chunks(
    db: Session,
    *,
    company_id: int,
    chunk_ids: list[int],
) -> tuple[list[ContentCheckChunk], int]:
    rows = db.execute(
        select(DocumentChunk.id, DocumentChunk.content).where(
            DocumentChunk.company_id == company_id,
            DocumentChunk.id.in_(chunk_ids),
        )
    ).all()
    by_id = {row_id: content for row_id, content in rows}
    found = [
        ContentCheckChunk(chunk_id=cid, content=by_id[cid])
        for cid in chunk_ids
        if cid in by_id
    ]
    missing_count = len(chunk_ids) - len(found)
    return found, missing_count


def run_content_check(db: Session, task_id: int, gateway: ModelGateway) -> str:
    """Inspect a task's question and retrieved chunks; returns a short status."""
    record = db.get(AnalysisTask, task_id)
    if record is None or record.company_id is None:
        return "skipped"
    if "content_check_max_calls" not in (record.model_budget_snapshot or {}):
        return "skipped"
    attempt = db.execute(
        select(TaskExecutionAttempt)
        .where(TaskExecutionAttempt.task_id == record.id)
        .order_by(TaskExecutionAttempt.id.desc())
        .limit(1)
    ).scalar_one_or_none()
    if attempt is None:
        return "skipped"

    company_id = record.company_id
    set_tenant_scope(db, company_id)
    already_checked = _checked_targets(db, task_id=record.id)
    prompt_set_version = get_prompt_registry().prompt_set_version
    last_status = "up_to_date"

    with model_call_scope(
        db,
        task=record,
        attempt=attempt,
        fenced=False,
        node_name=CONTENT_CHECK.node,
        prompt_version=prompt_set_version,
    ):
        if "question" not in already_checked:
            q_result = check_question(gateway, record.question)
            _record_check_event(
                db,
                attempt=attempt,
                company_id=company_id,
                result=q_result,
            )
            db.commit()
            logger.info(
                "Task %s content_check question status=%s error=%s flagged=%d",
                record.id,
                "succeeded" if q_result.ok else "failed",
                q_result.error or "none",
                len(q_result.flagged),
            )
            last_status = "checked" if q_result.ok else (q_result.error or "failed")

        if "chunks" not in already_checked:
            chunk_ids = _rag_chunk_ids(db, task_id=record.id)
            if chunk_ids:
                found_chunks, missing_count = _load_company_chunks(
                    db, company_id=company_id, chunk_ids=chunk_ids
                )
                c_result = check_chunks(
                    gateway, found_chunks, missing_count=missing_count
                )
                _record_check_event(
                    db,
                    attempt=attempt,
                    company_id=company_id,
                    result=c_result,
                )
                db.commit()
                logger.info(
                    "Task %s content_check chunks status=%s error=%s sent=%d skipped=%d missing=%d flagged=%d",
                    record.id,
                    "succeeded" if c_result.ok else "failed",
                    c_result.error or "none",
                    c_result.sent_count,
                    c_result.skipped_count,
                    c_result.missing_count,
                    len(c_result.flagged),
                )
                last_status = "checked" if c_result.ok else (c_result.error or "failed")

    return last_status


@celery_app.task(name="app.modules.workflow.content_check_tasks.check_task_content")
def check_task_content(task_id: int) -> str:
    db = SessionLocal()
    try:
        execution_id = claim_follow_up_event(
            db, task_id=task_id, event_type=CONTENT_CHECK_REQUESTED
        )
        if execution_id is None:
            return "no_event"
        if get_settings().content_check_mode == "off":
            outcome = "off"
        else:
            outcome = run_content_check(db, task_id, get_model_gateway())
        settle_follow_up_event(db, execution_id=execution_id)
        return outcome
    finally:
        db.close()
