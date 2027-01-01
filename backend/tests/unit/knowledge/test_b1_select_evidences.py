"""Unit tests for B1 retrieval evidence selection, intra-doc dedup, and RAGTool wiring."""

from __future__ import annotations

import pytest
from app.core.config.snapshot import runtime_settings
from app.modules.analysis.tool_protocol import ToolInput
from app.modules.knowledge import tool as tool_module
from app.modules.knowledge.rag.engine import (
    EvidenceRef,
    deduplicate_evidences,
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


def test_two_documents_differing_by_one_number_or_region_are_both_kept() -> None:
    east_30 = _make_evidence(
        1,
        document_id=1,
        content="华东区大客户合同付款账期标准统一执行30天，逾期超过规定天数需经财务总监书面审批并暂停常规发货。",
        rerank_score=0.92,
        version_number=1,
    )
    south_15 = _make_evidence(
        2,
        document_id=2,
        content="华南区大客户合同付款账期标准统一执行15天，逾期超过规定天数需经财务总监书面审批并暂停常规发货。",
        rerank_score=0.88,
        version_number=1,
    )
    same_text_other_doc = _make_evidence(
        3,
        document_id=3,
        content="华东区大客户合同付款账期标准统一执行30天，逾期超过规定天数需经财务总监书面审批并暂停常规发货。",
        rerank_score=0.85,
        version_number=1,
    )
    other_version_15 = _make_evidence(
        4,
        document_id=1,
        content="华东区大客户合同付款账期标准统一执行15天，逾期超过规定天数需经财务总监书面审批并暂停常规发货。",
        rerank_score=0.80,
        version_number=2,
    )

    result = deduplicate_evidences(
        [east_30, south_15, same_text_other_doc, other_version_15]
    )
    assert [e.chunk_id for e in result] == [1, 2, 3, 4]


def test_same_doc_chunks_differing_by_one_number_are_both_kept() -> None:
    chunk_a = _make_evidence(
        10,
        document_id=1,
        content="标准渠道客户返利比例在年度销售额达标后按照30%执行，按季度核对后统一结算入账。",
        rerank_score=0.91,
    )
    chunk_b = _make_evidence(
        11,
        document_id=1,
        content="标准渠道客户返利比例在年度销售额达标后按照15%执行，按季度核对后统一结算入账。",
        rerank_score=0.84,
    )

    result = deduplicate_evidences([chunk_a, chunk_b])
    assert [e.chunk_id for e in result] == [10, 11]


def test_same_doc_identical_or_contained_chunk_drops_lower_scoring_duplicate() -> None:
    full = _make_evidence(
        100,
        document_id=1,
        content="公司差旅报销标准规定一线城市住宿上限为每晚600元，二线城市每晚450元。",
        rerank_score=0.93,
    )
    punct_dup = _make_evidence(
        101,
        document_id=1,
        content="公司差旅报销标准规定：一线城市住宿上限为每晚600元，二线城市每晚450元！",
        rerank_score=0.70,
    )
    subset = _make_evidence(
        102,
        document_id=1,
        content="一线城市住宿上限为每晚600元",
        rerank_score=0.61,
    )

    result = deduplicate_evidences([subset, punct_dup, full])
    assert [e.chunk_id for e in result] == [100]


def test_adjacent_chunks_in_same_doc_keep_separate_chunk_ids_and_metadata() -> None:
    p1 = _make_evidence(
        10,
        document_id=1,
        content="华东区上半年重点推进大客户续约计划。",
        rerank_score=0.72,
        page_number=1,
        paragraph_start=1,
        paragraph_end=2,
    )
    p2 = _make_evidence(
        11,
        document_id=1,
        content="下半年将续约折扣上限调整为8%。",
        rerank_score=0.95,
        page_number=2,
        paragraph_start=3,
        paragraph_end=4,
    )

    result = deduplicate_evidences([p1, p2])
    assert [e.chunk_id for e in result] == [11, 10]
    assert result[0].page_number == 2
    assert result[1].page_number == 1


def test_select_evidences_does_not_admit_low_score_chunks_when_top_k_grows() -> None:
    candidates = [
        _make_evidence(1, document_id=1, rerank_score=0.91),
        _make_evidence(2, document_id=2, rerank_score=0.62),
        _make_evidence(3, document_id=3, rerank_score=0.49),
        _make_evidence(4, document_id=4, rerank_score=0.12),
    ]

    selected = select_evidences(candidates, min_score=0.5, top_k=8)
    assert [e.chunk_id for e in selected] == [1, 2]


def test_select_evidences_degraded_preserves_input_order_even_with_reversed_scores() -> (
    None
):
    candidates = [
        _make_evidence(1, document_id=1, score=0.2, rerank_score=None),
        _make_evidence(2, document_id=2, score=7.5, rerank_score=None),
        _make_evidence(3, document_id=3, score=0.1, rerank_score=None),
        _make_evidence(4, document_id=4, score=9.0, rerank_score=None),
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
            content="华东区退货政策条款完整说明内容。",
            score=0.5,
            rerank_score=None,
            paragraph_start=1,
            paragraph_end=1,
        ),
        _make_evidence(
            2,
            document_id=1,
            content="华东区退货政策条款完整说明内容！",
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
    # Chunk 1 is deduplicated against higher-scoring identical chunk 2, leaving room for chunk 3.
    assert [e["chunk_id"] for e in output.data["evidences"]] == [2, 3]


@pytest.mark.parametrize(
    "first, second",
    [
        ("营收同比增长1.5%，主要来自华东。", "营收同比增长15%，主要来自华东。"),
        ("利润率-3%，低于目标。", "利润率3%，低于目标。"),
        ("| 华东 | 1 | 23 |", "| 华东 | 12 | 3 |"),
        ("生效日期2024-01-05", "生效日期20240105"),
    ],
)
def test_494_chunks_differing_only_by_punctuation_in_a_figure_are_both_kept(
    first: str, second: str
) -> None:
    chunks = [
        _make_evidence(1, document_id=1, content=first, rerank_score=0.9),
        _make_evidence(2, document_id=1, content=second, rerank_score=0.8),
    ]
    assert [e.chunk_id for e in deduplicate_evidences(chunks)] == [1, 2]


def test_494_a_chunk_is_not_contained_in_a_longer_number() -> None:
    chunks = [
        _make_evidence(1, document_id=1, content="华东门店12家", rerank_score=0.9),
        _make_evidence(2, document_id=1, content="华东门店1", rerank_score=0.8),
    ]
    assert [e.chunk_id for e in deduplicate_evidences(chunks)] == [1, 2]
