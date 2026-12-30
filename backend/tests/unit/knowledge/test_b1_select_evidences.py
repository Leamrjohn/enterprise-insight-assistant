"""Unit tests for B1 retrieval evidence selection, dedup/merge, and RAGTool wiring."""

from __future__ import annotations

import pytest
from app.core.config.snapshot import runtime_settings
from app.modules.analysis.tool_protocol import ToolInput
from app.modules.knowledge import tool as tool_module
from app.modules.knowledge.rag.engine import (
    EvidenceRef,
    deduplicate_and_merge_evidences,
    select_evidences,
)
from app.modules.knowledge.tool import RAGTool


def _make_evidence(
    chunk_id: int,
    *,
    document_id: int = 1,
    content: str | None = None,
    score: float = 0.8,
    rerank_score: float | None = 0.9,
    page_number: int | None = 1,
    paragraph_start: int | None = None,
    paragraph_end: int | None = None,
    version_number: int | None = 1,
) -> EvidenceRef:
    return EvidenceRef(
        chunk_id=chunk_id,
        document_id=document_id,
        content=content if content is not None else f"第{chunk_id}段独立业务事实内容。",
        score=score,
        rerank_score=rerank_score,
        document_name=f"doc-{document_id}.md",
        document_type=".md",
        page_number=page_number,
        paragraph_start=paragraph_start,
        paragraph_end=paragraph_end,
        version_number=version_number,
    )


def test_merged_chunk_keeps_highest_scoring_chunk_id_and_metadata() -> None:
    earlier_lower = _make_evidence(
        10,
        document_id=1,
        content="华东区上半年重点推进大客户续约计划。",
        rerank_score=0.72,
        paragraph_start=1,
        paragraph_end=2,
    )
    later_higher = _make_evidence(
        11,
        document_id=1,
        content="下半年将续约折扣上限调整为8%。",
        rerank_score=0.95,
        paragraph_start=3,
        paragraph_end=4,
    )

    merged = deduplicate_and_merge_evidences([earlier_lower, later_higher])
    assert len(merged) == 1
    assert merged[0].chunk_id == 11
    assert merged[0].rerank_score == 0.95
    assert merged[0].paragraph_start == 1
    assert merged[0].paragraph_end == 4
    assert "华东区上半年重点推进大客户续约计划。" in merged[0].content
    assert "下半年将续约折扣上限调整为8%。" in merged[0].content


def test_different_documents_and_different_versions_do_not_merge() -> None:
    doc1 = _make_evidence(
        1,
        document_id=1,
        content="文档一第一段核心政策说明。",
        rerank_score=0.9,
        paragraph_start=1,
        paragraph_end=1,
        version_number=1,
    )
    doc2 = _make_evidence(
        2,
        document_id=2,
        content="文档二第二段核心政策说明。",
        rerank_score=0.85,
        paragraph_start=2,
        paragraph_end=2,
        version_number=1,
    )
    same_doc_v2 = _make_evidence(
        3,
        document_id=1,
        content="文档一第二版本第二段核心政策说明。",
        rerank_score=0.8,
        paragraph_start=2,
        paragraph_end=2,
        version_number=2,
    )

    result = deduplicate_and_merge_evidences([doc1, doc2, same_doc_v2])
    assert [e.chunk_id for e in result] == [1, 2, 3]


def test_near_duplicates_keep_higher_scoring_chunk() -> None:
    high = _make_evidence(
        100,
        document_id=1,
        content="公司差旅报销标准规定一线城市住宿上限为每晚600元。",
        rerank_score=0.93,
    )
    dup = _make_evidence(
        101,
        document_id=1,
        content="公司差旅报销标准规定：一线城市住宿上限为每晚600元！",
        rerank_score=0.61,
    )

    result = deduplicate_and_merge_evidences([dup, high])
    assert [e.chunk_id for e in result] == [100]


