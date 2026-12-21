"""A1 (#1987): a contradicted cause drops only the sentences the review marks."""

import pytest
from app.modules.reporting.composer import apply_reviewed_hypothesis
from app.modules.reporting.schemas import FinalAnalysisReport
from app.modules.reporting.semantic_review import EvidenceSemanticReview

ANSWER = "华东工厂已停产。合同约定续约一年。"


def _report():
    return FinalAnalysisReport.model_validate(
        {
            "status": "completed",
            "executive_summary": "x",
            "confirmed_facts": [
                {
                    "fact_id": "fact-1",
                    "statement": "销售额为 100。",
                    "data_evidence_ids": ["data-1"],
                }
            ],
            "data_evidence": [
                {
                    "evidence_id": "data-1",
                    "purpose": "销售额",
                    "columns": ["v"],
                    "rows": [[100]],
                }
            ],
            "document_findings": [
                {
                    "finding_id": "document-finding-1",
                    "statement": ANSWER,
                    "citation_chunk_ids": [42],
                }
            ],
            "document_citations": [
                {"chunk_id": 42, "document_id": 9, "excerpt": "合同约定续约一年。"}
            ],
        }
    )


def _apply(refs):
    review = EvidenceSemanticReview(
        verdict="supported",
        reason="r",
        hypothesis_verdict="contradicted",
        contradicted_answer_refs=refs,
    )
    return apply_reviewed_hypothesis(
        _report(), semantic_review=review, knowledge_answer=ANSWER
    )


def test_only_the_marked_sentence_is_dropped():
    report = _apply(["A1"])
    assert report.status == "partial"
    assert [f.statement for f in report.document_findings] == ["合同约定续约一年。"]
    assert report.document_citations
    assert "causal_hypothesis_contradicted" in {
        item.code for item in report.limitations
    }


@pytest.mark.parametrize("refs", [[], ["A9"], ["A1", "A2"]])
def test_no_unknown_or_all_marks_drop_the_whole_finding(refs):
    report = _apply(refs)
    assert report.document_findings == [] and report.document_citations == []


def test_the_reviewer_answer_keeps_the_uncontradicted_sentence():
    from app.modules.analysis.agent_protocol import AgentInput
    from app.modules.reporting.reviewer_agent import ReviewerAgent
    from tests.unit.reporting.test_p05_model_side import (
        _FixedEvidenceReviewer,
        _hybrid_data_result,
    )

    review = EvidenceSemanticReview(
        verdict="supported",
        reason="r",
        supported_document_chunk_ids=[42],
        hypothesis_verdict="contradicted",
        contradicted_answer_refs=["A1"],
    )
    result = ReviewerAgent(
        semantic_reviewer=_FixedEvidenceReviewer(review),
        citation_validator=lambda *a, **k: (True, []),
    ).run(
        AgentInput(
            question="华东区销售额为什么下降？",
            user_id=7,
            context={
                "semantic_review_enabled": True,
                "plan": {"route": "hybrid"},
                "data_result": _hybrid_data_result(),
                "knowledge_result": {
                    "status": "ready",
                    "answer": ANSWER,
                    "evidences": [
                        {
                            "chunk_id": 42,
                            "document_id": 9,
                            "content": ANSWER,
                            "score": 0.9,
                        }
                    ],
                },
            },
        )
    )
    assert "合同约定续约一年" in (result.answer or "")
    assert "已停产" not in (result.answer or "")
