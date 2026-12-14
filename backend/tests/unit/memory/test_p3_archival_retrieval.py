"""P3-1 unit tests: shared RRF, archival visibility decoupling, pgvector+jieba hybrid recall, async embedding backfill."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from app.core.config.snapshot import runtime_settings
from app.db.session import set_tenant_scope
from app.modules.documents.models import Documents
from app.modules.documents.rrf import fuse_rrf
from app.modules.knowledge.rag.embeddings import EmbeddingProvider
from app.modules.memory import service as memory_service
from app.modules.memory.models import AnalysisMemory
from app.modules.memory.service import (
    MEMORY_EMBEDDING_DIM,
    cleanup_memories,
    compute_memory_embedding,
    memory_search_vector,
    persist_report_memory,
    search_words,
    select_planner_memories,
)
from app.modules.memory.sources import MemorySource
from app.modules.organizations.models import Company, CompanyMember
from app.modules.reporting.schemas import FinalAnalysisReport
from app.modules.workflow.models import AnalysisTask


def _unit_vec(axis: int) -> list[float]:
    vec = [0.0] * MEMORY_EMBEDDING_DIM
    vec[axis] = 1.0
    return vec


def _mix_vec(pairs: list[tuple[int, float]]) -> list[float]:
    vec = [0.0] * MEMORY_EMBEDDING_DIM
    for axis, weight in pairs:
        vec[axis] = weight
    return vec


class _StubEmbedder(EmbeddingProvider):
    def __init__(self, mapping: dict[str, list[float]], default: list[float]) -> None:
        self._mapping = mapping
        self._default = default
        self.calls: list[str] = []

    def embed(self, text: str) -> list[float]:
        self.calls.append(text)
        for key, vector in self._mapping.items():
            if key in text:
                return list(vector)
        return list(self._default)


class _BrokenEmbedder(EmbeddingProvider):
    def embed(self, text: str) -> list[float]:
        raise RuntimeError("local embedding model unavailable")


def _setup_company(db, user, name: str, *, role: str = "analyst") -> Company:
    company = Company(name=name)
    db.add(company)
    db.flush()
    set_tenant_scope(db, company.id)
    db.add(CompanyMember(company_id=company.id, user_id=user.id, role=role))
    db.flush()
    return company


def _add_memory(
    db,
    company: Company,
    user,
    statement: str,
    *,
    age_days: int = 1,
    expires_days: int | None = 365,
    embedding: list[float] | None = None,
    source_document_ids: list[int] | None = None,
    status: str = "active",
    revoked: bool = False,
) -> AnalysisMemory:
    created_at = datetime.now(timezone.utc) - timedelta(days=age_days)
    task = AnalysisTask(
        user_id=user.id,
        company_id=company.id,
        question=statement,
        status="completed",
        stage="completed",
    )
    db.add(task)
    db.flush()
    source = MemorySource(
        company_id=company.id,
        source_task_id=task.id,
        source_type="validated_report",
        idempotency_key=f"p3:{task.id}",
    )
    db.add(source)
    db.flush()
    memory = AnalysisMemory(
        company_id=company.id,
        user_id=user.id,
        source_task_id=task.id,
        memory_source_id=source.id,
        memory_type="validated_report_facts",
        content={"confirmed_facts": [{"statement": statement}]},
        search_vector=memory_search_vector(*search_words(statement)),
        embedding=embedding,
        source_document_ids=[] if source_document_ids is None else source_document_ids,
        status=status,
        revoked=revoked,
        created_at=created_at,
        expires_at=(
            created_at + timedelta(days=expires_days)
            if expires_days is not None
            else None
        ),
    )
    db.add(memory)
    db.flush()
    return memory


def _sample_report(statement: str) -> FinalAnalysisReport:
    return FinalAnalysisReport.model_validate(
        {
            "status": "completed",
            "executive_summary": statement,
            "confirmed_facts": [
                {
                    "fact_id": "f1",
                    "statement": statement,
                    "data_evidence_ids": ["d1"],
                }
            ],
            "data_evidence": [
                {
                    "evidence_id": "d1",
                    "purpose": "p",
                    "columns": ["x"],
                    "rows": [[1]],
                }
            ],
        }
    )


def test_shared_fuse_rrf_boosts_multi_route_hits_and_deduplicates_within_route() -> (
    None
):
    fused = fuse_rrf(
        [
            ("keyword", [("a", 0.9), ("a", 0.5), ("b", 0.8)]),
            ("vector", [("b", 0.95), ("c", 0.7)]),
        ],
        key_fn=lambda item: item[0],
        score_fn=lambda item: item[1],
        rrf_k=60,
    )
    assert [entry.item[0] for entry in fused] == ["b", "a", "c"]
    assert fused[0].labels == ("keyword", "vector")
    assert fused[0].best_score == pytest.approx(0.95)
    assert fused[1].labels == ("keyword",)


def test_archival_visibility_window_decoupled_from_legacy_ttl_and_soft_delete_purge(
    db_session, test_user, monkeypatch
) -> None:
    company = _setup_company(db_session, test_user, "p3-visibility")
    # 90-day-old memory: past legacy 30-day TTL, well inside 365-day archival visibility.
    old_visible = _add_memory(
        db_session,
        company,
        test_user,
        "客户CUST-0280去年第四季度延期回款",
        age_days=90,
        expires_days=365,
    )
    # 400-day-old memory: beyond 365-day archival visibility window.
    too_old = _add_memory(
        db_session,
        company,
        test_user,
        "客户CUST-0280前年季度延期回款",
        age_days=400,
        expires_days=500,
    )

    selected, _ = select_planner_memories(
        db_session,
        company_id=company.id,
        user_id=test_user.id,
        question="CUST-0280延期回款",
    )
    assert [m["memory_id"] for m in selected] == [old_visible.id]

    # Lowering retrieval visibility immediately hides old_visible without touching DB rows.
    monkeypatch.setattr(runtime_settings(), "memory_retrieval_visible_days", 60)
    selected_narrow, _ = select_planner_memories(
        db_session,
        company_id=company.id,
        user_id=test_user.id,
        question="CUST-0280延期回款",
    )
    assert selected_narrow == []

    # Cleanup respects expires_at and keeps 90-day soft-delete physical purge unchanged.
    now = datetime.now(timezone.utc)
    result = cleanup_memories(db_session, company_id=company.id, now=now)
    assert result == {"soft_deleted": 0, "purged": 0}
    assert old_visible.status == "active"
    assert too_old.status == "active"


def test_hybrid_rrf_recalls_120_day_old_paraphrase_despite_100_noise_memories(
    db_session, test_user
) -> None:
    company = _setup_company(db_session, test_user, "p3-hybrid-paraphrase")
    target_vec = _unit_vec(0)
    noise_vec = _unit_vec(1)
    # Zero shared keywords with the query ("账期逾期催收"), 120 days old.
    target = _add_memory(
        db_session,
        company,
        test_user,
        "华东重点大客户资金周转紧张需跟进尾款结算",
        age_days=120,
        expires_days=365,
        embedding=target_vec,
    )
    for i in range(105):
        _add_memory(
            db_session,
            company,
            test_user,
            f"2025年第{i}周常规仓储盘点记录稳定无波动",
            age_days=1 + (i % 10),
            expires_days=365,
            embedding=noise_vec,
        )

    embedder = _StubEmbedder({"应收账款": target_vec}, default=_unit_vec(2))
    selected, _ = select_planner_memories(
        db_session,
        company_id=company.id,
        user_id=test_user.id,
        question="应收账款坏账风险情况",
        limit=5,
        embedder=embedder,
    )
    assert [m["memory_id"] for m in selected] == [target.id]

    # Unrelated question must not trigger false positives above similarity threshold.
    unrelated, _ = select_planner_memories(
        db_session,
        company_id=company.id,
        user_id=test_user.id,
        question="服务器机房空调维护周期",
        limit=5,
        embedder=embedder,
    )
    assert unrelated == []


def test_hybrid_rrf_boosts_candidate_hit_by_both_keyword_and_vector(
    db_session, test_user
) -> None:
    company = _setup_company(db_session, test_user, "p3-hybrid-boost")
    query_vec = _mix_vec([(0, 0.8), (1, 0.6)])
    both = _add_memory(
        db_session,
        company,
        test_user,
        "华东区毛利率下滑原因分析",
        age_days=10,
        embedding=_mix_vec([(0, 0.78), (1, 0.62)]),
    )
    kw_only = _add_memory(
        db_session,
        company,
        test_user,
        "华东区毛利率下滑数据明细",
        age_days=1,
        embedding=_unit_vec(5),  # orthogonal to query_vec
    )
    vec_only = _add_memory(
        db_session,
        company,
        test_user,
        "东部区域利润空间收窄复盘",
        age_days=1,
        embedding=_mix_vec(
            [(0, 0.8), (1, 0.6)]
        ),  # exact vector match, 0 keyword overlap
    )

    embedder = _StubEmbedder({"毛利率": query_vec}, default=_unit_vec(9))
    selected, _ = select_planner_memories(
        db_session,
        company_id=company.id,
        user_id=test_user.id,
        question="华东区毛利率下滑",
        limit=5,
        embedder=embedder,
    )
    ids = [m["memory_id"] for m in selected]
    assert ids[0] == both.id
    assert set(ids) == {both.id, kw_only.id, vec_only.id}


def test_vector_route_enforces_hard_filters_and_source_document_visibility(
    db_session, test_user
) -> None:
    company = _setup_company(db_session, test_user, "p3-vector-acl", role="analyst")
    admin_doc = Documents(
        uploaded_by_user_id=test_user.id,
        company_id=company.id,
        name="admin-only.md",
        content=None,
        source="upload",
        file_path="uploads/admin-only.md",
        file_type=".md",
        file_size=10,
        sha256="sha-p3-admin",
        status="completed",
        min_view_role="admin",
    )
    db_session.add(admin_doc)
    db_session.flush()

    shared_vec = _unit_vec(3)
    # All share identical embedding with the query, but none may pass hard filters.
    _add_memory(
        db_session,
        company,
        test_user,
        "管理员文档推导结论",
        embedding=shared_vec,
        source_document_ids=[admin_doc.id],
    )
    _add_memory(
        db_session,
        company,
        test_user,
        "已撤销结论",
        embedding=shared_vec,
        status="revoked",
        revoked=True,
    )
    _add_memory(
        db_session,
        company,
        test_user,
        "已软删结论",
        embedding=shared_vec,
        status="deleted",
    )

    embedder = _StubEmbedder({"敏感": shared_vec}, default=shared_vec)
    selected, _ = select_planner_memories(
        db_session,
        company_id=company.id,
        user_id=test_user.id,
        question="敏感结论查询",
        embedder=embedder,
    )
    assert selected == []


def test_vector_route_degrades_gracefully_to_keyword_when_embedder_fails(
    db_session, test_user
) -> None:
    company = _setup_company(db_session, test_user, "p3-degrade")
    target = _add_memory(
        db_session,
        company,
        test_user,
        "客户CUST-0280已纳入重点催收",
        embedding=_unit_vec(4),
    )
    selected, _ = select_planner_memories(
        db_session,
        company_id=company.id,
        user_id=test_user.id,
        question="CUST-0280催收情况",
        embedder=_BrokenEmbedder(),
    )
    assert [m["memory_id"] for m in selected] == [target.id]


def test_persist_schedules_async_backfill_only_after_commit_and_compute_is_idempotent(
    db_session, test_user, monkeypatch
) -> None:
    company = _setup_company(db_session, test_user, "p3-backfill")
    queued: list[tuple[int, int]] = []
    monkeypatch.setattr(
        memory_service,
        "_enqueue_memory_embedding_backfill",
        lambda memory_id, company_id: queued.append((memory_id, company_id)),
    )

    task = AnalysisTask(
        user_id=test_user.id,
        company_id=company.id,
        question="华东区销售额复盘",
        status="completed",
        stage="completed",
    )
    db_session.add(task)
    db_session.flush()

    memory = persist_report_memory(
        db_session, task=task, report=_sample_report("华东区销售额同比增长12%。")
    )
    assert memory is not None
    assert memory.embedding is None
    # Not dispatched before commit.
    assert queued == []

    db_session.commit()
    assert queued == [(memory.id, company.id)]

    # Compute embedding once; second call is a no-op (idempotent).
    stub = _StubEmbedder({"华东": _unit_vec(7)}, default=_unit_vec(8))
    assert (
        compute_memory_embedding(
            db_session, memory_id=memory.id, company_id=company.id, embedder=stub
        )
        is True
    )
    db_session.refresh(memory)
    assert memory.embedding is not None
    assert len(memory.embedding) == MEMORY_EMBEDDING_DIM
    assert float(memory.embedding[7]) == pytest.approx(1.0)
    assert (
        compute_memory_embedding(
            db_session, memory_id=memory.id, company_id=company.id, embedder=stub
        )
        is False
    )
    assert len(stub.calls) == 1

    # Rollback clears pending queue without dispatching.
    queued.clear()
    task2 = AnalysisTask(
        user_id=test_user.id,
        company_id=company.id,
        question="华北区销售额复盘",
        status="completed",
        stage="completed",
    )
    db_session.add(task2)
    db_session.flush()
    mem2 = persist_report_memory(
        db_session, task=task2, report=_sample_report("华北区销售额持平。")
    )
    assert mem2 is not None
    db_session.rollback()
    assert queued == []


def test_backfill_celery_task_handles_failure_without_raising(monkeypatch) -> None:
    from app.modules.memory import tasks as memory_tasks

    class _FakeSession:
        def __init__(self) -> None:
            self.rolled_back = False

        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_args) -> None:
            return None

        def commit(self) -> None:
            return None

        def rollback(self) -> None:
            self.rolled_back = True

    fake_db = _FakeSession()
    monkeypatch.setattr(memory_tasks, "SessionLocal", lambda: fake_db)
    monkeypatch.setattr(memory_tasks, "set_tenant_scope", lambda _db, _cid: None)

    def _boom(*_args, **_kwargs):
        raise RuntimeError("embedding boom")

    monkeypatch.setattr(memory_tasks, "compute_memory_embedding", _boom)

    result = memory_tasks.backfill_memory_embedding(123, 45)
    assert result == {"memory_id": 123, "company_id": 45, "updated": False}
    assert fake_db.rolled_back is True


class _StubReranker:
    """Scores by a marker word; raises when told to, like a lost tool service."""

    def __init__(self, relevant: str, *, broken: bool = False) -> None:
        self.relevant = relevant
        self.broken = broken

    def score(self, question: str, passages: list[str]) -> list[float]:
        if self.broken:
            raise RuntimeError("mcp_transport_unavailable")
        return [0.9 if self.relevant in passage else 0.1 for passage in passages]


def test_reranker_drops_vector_hits_that_only_share_phrasing(db_session, test_user):
    company = _setup_company(db_session, test_user, "p3-rerank-filter")
    shared = _unit_vec(5)  # both memories look identical to cosine
    relevant = _add_memory(
        db_session, company, test_user, "库存周转天数偏高需清理呆滞", embedding=shared
    )
    _add_memory(db_session, company, test_user, "一月营收环比增长", embedding=shared)
    embedder = _StubEmbedder({"存货": shared}, default=_unit_vec(6))

    selected, manifest = select_planner_memories(
        db_session,
        company_id=company.id,
        user_id=test_user.id,
        question="存货积压情况",
        embedder=embedder,
        reranker=_StubReranker("库存"),
    )

    assert [m["memory_id"] for m in selected] == [relevant.id]
    assert manifest["rerank"] == {"scored": 2, "kept": 1}


def test_reranker_failure_keeps_keyword_recall_only(db_session, test_user):
    company = _setup_company(db_session, test_user, "p3-rerank-degrade")
    keyword_hit = _add_memory(
        db_session,
        company,
        test_user,
        "客户CUST-0281已纳入重点催收",
        embedding=_unit_vec(7),
    )
    _add_memory(
        db_session, company, test_user, "华东仓储盘点稳定", embedding=_unit_vec(8)
    )
    embedder = _StubEmbedder({"CUST-0281": _unit_vec(8)}, default=_unit_vec(8))

    selected, manifest = select_planner_memories(
        db_session,
        company_id=company.id,
        user_id=test_user.id,
        question="CUST-0281催收情况",
        embedder=embedder,
        reranker=_StubReranker("", broken=True),
    )

    assert [m["memory_id"] for m in selected] == [keyword_hit.id]
    assert manifest["rerank"]["degraded"] is True


def test_remote_reranker_raises_when_the_tool_service_refuses(monkeypatch):
    from app.modules.memory import remote_rerank
    from app.modules.runtime.tools.mcp_client import ServiceReply

    monkeypatch.setattr(
        remote_rerank,
        "call_tool",
        lambda *a, **k: ServiceReply(
            success=False, error_code="tool_current_authorization_denied"
        ),
    )
    reranker = remote_rerank.RemoteReranker(object(), server="http://tools", key=b"k")  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match="authorization_denied"):
        reranker.score("问题", ["记忆"])


def test_reranker_order_replaces_cosine_order(db_session, test_user):
    company = _setup_company(db_session, test_user, "p3-rerank-order")
    closer = _add_memory(
        db_session, company, test_user, "华南门店客流平稳", embedding=_unit_vec(10)
    )
    better = _add_memory(
        db_session,
        company,
        test_user,
        "华南门店库存积压需促销清理",
        embedding=_mix_vec([(10, 0.8), (11, 0.6)]),
    )
    embedder = _StubEmbedder({"存货": _unit_vec(10)}, default=_unit_vec(12))

    class _Prefers:
        def score(self, question, passages):
            return [0.95 if "库存" in p else 0.5 for p in passages]

    selected, _ = select_planner_memories(
        db_session,
        company_id=company.id,
        user_id=test_user.id,
        question="存货滞销",  # no keyword shared with either memory
        embedder=embedder,
        reranker=_Prefers(),
    )
    assert [m["memory_id"] for m in selected] == [better.id, closer.id]


def test_backfill_waits_for_the_outer_commit_after_a_savepoint(
    db_session, test_user, monkeypatch
) -> None:
    company = _setup_company(db_session, test_user, "p3-backfill-savepoint")
    queued: list[int] = []
    monkeypatch.setattr(
        memory_service,
        "_enqueue_memory_embedding_backfill",
        lambda memory_id, company_id: queued.append(memory_id),
    )
    task = AnalysisTask(
        user_id=test_user.id,
        company_id=company.id,
        question="华东区销售额复盘",
        status="completed",
        stage="completed",
    )
    db_session.add(task)
    db_session.flush()

    with db_session.begin_nested():
        memory = persist_report_memory(
            db_session, task=task, report=_sample_report("华东区销售额同比增长12%。")
        )
    assert memory is not None
    assert queued == []

    db_session.commit()
    assert queued == [memory.id]
