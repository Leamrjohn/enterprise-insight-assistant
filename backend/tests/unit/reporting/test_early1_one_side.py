"""提前-1: when the document side fails review, the confirmed data still answers."""

from typing import Any

import pytest
from app.core.exceptions import RetryableModelError
from app.modules.analysis.agent_protocol import AgentInput
from app.modules.reporting.reviewer_agent import ReviewerAgent
from app.modules.reporting.schemas import FinalAnalysisReport
from app.modules.reporting.semantic_review import EvidenceSemanticReview
from app.modules.reporting.semantic_review_service import SemanticReviewService
from tests.unit.reporting.test_p05_model_side import (
    _BudgetExceededReviewer,
    _FixedEvidenceReviewer,
    _hybrid_data_result,
    _hybrid_knowledge_result,
)


class _DownReviewer(SemanticReviewService):
    def __init__(self) -> None:
        pass

    def review_evidence(self, **kwargs: Any) -> EvidenceSemanticReview:
        raise RetryableModelError("timeout")


def _partial():
    return _FixedEvidenceReviewer(
        EvidenceSemanticReview(
            verdict="partial",
            reason="资料只支持一部分。",
            limitations=["资料只覆盖部分客户。"],
            supported_document_chunk_ids=[42],
        )
    )


@pytest.mark.parametrize(
    "reviewer",
    [_partial, _DownReviewer, _BudgetExceededReviewer],
    ids=["review-partial", "review-failed", "review-too-long"],
)
def test_the_data_side_still_answers(reviewer):
    agent = ReviewerAgent(
        semantic_reviewer=reviewer(),
        citation_validator=lambda *a, **k: (True, []),
    )
    result = agent.run(
        AgentInput(
            question="华东区销售额为什么下降？",
            user_id=7,
            context={
                "semantic_review_enabled": True,
                "plan": {"route": "hybrid"},
                "data_result": _hybrid_data_result(),
                "knowledge_result": _hybrid_knowledge_result(),
            },
        )
    )
    assert "1847604.72" in (result.answer or "")
    report = FinalAnalysisReport.model_validate(result.evidence[0]["report"])
    assert report.confirmed_facts
    assert report.status == "partial" and report.limitations


def test_a_document_question_is_answered_as_partial_when_review_is_off():
    # B1 (#1987): answered, never completed, and says it was not reviewed.
    agent = ReviewerAgent(citation_validator=lambda *a, **k: (True, []))
    result = agent.run(
        AgentInput(
            question="合同续约条款是什么？",
            user_id=7,
            context={
                "semantic_review_enabled": False,
                "plan": {
                    "route": "knowledge_only",
                    "intent": {"kind": "document_question"},
                },
                "data_result": {"status": "not_run"},
                "knowledge_result": _hybrid_knowledge_result(),
            },
        )
    )
    assert "尚未续约" in (result.answer or "")
    report = FinalAnalysisReport.model_validate(result.evidence[0]["report"])
    assert report.status == "partial"
    assert "semantic_review_disabled" in {item.code for item in report.limitations}


def test_a_documents_only_answer_of_another_intent_is_partial_when_review_is_off():
    # antigravity #2002: knowledge_only without the document_question intent.
    agent = ReviewerAgent(citation_validator=lambda *a, **k: (True, []))
    result = agent.run(
        AgentInput(
            question="公司的续约制度是怎样规定的？",
            user_id=7,
            context={
                "semantic_review_enabled": False,
                "plan": {"route": "knowledge_only", "intent": {"kind": "policy"}},
                "data_result": {"status": "not_run"},
                "knowledge_result": _hybrid_knowledge_result(),
            },
        )
    )
    report = FinalAnalysisReport.model_validate(result.evidence[0]["report"])
    assert report.status == "partial"
    assert "semantic_review_disabled" in {item.code for item in report.limitations}
