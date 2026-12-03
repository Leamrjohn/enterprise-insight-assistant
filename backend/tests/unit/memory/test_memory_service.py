from datetime import datetime, timedelta, timezone

import pytest
from app.db.session import set_tenant_scope
from app.modules.knowledge.rag.validity import business_today
from app.modules.memory.models import AnalysisMemory, MemoryAuditEvent
from app.modules.memory.service import (
    DEFAULT_MEMORY_TTL,
    memory_importance,
    persist_report_memory,
    planner_memories,
    select_planner_memories,
)
from app.modules.memory.sources import MemorySource
from app.modules.organizations.models import Company, CompanyMember
from app.modules.reporting.schemas import FinalAnalysisReport, MetricAssessment
from app.modules.workflow.models import AnalysisTask


def _partial_report() -> FinalAnalysisReport:
    return FinalAnalysisReport.model_validate(
        {
            "status": "partial",
            "executive_summary": "只确认了销售下降事实。",
            "confirmed_facts": [
                {
                    "fact_id": "fact-1",
                    "statement": "华东销售额下降。",
                    "data_evidence_ids": ["data-1"],
                }
            ],
            "hypotheses": [],
            "recommendations": [],
            "data_evidence": [
                {
                    "evidence_id": "data-1",
                    "purpose": "月度销售比较",
                    "columns": ["sales"],
                    "rows": [[100]],
                }
            ],
            "document_citations": [],
            "limitations": [
                {
                    "code": "insufficient_documents",
                    "message": "资料不足。",
                    "next_step": "补充资料。",
                }
            ],
        }
    )


def test_planner_memory_is_scoped_to_active_company_membership(
    db_session, test_user
) -> None:
    company = Company(name="memory-company")
    db_session.add(company)
    db_session.flush()
    set_tenant_scope(db_session, company.id)
    membership = CompanyMember(
        company_id=company.id, user_id=test_user.id, role="analyst"
    )
    task = AnalysisTask(
        user_id=test_user.id,
        company_id=company.id,
        question="销售分析",
        status="partial",
        stage="completed",
    )
    db_session.add_all([membership, task])
    db_session.flush()

    memory = persist_report_memory(db_session, task=task, report=_partial_report())
    db_session.commit()

    assert memory is not None
    assert memory.source is not None
    assert memory.source.idempotency_key == f"validated-report:{task.id}"
    assert memory.expires_at is not None
    assert (
        datetime.now(timezone.utc)
        < memory.expires_at
        <= (datetime.now(timezone.utc) + DEFAULT_MEMORY_TTL)
    )
    assert db_session.query(MemorySource).count() == 1
    assert (
        persist_report_memory(db_session, task=task, report=_partial_report()).id
        == memory.id
    )
    visible = planner_memories(db_session, company_id=company.id, user_id=test_user.id)
    assert visible[0]["content"]["confirmed_facts"][0]["fact_id"] == "fact-1"
    assert "hypotheses" not in visible[0]["content"]

    membership.status = "rejected"
    db_session.commit()
    assert (
        planner_memories(db_session, company_id=company.id, user_id=test_user.id) == []
    )


def test_memory_write_gate_rejects_unpublished_or_factless_reports(
    db_session, test_user
) -> None:
    company = Company(name="memory-write-gate-company")
    db_session.add(company)
    db_session.flush()
    unpublished_task = AnalysisTask(
        user_id=test_user.id,
        company_id=company.id,
        question="not published",
        status="queued",
        stage="queued",
    )
    factless_task = AnalysisTask(
        user_id=test_user.id,
        company_id=company.id,
        question="factless",
        status="partial",
        stage="completed",
    )
    db_session.add_all([unpublished_task, factless_task])
    db_session.flush()

    assert (
        persist_report_memory(
            db_session, task=unpublished_task, report=_partial_report()
        )
        is None
    )
    factless_report = _partial_report().model_copy(update={"confirmed_facts": []})
    assert (
        persist_report_memory(db_session, task=factless_task, report=factless_report)
        is None
    )
    assert db_session.query(MemorySource).count() == 0
    assert db_session.query(AnalysisMemory).count() == 0


