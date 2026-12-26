"""Compute the vector of a new report memory (#243).

Requested through the outbox in the transaction that saves the memory, so a crash
or a broker failure redelivers it.
"""

from app.core.celery_app import celery_app
from app.db.session import SessionLocal, set_tenant_scope
from app.modules.memory.models import AnalysisMemory
from app.modules.memory.service import compute_memory_embedding
from app.modules.workflow.delivery.outbox import (
    MEMORY_EMBEDDING_REQUESTED,
    claim_follow_up_event,
    settle_follow_up_event,
)
from app.modules.workflow.models import AnalysisTask
from sqlalchemy import select
from sqlalchemy.orm import Session


def _embed(db: Session, task_id: int) -> bool:
    task = db.get(AnalysisTask, task_id)
    if task is None or task.company_id is None:
        return False
    company_id = task.company_id
    # analysis_memories has forced RLS; the company comes from the task's own row.
    set_tenant_scope(db, company_id)
    memory_id = db.scalar(
        select(AnalysisMemory.id).where(
            AnalysisMemory.source_task_id == task_id,
            AnalysisMemory.company_id == company_id,
        )
    )
    if memory_id is None:
        return False
    updated = compute_memory_embedding(db, memory_id=memory_id, company_id=company_id)
    db.commit()
    return updated


@celery_app.task(name="app.modules.workflow.memory_tasks.embed_report_memory")
def embed_report_memory(task_id: int) -> str:
    with SessionLocal() as db:
        execution_id = claim_follow_up_event(
            db, task_id=task_id, event_type=MEMORY_EMBEDDING_REQUESTED
        )
        if execution_id is None:
            return "no_event"
        updated = _embed(db, task_id)
        # Not reached after a crash or an exception: the event is redelivered.
        settle_follow_up_event(db, execution_id=execution_id)
        return "saved" if updated else "skipped"