def test_select_evidences_does_not_admit_low_score_chunks_when_top_k_grows() -> None:
    candidates = [
        _make_evidence(1, document_id=1, rerank_score=0.91),
        _make_evidence(2, document_id=2, rerank_score=0.62),
        _make_evidence(3, document_id=3, rerank_score=0.49),
        _make_evidence(4, document_id=4, rerank_score=0.12),
    ]

    selected = select_evidences(candidates, min_score=0.5, top_k=8)
    assert [e.chunk_id for e in selected] == [1, 2]


def test_select_evidences_degraded_preserves_retrieval_order_without_rerank_cutoff() -> (
    None
):
    candidates = [
        _make_evidence(1, document_id=1, score=0.45, rerank_score=None),
        _make_evidence(2, document_id=2, score=0.40, rerank_score=None),
        _make_evidence(3, document_id=3, score=0.35, rerank_score=None),
        _make_evidence(4, document_id=4, score=0.20, rerank_score=None),
    ]

    selected = select_evidences(candidates, min_score=None, top_k=3)
    assert [e.chunk_id for e in selected] == [1, 2, 3]


def test_select_evidences_rejects_non_positive_top_k() -> None:
    with pytest.raises(ValueError, match="top_k must be positive"):
        select_evidences([], min_score=0.5, top_k=0)


class _DummyDb:
    def execute(self, *_args, **_kwargs):
        return None

    def close(self) -> None:
        pass


class _ScoreByChunkIdReranker:
    def __init__(self, scores: list[float]) -> None:
        self._scores = scores
        self.seen_passages: list[str] = []

    def score(self, question: str, passages: list[str]) -> list[float]:
        self.seen_passages = list(passages)
        return self._scores[: len(passages)]


def test_rag_tool_reranks_all_candidates_before_select_evidences(monkeypatch) -> None:
    candidates = [
        _make_evidence(
            1,
            document_id=1,
            content="华东区退货政策条款第一部分。",
            score=0.5,
            rerank_score=None,
            paragraph_start=1,
            paragraph_end=1,
        ),
        _make_evidence(
            2,
            document_id=1,
            content="华东区退货政策条款第二部分。",
            score=0.4,
            rerank_score=None,
            paragraph_start=2,
            paragraph_end=2,
        ),
        _make_evidence(
            3,
            document_id=2,
            content="华北区退货政策说明。",
            score=0.3,
            rerank_score=None,
            paragraph_start=1,
            paragraph_end=1,
        ),
        _make_evidence(
            4,
            document_id=3,
            content="完全无关的食堂菜单。",
            score=0.2,
            rerank_score=None,
            paragraph_start=1,
            paragraph_end=1,
        ),
    ]
    reranker = _ScoreByChunkIdReranker([0.80, 0.92, 0.75, 0.10])
    settings = runtime_settings().model_copy(
        update={"rag_rerank_top_k": 2, "rag_rerank_min_score": 0.5}
    )

    monkeypatch.setattr(tool_module, "runtime_settings", lambda: settings)
    monkeypatch.setattr(tool_module, "SessionLocal", _DummyDb)
    monkeypatch.setattr(tool_module, "set_tenant_scope", lambda *_: None)
    monkeypatch.setattr(tool_module, "LocalEmbeddingProvider", lambda: None)
    monkeypatch.setattr(tool_module, "retrieve_evidence", lambda **_: candidates)
    monkeypatch.setattr(tool_module, "reserve_local_resource_call", lambda **_: None)
    monkeypatch.setattr(tool_module, "record_model_call", lambda *_a, **_k: None)

    output = RAGTool(reranker=reranker).execute(
        ToolInput(parameters={"question": "退货政策是什么？", "company_id": 1})
    )
    assert output.success
    assert len(reranker.seen_passages) == 4
    # Chunks 1 and 2 merge into one with chunk_id=2 (higher score), leaving room for chunk 3.
    assert [e["chunk_id"] for e in output.data["evidences"]] == [2, 3]