def test_expired_or_deleted_source_memory_is_never_selected(
    db_session, test_user
) -> None:
    company = Company(name="memory-expiry-company")
    db_session.add(company)
    db_session.flush()
    set_tenant_scope(db_session, company.id)
    db_session.add(
        CompanyMember(company_id=company.id, user_id=test_user.id, role="analyst")
    )
    task = AnalysisTask(
        user_id=test_user.id,
        company_id=company.id,
        question="source task",
        status="completed",
        stage="completed",
    )
    db_session.add(task)
    db_session.flush()
    source = MemorySource(
        company_id=company.id,
        source_task_id=task.id,
        source_type="validated_report",
        idempotency_key=f"source-delete:{task.id}",
    )
    db_session.add(source)
    db_session.flush()
    expired = AnalysisMemory(
        company_id=company.id,
        user_id=test_user.id,
        source_task_id=task.id,
        memory_source_id=source.id,
        memory_type="validated_report_facts",
        content={"fact": "expired"},
        expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
    )
    db_session.add(expired)
    db_session.commit()

    assert (
        planner_memories(db_session, company_id=company.id, user_id=test_user.id) == []
    )

    expired.expires_at = datetime.now(timezone.utc) + timedelta(days=1)
    db_session.commit()
    assert planner_memories(db_session, company_id=company.id, user_id=test_user.id)

    db_session.delete(source)
    db_session.commit()
    assert db_session.query(AnalysisMemory).count() == 0
    assert (
        planner_memories(db_session, company_id=company.id, user_id=test_user.id) == []
    )


def test_planner_memory_selection_has_a_token_budget_and_metadata_only_manifest(
    db_session, test_user
) -> None:
    company = Company(name="memory-budget-company")
    db_session.add(company)
    db_session.flush()
    set_tenant_scope(db_session, company.id)
    db_session.add(
        CompanyMember(company_id=company.id, user_id=test_user.id, role="analyst")
    )
    small_task = AnalysisTask(
        user_id=test_user.id,
        company_id=company.id,
        question="small",
        status="partial",
        stage="completed",
    )
    large_task = AnalysisTask(
        user_id=test_user.id,
        company_id=company.id,
        question="large",
        status="partial",
        stage="completed",
    )
    db_session.add_all([small_task, large_task])
    db_session.flush()
    db_session.add_all(
        [
            MemorySource(
                company_id=company.id,
                source_task_id=small_task.id,
                source_type="validated_report",
                idempotency_key=f"budget:{small_task.id}",
            ),
            MemorySource(
                company_id=company.id,
                source_task_id=large_task.id,
                source_type="validated_report",
                idempotency_key=f"budget:{large_task.id}",
            ),
        ]
    )
    db_session.flush()
    sources = {
        source.source_task_id: source
        for source in db_session.query(MemorySource).filter(
            MemorySource.source_task_id.in_([small_task.id, large_task.id])
        )
    }
    db_session.add_all(
        [
            AnalysisMemory(
                company_id=company.id,
                user_id=test_user.id,
                source_task_id=small_task.id,
                memory_source_id=sources[small_task.id].id,
                memory_type="validated_report_facts",
                content={"fact": "small"},
            ),
            AnalysisMemory(
                company_id=company.id,
                user_id=test_user.id,
                source_task_id=large_task.id,
                memory_source_id=sources[large_task.id].id,
                memory_type="validated_report_facts",
                content={"fact": "x" * 4000},
            ),
        ]
    )
    db_session.commit()

    memories, manifest = select_planner_memories(
        db_session,
        company_id=company.id,
        user_id=test_user.id,
        max_tokens=100,
    )

    assert memories
    assert all("content" in memory for memory in memories)
    assert manifest["version"] == "planner-memory/v1"
    assert manifest["max_tokens"] == 100
    assert manifest["selected_tokens"] <= 100
    assert any(
        fragment["decision"] == "omitted"
        and fragment["reason"] == "token_budget_exhausted"
        for fragment in manifest["fragments"]
    )
    assert all("content" not in fragment for fragment in manifest["fragments"])


# --- R4 M2: memories are used only while the user may still run an analysis


def _analyst_with_memory(db_session, user, name):
    company = Company(name=name)
    db_session.add(company)
    db_session.flush()
    set_tenant_scope(db_session, company.id)
    membership = CompanyMember(company_id=company.id, user_id=user.id, role="analyst")
    task = AnalysisTask(
        user_id=user.id,
        company_id=company.id,
        question="销售分析",
        status="partial",
        stage="completed",
    )
    db_session.add_all([membership, task])
    db_session.flush()
    persist_report_memory(db_session, task=task, report=_partial_report())
    db_session.flush()
    assert planner_memories(db_session, company_id=company.id, user_id=user.id)
    return company, membership


