import re
from datetime import date, datetime, timedelta, timezone

import pytest
from app.db.session import set_tenant_scope
from app.modules.documents.chunks import DocumentChunk
from app.modules.documents.models import Documents
from app.modules.knowledge.rag.validity import business_today
from app.modules.memory import service as memory_service
from app.modules.memory.models import AnalysisMemory, MemoryAuditEvent
from app.modules.memory.service import (
    DEFAULT_MEMORY_RETRIEVAL_VISIBLE,
    memory_importance,
    persist_report_memory,
    planner_memories,
    select_planner_memories,
)
from app.modules.memory.sources import MemorySource
from app.modules.organizations.models import Company, CompanyMember
from app.modules.reporting.schemas import (
    DocumentCitation,
    FinalAnalysisReport,
    Limitation,
    MetricAssessment,
)
from app.modules.workflow.models import AnalysisTask


def _partial_report() -> FinalAnalysisReport:
    return FinalAnalysisReport.model_validate(
        {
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
        <= (datetime.now(timezone.utc) + DEFAULT_MEMORY_RETRIEVAL_VISIBLE)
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
        source_document_ids=[],  # cites no documents (R4 M6)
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
                source_document_ids=[],  # cites no documents (R4 M6)
                company_id=company.id,
                user_id=test_user.id,
                source_task_id=small_task.id,
                memory_source_id=sources[small_task.id].id,
                memory_type="validated_report_facts",
                content={"fact": "small"},
            ),
            AnalysisMemory(
                source_document_ids=[],  # cites no documents (R4 M6)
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
    # W3-8: the data's date is about this report; later questions must not see it.
    report.limitations.append(
        Limitation(code="data_as_of", message="经营数据截至", next_step="重新提问")
    )

    memory = persist_report_memory(db_session, task=task, report=report)

    assert memory is not None
    assert [item["code"] for item in memory.content["limitations"]] == [
        "insufficient_documents"
    ]
    assert memory.importance == pytest.approx(memory_importance(report))
    assert memory.importance != 0.5
    assert memory.business_valid_until == business_today()


# --- R4 M5: a newer conclusion on the same structured subject replaces the old one


def _revenue_report(statement: str, region: str = "EAST") -> FinalAnalysisReport:
    """A revenue report whose SQL filtered on region: the subject's entity (M13)."""
    report = _partial_report()
    evidence = report.data_evidence[0].model_copy(
        update={
            "sql": (
                "SELECT SUM(o.total_amount) FROM sales_orders AS o JOIN customers AS c "
                f"ON c.id = o.customer_id WHERE c.region_code = '{region}'"
            ),
            "metric_assessment": MetricAssessment(
                status="supported",
                reason="登记指标",
                metric_definition_ref="revenue/v1",
            ),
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
        report=_revenue_report("华北 8 月销售额 80 万。", region="NORTH"),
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
    assert (new.subject_metric, new.subject_entities) == (
        "revenue/v1",
        ["customers.region_code=EAST"],
    )
    audit = (
        db_session.query(MemoryAuditEvent)
        .filter_by(memory_id=old.id, action="superseded")
        .one()
    )
    assert audit.details["subject_metric"] == "revenue/v1"
    assert audit.details["subject_entities"] == ["customers.region_code=EAST"]
    assert audit.details["period"] == ["2025-08-01", "2025-08-31"]


# --- R4 M6: a memory may not show more than its sources


def _document(db_session, company, user, name, min_view_role="any"):
    document = Documents(
        uploaded_by_user_id=user.id,
        company_id=company.id,
        name=f"{name}.md",
        content=None,
        source="upload",
        file_path=f"uploads/{name}.md",
        file_type=".md",
        file_size=20,
        sha256=f"sha-{name}",
        status="completed",
        min_view_role=min_view_role,
    )
    db_session.add(document)
    db_session.flush()
    return document


def _chunk(db_session, document):
    chunk = DocumentChunk(
        document_id=document.id,
        company_id=document.company_id,
        chunk_strategy="paragraph",
        chunk_index=0,
        content="售后方案",
        token_count=1,
        embedding=[0.1] * 384,
    )
    db_session.add(chunk)
    db_session.flush()
    return chunk


def _memory_citing(db_session, user, name, *, role, citations):
    """A company where user has role and one memory whose report cites citations(company)."""
    company = Company(name=name)
    db_session.add(company)
    db_session.flush()
    set_tenant_scope(db_session, company.id)
    membership = CompanyMember(company_id=company.id, user_id=user.id, role=role)
    task = AnalysisTask(
        user_id=user.id,
        company_id=company.id,
        question="售后方案",
        status="partial",
        stage="completed",
    )
    db_session.add_all([membership, task])
    db_session.flush()
    report = _partial_report().model_copy(
        update={"document_citations": citations(company)}
    )
    memory = persist_report_memory(db_session, task=task, report=report)
    db_session.flush()
    return company, membership, memory


def _cite(document, chunk_id=None):
    return DocumentCitation(
        chunk_id=chunk_id or 1, document_id=document.id, excerpt="售后方案"
    )


def _selected(db_session, company, user):
    return planner_memories(db_session, company_id=company.id, user_id=user.id)


def test_a_memory_records_the_documents_its_report_cited(db_session, test_user) -> None:
    documents = {}

    def citations(company):
        first = _document(db_session, company, test_user, "m6-first")
        second = _document(db_session, company, test_user, "m6-second")
        documents.update(first=first, second=second)
        chunk = _chunk(db_session, second)
        # The second citation has no document_id: it is found through its chunk.
        return [
            _cite(second, chunk.id).model_copy(update={"document_id": None}),
            _cite(first),
            _cite(first),
        ]

    _, _, memory = _memory_citing(
        db_session, test_user, "m6-records", role="analyst", citations=citations
    )

    assert memory.source_document_ids == sorted(
        [documents["first"].id, documents["second"].id]
    )


def test_a_citation_that_cannot_be_resolved_leaves_the_sources_unknown(
    db_session, test_user
) -> None:
    def citations(company):
        return [DocumentCitation(chunk_id=987654321, excerpt="已删除的片段")]

    company, _, memory = _memory_citing(
        db_session, test_user, "m6-unknown", role="analyst", citations=citations
    )

    assert memory.source_document_ids is None
    assert _selected(db_session, company, test_user) == []


def test_a_memory_citing_no_documents_is_still_used(db_session, test_user) -> None:
    company, _, memory = _memory_citing(
        db_session, test_user, "m6-data-only", role="analyst", citations=lambda c: []
    )

    assert memory.source_document_ids == []
    assert len(_selected(db_session, company, test_user)) == 1


def test_a_lowered_role_hides_a_memory_citing_an_admin_document(
    db_session, test_user
) -> None:
    company, membership, _ = _memory_citing(
        db_session,
        test_user,
        "m6-lowered",
        role="admin",
        citations=lambda c: [
            _cite(_document(db_session, c, test_user, "m6-admin-doc", "admin"))
        ],
    )
    assert len(_selected(db_session, company, test_user)) == 1

    membership.role = "analyst"
    db_session.flush()

    assert _selected(db_session, company, test_user) == []


def test_a_document_raised_after_the_memory_was_written_hides_it(
    db_session, test_user
) -> None:
    documents = []

    def citations(company):
        documents.append(_document(db_session, company, test_user, "m6-raised"))
        return [_cite(documents[0])]

    company, _, _ = _memory_citing(
        db_session, test_user, "m6-raised", role="analyst", citations=citations
    )
    assert len(_selected(db_session, company, test_user)) == 1

    documents[0].min_view_role = "admin"
    db_session.flush()

    assert _selected(db_session, company, test_user) == []


@pytest.mark.parametrize(
    ("change", "still_used"),
    [
        ({"retired_at": datetime.now(timezone.utc)}, False),
        ({"effective_to": business_today() - timedelta(days=1)}, False),
        ({"effective_to": business_today()}, True),
    ],
)
def test_a_retired_or_ended_source_hides_the_memory(
    db_session, test_user, change, still_used
) -> None:
    documents = []

    def citations(company):
        documents.append(_document(db_session, company, test_user, "m6-ended"))
        return [_cite(documents[0])]

    company, _, _ = _memory_citing(
        db_session, test_user, "m6-ended", role="analyst", citations=citations
    )
    for field, value in change.items():
        setattr(documents[0], field, value)
    db_session.flush()

    assert (len(_selected(db_session, company, test_user)) == 1) is still_used


def test_the_memory_list_hides_what_the_caller_may_no_longer_see(
    db_session, test_user
) -> None:
    from app.modules.memory.api import list_memories, list_memory_audit
    from app.modules.organizations.access import CurrentCompanyContext
    from fastapi import HTTPException

    company, membership, memory = _memory_citing(
        db_session,
        test_user,
        "m6-list",
        role="admin",
        citations=lambda c: [
            _cite(_document(db_session, c, test_user, "m6-list-doc", "admin"))
        ],
    )
    context = CurrentCompanyContext(
        user=test_user, company=company, membership=membership
    )
    assert [m.id for m in list_memories(None, 50, context, db_session)] == [memory.id]

    membership.role = "analyst"
    db_session.flush()

    assert list_memories(None, 50, context, db_session) == []
    with pytest.raises(HTTPException):
        list_memory_audit(memory.id, context, db_session)


# --- R4 M4: the database hands the scorer a bounded set of candidates


def test_the_stored_words_weigh_an_identifier_above_common_words(
    db_session, test_user
) -> None:
    company, _ = _analyst_with_memory(db_session, test_user, "m4-words")
    memory = persist_report_memory(
        db_session,
        task=_task(db_session, company, test_user, "CUST-0280 风险", ["CUST-0280"]),
        report=_revenue_report("客户CUST-0280回款风险高。"),
    )
    db_session.flush()
    db_session.refresh(memory)

    assert re.search(r"'0280':\d+A", memory.search_vector)
    assert re.search(r"'回款':\d+(?!A)", memory.search_vector)


def test_candidates_are_bounded_and_ranked_by_weighted_words(
    db_session, test_user, monkeypatch
) -> None:
    company, _ = _analyst_with_memory(db_session, test_user, "m4-bounded")
    statements = {
        "CUST-0280": ("客户CUST-0280坏账准备充足。", "EAST"),
        "NORTH": ("华北回款风险上升。", "NORTH"),
        "SOUTH": ("华南回款风险上升。", "SOUTH"),
    }
    ids = {
        entity: persist_report_memory(
            db_session,
            task=_task(db_session, company, test_user, statement, [entity]),
            report=_revenue_report(statement, region=region),
        ).id
        for entity, (statement, region) in statements.items()
    }
    # Older than the others: on a tie in words it would lose to them.
    db_session.get(AnalysisMemory, ids["CUST-0280"]).created_at -= timedelta(days=1)
    db_session.flush()
    monkeypatch.setattr(memory_service, "MAX_CANDIDATES", 2)

    selected, _ = select_planner_memories(
        db_session,
        company_id=company.id,
        user_id=test_user.id,
        question="CUST-0280回款风险",
    )

    # The oldest memory wins on its customer number; only one of the two
    # newer "回款风险" memories fits in the two candidates.
    chosen = [m["memory_id"] for m in selected]
    assert chosen[0] == ids["CUST-0280"]
    assert len(chosen) == 2


def test_a_question_without_index_words_selects_nothing(db_session, test_user) -> None:
    company, _ = _analyst_with_memory(db_session, test_user, "m4-no-words")

    selected, _ = select_planner_memories(
        db_session, company_id=company.id, user_id=test_user.id, question="什么"
    )

    assert selected == []


# --- R4 M12: recorded time and business time are two timelines


def _one_memory(db_session, user, name):
    company, _ = _analyst_with_memory(db_session, user, name)
    memory = db_session.query(AnalysisMemory).filter_by(company_id=company.id).one()
    return company, memory


def _ended(db_session, memory) -> bool:
    db_session.flush()
    db_session.refresh(memory)
    return memory.recorded_until is not None


def test_every_way_out_of_active_ends_the_recorded_time_and_back_reopens_it(
    db_session, test_user
) -> None:
    _, memory = _one_memory(db_session, test_user, "m12-transitions")
    assert not _ended(db_session, memory)

    memory_service.flag_memory(db_session, memory, actor_kind="model", reason="x")
    assert _ended(db_session, memory)
    memory_service.review_memory(
        db_session,
        memory,
        memory_service.MemoryReview("restore", "ok", reviewer_user_id=test_user.id),
    )
    assert not _ended(db_session, memory)

    previous = memory_service.forget_memory(
        db_session, memory, actor_user_id=test_user.id, reason="x"
    )
    assert _ended(db_session, memory)
    memory_service.restore_forgotten_memory(
        db_session, memory, previous_status=previous, actor_user_id=test_user.id
    )
    assert not _ended(db_session, memory)

    memory_service.flag_memory(db_session, memory, actor_kind="model", reason="x")
    memory_service.review_memory(
        db_session,
        memory,
        memory_service.MemoryReview("revoke", "bad", reviewer_user_id=test_user.id),
    )
    assert _ended(db_session, memory)


def test_a_superseded_then_deleted_memory_keeps_its_first_end(
    db_session, test_user
) -> None:
    company, memory = _one_memory(db_session, test_user, "m12-first-end")
    memory_service._set_status(memory, "superseded")
    db_session.flush()
    db_session.refresh(memory)
    first_end = memory.recorded_until - timedelta(hours=1)
    memory.recorded_until = first_end
    db_session.flush()

    memory_service.cleanup_memories(
        db_session,
        company_id=company.id,
        now=datetime.now(timezone.utc) + timedelta(days=400),
    )
    db_session.flush()
    db_session.refresh(memory)

    assert memory.status == "deleted"
    assert memory.recorded_until == first_end


def _memory_at(db_session, company, user, created, until=None, period=None):
    task = AnalysisTask(
        user_id=user.id,
        company_id=company.id,
        question="as of",
        status="completed",
        stage="completed",
    )
    db_session.add(task)
    db_session.flush()
    source = MemorySource(
        company_id=company.id,
        source_task_id=task.id,
        source_type="validated_report",
        idempotency_key=f"m12:{task.id}",
    )
    db_session.add(source)
    db_session.flush()
    memory = AnalysisMemory(
        source_document_ids=[],
        company_id=company.id,
        user_id=user.id,
        source_task_id=task.id,
        memory_source_id=source.id,
        memory_type="validated_report_facts",
        content={"confirmed_facts": []},
        created_at=created,
        recorded_until=until,
        status="active" if until is None else "superseded",
        period_start=period[0] if period else None,
        period_end=period[1] if period else None,
    )
    db_session.add(memory)
    db_session.flush()
    return memory.id


def test_memories_as_of_answer_what_was_believed_then(db_session, test_user) -> None:
    company, _ = _one_memory(db_session, test_user, "m12-as-of")
    now = datetime.now(timezone.utc)
    day = timedelta(days=1)
    kept = _memory_at(db_session, company, test_user, now - 3 * day)
    replaced = _memory_at(db_session, company, test_user, now - 3 * day, now - day)
    later = _memory_at(db_session, company, test_user, now - day / 2)

    def believed(at, **kwargs):
        return [
            m.id
            for m in memory_service.memories_as_of(
                db_session,
                company_id=company.id,
                user_id=test_user.id,
                recorded_at=at,
                **kwargs,
            )
            if m.id in {kept, replaced, later}
        ]

    assert believed(now - 2 * day) == [kept, replaced]
    assert believed(now - day) == [kept]  # the end itself is no longer believed
    assert sorted(believed(now)) == sorted([kept, later])
    assert believed(now - 4 * day) == []


def test_memories_as_of_can_also_ask_what_was_true_on_a_day(
    db_session, test_user
) -> None:
    company, _ = _one_memory(db_session, test_user, "m12-true-on")
    now = datetime.now(timezone.utc)
    august = _memory_at(
        db_session,
        company,
        test_user,
        now - timedelta(days=1),
        period=(date(2025, 8, 1), date(2025, 8, 31)),
    )
    july = _memory_at(
        db_session,
        company,
        test_user,
        now - timedelta(days=1),
        period=(date(2025, 7, 1), date(2025, 7, 31)),
    )

    found = [
        m.id
        for m in memory_service.memories_as_of(
            db_session,
            company_id=company.id,
            user_id=test_user.id,
            recorded_at=now,
            true_on=date(2025, 8, 15),
        )
    ]

    assert august in found and july not in found


def test_memories_as_of_never_crosses_users_or_companies(db_session, test_user) -> None:
    from app.modules.identity.models import User

    company, _ = _one_memory(db_session, test_user, "m12-isolated")
    yesterday = datetime.now(timezone.utc) - timedelta(days=1)
    colleague = User(name="m12-colleague", api_key="m12-colleague-key")
    stranger = User(name="m12-stranger", api_key="m12-stranger-key")
    other = Company(name="m12-other-company")
    db_session.add_all([colleague, stranger, other])
    db_session.flush()
    db_session.add(
        CompanyMember(company_id=company.id, user_id=colleague.id, role="analyst")
    )
    colleagues = _memory_at(db_session, company, colleague, yesterday)
    set_tenant_scope(db_session, other.id)
    db_session.add(CompanyMember(company_id=other.id, user_id=stranger.id))
    strangers = _memory_at(db_session, other, stranger, yesterday)
    set_tenant_scope(db_session, company.id)

    found = memory_service.memories_as_of(
        db_session,
        company_id=company.id,
        user_id=test_user.id,
        recorded_at=datetime.now(timezone.utc),
    )

    assert {m.id for m in found}.isdisjoint({colleagues, strangers})
    assert {(m.company_id, m.user_id) for m in found} == {(company.id, test_user.id)}


def test_a_late_result_from_an_earlier_task_does_not_replace_the_newer_one(
    db_session, test_user
) -> None:
    company = Company(name="m12-late")
    db_session.add(company)
    db_session.flush()
    set_tenant_scope(db_session, company.id)
    db_session.add(
        CompanyMember(company_id=company.id, user_id=test_user.id, role="analyst")
    )
    early = _task(db_session, company, test_user, "2025年8月华东销售额", ["华东"])
    early.created_at = datetime.now(timezone.utc) - timedelta(minutes=10)
    newer_task = _task(db_session, company, test_user, "华东8月销售额", ["华东"])
    db_session.flush()

    newer = persist_report_memory(
        db_session, task=newer_task, report=_revenue_report("华东 8 月销售额 130 万。")
    )
    late = persist_report_memory(
        db_session, task=early, report=_revenue_report("华东 8 月销售额 100 万。")
    )
    db_session.flush()
    db_session.refresh(late)
    db_session.refresh(newer)

    assert newer.status == "active"
    assert (late.status, late.superseded_by_id) == ("superseded", newer.id)
    assert late.recorded_until is not None
    audit = (
        db_session.query(MemoryAuditEvent)
        .filter_by(original_memory_id=late.id, action="superseded")
        .one()
    )
    assert audit.details["late_arrival"] is True


# --- R4 M13: another name of the same region recalls the memory


def test_a_question_naming_the_region_differently_still_recalls_it(
    db_session, test_user
) -> None:
    company, _ = _analyst_with_memory(db_session, test_user, "m13-recall")
    west = persist_report_memory(
        db_session,
        task=_task(db_session, company, test_user, "西部坏账", ["西部"]),
        report=_revenue_report("西部坏账准备上升。", region="WEST"),
    )
    db_session.flush()

    selected, _ = select_planner_memories(
        db_session, company_id=company.id, user_id=test_user.id, question="华西区应收"
    )

    assert [m["memory_id"] for m in selected] == [west.id]


@pytest.mark.parametrize(("complete", "remembered"), [(False, True), (True, False)])
def test_a_partial_answer_keeps_its_memory_rule_on_a_completed_task(
    db_session, test_user, complete, remembered
) -> None:
    """Decision 42 step 2a-2: a partial report is still remembered, a complete one
    cut short by a stop still is not, as when these tasks had status partial."""
    company = Company(name=f"partial-answer-{complete}")
    db_session.add(company)
    db_session.flush()
    set_tenant_scope(db_session, company.id)
    task = AnalysisTask(
        user_id=test_user.id,
        company_id=company.id,
        question="销售分析",
        status="completed",
        stage="completed",
        result_data={"answer_result": {"kind": "partial_answer"}},
    )
    db_session.add_all(
        [
            CompanyMember(company_id=company.id, user_id=test_user.id, role="analyst"),
            task,
        ]
    )
    db_session.flush()
    report = _partial_report()
    if complete:
        report = report.model_copy(update={"limitations": []})
    assert report.complete is complete

    memory = persist_report_memory(db_session, task=task, report=report)

    assert (memory is not None) is remembered
