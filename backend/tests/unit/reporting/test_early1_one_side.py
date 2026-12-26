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
    assert not report.complete and report.limitations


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
    assert not report.complete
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
    assert not report.complete
    assert "semantic_review_disabled" in {item.code for item in report.limitations}


_NO_RECORDS = {
    "status": "insufficient_evidence",
    "error_code": "no_matching_records",
}


@pytest.mark.parametrize(
    ("route", "knowledge", "documents"),
    [
        (
            "hybrid",
            {"status": "failed", "error_code": "knowledge_retrieval_failed"},
            "公司资料这次没有查成",
        ),
        (
            "hybrid",
            {
                "status": "insufficient_evidence",
                "error_code": "knowledge_confirmed_none",
                "attempts": {
                    "searched": {
                        "statement": "在已检索的《2024年纪要》中未找到能回答该问题的内容。"
                    }
                },
            },
            "在已检索的《2024年纪要》中未找到",
        ),
        (
            "hybrid",
            {"status": "insufficient_evidence", "evidences": []},
            "公司资料方面没有取得可引用的依据",
        ),
        ("data_only", {}, None),
        ("data_only", {"status": "not_run"}, None),
    ],
    ids=["failed", "confirmed-none", "insufficient", "data-only", "not-run"],
)
def test_no_records_is_said_as_such(route, knowledge, documents):
    # Issue #253: the query ran and found nothing; no metric or source is missing.
    result = ReviewerAgent().run(
        AgentInput(
            question="华南区退货为什么增加？",
            user_id=7,
            context={
                "plan": {"route": route},
                "data_result": _NO_RECORDS,
                "knowledge_result": knowledge,
            },
        )
    )
    answer = result.answer or ""
    assert "没有找到匹配的记录" in answer
    assert "请补充" not in answer
    assert documents in answer if documents else "公司资料" not in answer
    metadata = result.evidence[0]
    assert metadata["review_status"] == "partial"
    assert metadata["answer_validation"]["numbers_valid"]
    report = metadata["report"]
    assert "没有找到匹配的记录" in report["executive_summary"]
    assert "2024年纪要" not in report["executive_summary"]


def test_a_missing_metric_still_asks_for_one():
    result = ReviewerAgent().run(
        AgentInput(
            question="本月广告点击率是多少？",
            user_id=7,
            context={
                "plan": {"route": "hybrid"},
                "data_result": {
                    "status": "insufficient_evidence",
                    "error_code": "insufficient_schema",
                },
                "knowledge_result": {"status": "failed"},
            },
        )
    )
    assert "请补充所需指标或数据源" in (result.answer or "")
    assert "没有找到匹配的记录" not in (result.answer or "")