def test_a_deactivated_account_gets_no_memories(db_session, test_user) -> None:
    company, _ = _analyst_with_memory(db_session, test_user, "memory-deactivated")

    test_user.is_active = False
    db_session.flush()

    assert (
        planner_memories(db_session, company_id=company.id, user_id=test_user.id) == []
    )


def test_a_role_without_analysis_permission_gets_no_memories(
    db_session, test_user
) -> None:
    company, membership = _analyst_with_memory(db_session, test_user, "memory-viewer")

    membership.role = "viewer"
    db_session.flush()

    assert (
        planner_memories(db_session, company_id=company.id, user_id=test_user.id) == []
    )


# --- R4 M3: the write path stores the computed importance and validity


def test_a_new_memory_stores_importance_and_validity_from_the_rules(
    db_session, test_user
) -> None:
    company = Company(name="memory-rules-company")
    db_session.add(company)
    db_session.flush()
    set_tenant_scope(db_session, company.id)
    task = AnalysisTask(
        user_id=test_user.id,
        company_id=company.id,
        question="本月华东销售额",
        status="partial",
        stage="completed",
    )
    db_session.add_all(
        [
            CompanyMember(company_id=company.id, user_id=test_user.id, role="analyst"),
            task,
        ]
    )
    db_session.flush()
    report = _partial_report()

    memory = persist_report_memory(db_session, task=task, report=report)

    assert memory is not None
    assert memory.importance == pytest.approx(memory_importance(report))
    assert memory.importance != 0.5
    assert memory.business_valid_until == business_today()


# --- R4 M5: a newer conclusion on the same structured subject replaces the old one


def _revenue_report(statement: str) -> FinalAnalysisReport:
    report = _partial_report()
    evidence = report.data_evidence[0].model_copy(
        update={
            "metric_assessment": MetricAssessment(
                status="supported",
                reason="登记指标",
                metric_definition_ref="revenue/v1",
            )
        }
    )
    fact = report.confirmed_facts[0].model_copy(update={"statement": statement})
    return report.model_copy(
        update={"data_evidence": [evidence], "confirmed_facts": [fact]}
    )


def _task(db_session, company, user, question, entities):
    task = AnalysisTask(
        user_id=user.id,
        company_id=company.id,
        question=question,
        status="partial",
        stage="completed",
        result_data={"evaluation_facts": {"entities": entities, "period": "2025-08"}},
    )
    db_session.add(task)
    db_session.flush()
    return task


def test_another_wording_with_a_new_conclusion_supersedes_with_an_audit(
    db_session, test_user
) -> None:
    company = Company(name="memory-subject-company")
    db_session.add(company)
    db_session.flush()
    set_tenant_scope(db_session, company.id)
    db_session.add(
        CompanyMember(company_id=company.id, user_id=test_user.id, role="analyst")
    )
    old = persist_report_memory(
        db_session,
        task=_task(db_session, company, test_user, "2025年8月华东销售额", ["华东"]),
        report=_revenue_report("华东 8 月销售额 100 万。"),
    )
    north = persist_report_memory(
        db_session,
        task=_task(db_session, company, test_user, "2025年8月华北销售额", ["华北"]),
        report=_revenue_report("华北 8 月销售额 80 万。"),
    )
    new = persist_report_memory(
        db_session,
        task=_task(db_session, company, test_user, "华东2025年8月的销售额", ["华东区"]),
        report=_revenue_report("华东 8 月销售额 120 万（数据已更正）。"),
    )
    db_session.flush()

    assert old is not None and north is not None and new is not None
    assert old.subject_key == new.subject_key != north.subject_key
    assert (old.status, old.superseded_by_id) == ("superseded", new.id)
    assert north.status == "active"
    assert (new.subject_metric, new.subject_entities) == ("revenue/v1", ["EAST"])
    audit = (
        db_session.query(MemoryAuditEvent)
        .filter_by(memory_id=old.id, action="superseded")
        .one()
    )
    assert audit.details["subject_metric"] == "revenue/v1"
    assert audit.details["subject_entities"] == ["EAST"]
    assert audit.details["period"] == ["2025-08-01", "2025-08-31"]
