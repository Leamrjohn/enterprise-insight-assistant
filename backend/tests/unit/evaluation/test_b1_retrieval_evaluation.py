"""Unit tests for B1 retrieval evaluation alignment and behavior gate compatibility."""

from __future__ import annotations

from app.core.config.snapshot import runtime_settings
from app.modules.analysis.tool_protocol import ToolInput
from app.modules.evaluation.retrieval import (
    RankedRetrievalCase,
    evaluate_ranked_retrieval,
)
from app.modules.knowledge import tool as tool_module
from app.modules.knowledge.rag.engine import EvidenceRef
from app.modules.knowledge.tool import RAGTool
from scripts.evaluation.check_behavior_gate import retrieval_counts
from scripts.evaluation.run_retrieval_evaluation import (
    evaluate_multi_doc_prompt_hits,
    select_prompt_evidences,
)


class _DummyDb:
    def execute(self, *_args, **_kwargs):
        return None

    def close(self) -> None:
        pass


class _FixedReranker:
    def __init__(self, scores: list[float]) -> None:
        self._scores = scores

    def score(self, question: str, passages: list[str]) -> list[float]:
        return self._scores[: len(passages)]


def test_eval_in_prompt_matches_rag_tool_output(monkeypatch) -> None:
    question = "请对比华东和华北的促销审批要求。"
    raw_candidates = [
        EvidenceRef(
            chunk_id=10,
            document_id=1,
            content="华东区促销折扣超过5%需区域总监审批。",
            score=0.6,
            page_number=1,
            paragraph_start=1,
            paragraph_end=1,
            version_number=1,
        ),
        EvidenceRef(
            chunk_id=11,
            document_id=1,
            content="华东区促销折扣超过10%需财务复核。",
            score=0.55,
            page_number=1,
            paragraph_start=2,
            paragraph_end=2,
            version_number=1,
        ),
        EvidenceRef(
            chunk_id=20,
            document_id=2,
            content="华北区促销折扣超过8%需大区经理审批。",
            score=0.5,
            page_number=1,
            paragraph_start=1,
            paragraph_end=1,
            version_number=1,
        ),
        EvidenceRef(
            chunk_id=30,
            document_id=3,
            content="无关的行政通知内容。",
            score=0.4,
            page_number=1,
            paragraph_start=1,
            paragraph_end=1,
            version_number=1,
        ),
    ]
    scores = [0.82, 0.91, 0.78, 0.12]
    settings = runtime_settings().model_copy(
        update={"rag_rerank_top_k": 6, "rag_rerank_min_score": 0.5}
    )

    monkeypatch.setattr(tool_module, "runtime_settings", lambda: settings)
    monkeypatch.setattr(tool_module, "SessionLocal", _DummyDb)
    monkeypatch.setattr(tool_module, "set_tenant_scope", lambda *_: None)
    monkeypatch.setattr(tool_module, "LocalEmbeddingProvider", lambda: None)
    monkeypatch.setattr(tool_module, "retrieve_evidence", lambda **_: raw_candidates)
    monkeypatch.setattr(tool_module, "reserve_local_resource_call", lambda **_: None)
    monkeypatch.setattr(tool_module, "record_model_call", lambda *_a, **_k: None)

    tool_output = RAGTool(reranker=_FixedReranker(scores)).execute(
        ToolInput(parameters={"question": question, "company_id": 1})
    )
    assert tool_output.success
    tool_pairs = [(e["chunk_id"], e["content"]) for e in tool_output.data["evidences"]]

    reranked = [
        EvidenceRef(
            chunk_id=e.chunk_id,
            document_id=e.document_id,
            content=e.content,
            score=e.score,
            rerank_score=s,
            page_number=e.page_number,
            paragraph_start=e.paragraph_start,
            paragraph_end=e.paragraph_end,
            version_number=e.version_number,
        )
        for e, s in zip(raw_candidates, scores, strict=True)
    ]
    reranked.sort(key=lambda e: e.rerank_score or 0.0, reverse=True)
    eval_evidences = select_prompt_evidences(
        question,
        reranked,
        rerank_enabled=True,
        min_rerank_score=0.5,
        final_k=6,
    )
    eval_pairs = [(e.chunk_id, e.content) for e in eval_evidences]
    assert eval_pairs == tool_pairs


def test_behavior_gate_reads_legacy_metrics_with_candidate_25_and_final_6() -> None:
    candidate_k = 25
    final_k = 6
    case = RankedRetrievalCase(
        case_id="c1",
        split="development",
        relevant_document_ids=frozenset({1}),
        ranked_document_ids=[1, 2, 3, 4, 5, 6],
    )
    report = {
        "policies": [
            {
                "policy_id": "passage_jieba_rrf_rerank_v1",
                "candidates": evaluate_ranked_retrieval(
                    [case], ks=tuple(sorted({1, 3, 5, 10, candidate_k}))
                ),
                "final": evaluate_ranked_retrieval(
                    [case], ks=tuple(sorted({1, 3, final_k}))
                ),
                "answer_in_prompt": {"cases": 1, "rate": 1.0},
                "context_over_budget": 0,
                "version_traps": {
                    "overall": {
                        "right_version_first": 12,
                        "wrong_version_above_right": 0,
                    }
                },
            }
        ]
    }
    counts = retrieval_counts(report)
    assert counts["final.hit_at_1"] == 1
    assert counts["final.hit_at_3"] == 1
    assert counts["candidates.hit_at_10"] == 1
    assert counts["answer_in_prompt"] == 1
    assert counts["context_over_budget"] == 0
    assert counts["traps.right_version_first"] == 12
    assert counts["traps.wrong_version_above_right"] == 0


def test_evaluate_multi_doc_prompt_hits_counts_complete_doc_coverage_by_split() -> None:
    rows = [
        {
            "case_id": "m1",
            "split": "development",
            "required_doc_count": 3,
            "covered_doc_count": 3,
            "all_docs_in_prompt": True,
        },
        {
            "case_id": "m2",
            "split": "development",
            "required_doc_count": 4,
            "covered_doc_count": 2,
            "all_docs_in_prompt": False,
        },
        {
            "case_id": "m3",
            "split": "heldout",
            "required_doc_count": 2,
            "covered_doc_count": 2,
            "all_docs_in_prompt": True,
        },
    ]
    summary = evaluate_multi_doc_prompt_hits(rows)
    assert summary["cases"] == 3
    assert summary["all_docs_in_prompt"] == 2
    assert summary["by_split"]["development"]["cases"] == 2
    assert summary["by_split"]["development"]["all_docs_in_prompt"] == 1
    assert summary["by_split"]["heldout"]["cases"] == 1
    assert summary["by_split"]["heldout"]["all_docs_in_prompt"] == 1
