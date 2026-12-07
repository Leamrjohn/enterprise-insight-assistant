"""R4 M11: after a deletion nothing of the memory can be read back."""

import json
from datetime import datetime, timedelta, timezone

from app.db.session import set_tenant_scope
from app.modules.identity.models import User
from app.modules.memory.glossary import GlossaryTerm, create_draft
from app.modules.memory.models import AnalysisMemory, CoreMemoryBlock, MemoryAuditEvent
from app.modules.memory.service import (
    cleanup_memories,
    flag_memory,
    persist_report_memory,
)
from app.modules.memory.sources import MemorySource
from app.modules.organizations.models import Company, CompanyMember
from app.modules.reporting.schemas import FinalAnalysisReport, MetricAssessment
from app.modules.workflow.models import AnalysisTask

FACT = "客户华东贸易8月回款风险上升。"
SQL = (
    "SELECT SUM(o.total_amount) FROM sales_orders AS o JOIN customers AS c "
    "ON c.id = o.customer_id WHERE c.name = '华东贸易'"
)
_TABLES = (
    AnalysisMemory,
    MemorySource,
    MemoryAuditEvent,
    GlossaryTerm,
    CoreMemoryBlock,
)


def _report(statement: str) -> FinalAnalysisReport:
    return FinalAnalysisReport.model_validate(
        {
            "status": "partial",
            "executive_summary": "回款风险。",
            "confirmed_facts": [
                {"fact_id": "f1", "statement": statement, "data_evidence_ids": ["d1"]}
            ],
            "hypotheses": [],
            "recommendations": [],
            "data_evidence": [
                {
                    "evidence_id": "d1",
                    "purpose": "回款",
                    "sql": SQL,
                    "columns": ["x"],
                    "rows": [[1]],
                    "metric_assessment": MetricAssessment(
                        status="supported",
                        reason="登记",
                        metric_definition_ref="revenue/v1",
                    ).model_dump(),
                }
            ],
            "document_citations": [],
            "limitations": [
                {"code": "insufficient_documents", "message": "无", "next_step": "无"}
            ],
        }
    )


def _setup(db, name):
    company = Company(name=name)
    user = User(name=f"{name}-user", api_key=f"{name}-key")
    db.add_all([company, user])
    db.flush()
    set_tenant_scope(db, company.id)
    db.add(CompanyMember(company_id=company.id, user_id=user.id, role="owner"))
    db.flush()

    def write(statement):
        task = AnalysisTask(
            user_id=user.id,
            company_id=company.id,
            question="2025年8月华东贸易回款",
            status="partial",
            stage="completed",
        )
        db.add(task)
        db.flush()
        memory = persist_report_memory(db, task=task, report=_report(statement))
        db.flush()
        return task, memory

    return company, user, write


def _rows(db, company_id):
    return {
        model.__tablename__: db.query(model).filter_by(company_id=company_id).count()
        for model in _TABLES
    }


def test_a_purged_memory_leaves_only_who_did_what_and_when(db_session) -> None:
    company, _, write = _setup(db_session, "m11-purge")
    _, old = write(FACT)
    _, new = write(
        "客户华东贸易8月回款风险已缓解。"
    )  # supersedes old: audit has the subject
    flag_memory(db_session, new, actor_kind="model", reason=f"与查询矛盾：{FACT}")
    db_session.flush()
    ids = {old.id, new.id}

    later = datetime.now(timezone.utc) + timedelta(days=400)
    cleanup_memories(db_session, company_id=company.id, now=later)
    for memory in db_session.query(AnalysisMemory).filter(AnalysisMemory.id.in_(ids)):
        memory.status, memory.deleted_at = "deleted", later - timedelta(days=200)
    db_session.flush()
    cleanup_memories(db_session, company_id=company.id, now=later)
    db_session.flush()

    assert (
        db_session.query(AnalysisMemory).filter(AnalysisMemory.id.in_(ids)).all() == []
    )
    events = (
        db_session.query(MemoryAuditEvent)
        .filter(MemoryAuditEvent.original_memory_id.in_(ids))
        .all()
    )
    assert {e.action for e in events} >= {"created", "superseded", "flagged", "purged"}
    stored = json.dumps([(e.reason, e.details) for e in events], ensure_ascii=False)
    assert "华东贸易" not in stored and "回款" not in stored
    assert all(e.memory_id is None for e in events)


def test_deleting_the_company_removes_every_memory_row(db_session) -> None:
    company, user, write = _setup(db_session, "m11-company")
    write(FACT)
    create_draft(
        db_session,
        company_id=company.id,
        user_id=user.id,
        term="回款",
        definition="到账金额。",
        kind="metric",
    )
    db_session.add(
        CoreMemoryBlock(
            company_id=company.id,
            user_id=user.id,
            block_key="standing_constraints",
            content="默认口径：已交付订单",
            updated_by=user.id,
        )
    )
    db_session.flush()
    assert all(_rows(db_session, company.id).values())

    db_session.delete(company)
    db_session.flush()

    assert not any(_rows(db_session, company.id).values())


# A user with tasks cannot be deleted (analysis_tasks.user_id restricts it); an
# account is deactivated instead, and R4 M2 already gives it no memories.


def test_deleting_the_source_task_removes_its_memory_and_source(db_session) -> None:
    company, _, write = _setup(db_session, "m11-task")
    task, _ = write(FACT)

    db_session.delete(task)
    db_session.flush()

    counts = _rows(db_session, company.id)
    assert counts["analysis_memories"] == counts["memory_sources"] == 0
