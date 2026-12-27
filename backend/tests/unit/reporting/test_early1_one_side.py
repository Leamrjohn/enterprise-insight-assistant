"""提前-1: when the document side fails review, the confirmed data still answers."""

from typing import Any

import pytest
from app.core.exceptions import RetryableModelError
from app.modules.analysis.agent_protocol import AgentInput
from app.modules.reporting.composer import NO_MATCHING_RECORDS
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
    if reviewer is _partial:
        # N4: _hybrid_knowledge_result has no support_checked, so partial keeps dropping it.
        assert not report.document_findings and not report.document_citations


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


def _unsupported():
    return _FixedEvidenceReviewer(
        EvidenceSemanticReview(
            verdict="unsupported",
            reason="资料没有回答该问题。",
            supported_document_chunk_ids=[42],
        )
    )


def _supported():
    return _FixedEvidenceReviewer(
        EvidenceSemanticReview(
            verdict="supported",
            reason="资料支持。",
            supported_document_chunk_ids=[42],
        )
    )


def _review_no_records(reviewer, *, data=_NO_RECORDS, citations_ok=True, **plan):
    result = ReviewerAgent(
        semantic_reviewer=reviewer() if reviewer else None,
        citation_validator=lambda *a, **k: (citations_ok, [] if citations_ok else [42]),
    ).run(
        AgentInput(
            question="华南区退货为什么增加？",
            user_id=7,
            context={
                "semantic_review_enabled": reviewer is not None,
                "plan": {"route": "hybrid", **plan},
                "data_result": data,
                "knowledge_result": _hybrid_knowledge_result(),
            },
        )
    )
    report = FinalAnalysisReport.model_validate(result.evidence[0]["report"])
    return result.answer or "", report, result.evidence[0]


_DOCUMENT_QUESTION = {"intent": {"kind": "document_question"}}


@pytest.mark.parametrize(
    ("reviewer", "options", "documents"),
    [
        (_DownReviewer, {}, "现有资料未通过问题相关性复核"),
        (_unsupported, {}, "现有资料未通过问题相关性复核"),
        (_unsupported, _DOCUMENT_QUESTION, "现有资料不足以支持回答该问题"),
        (_supported, {"citations_ok": False}, "现有资料未通过证据校验"),
    ],
    ids=["review-failed", "unsupported", "unsupported-document", "bad-citation"],
)
def test_no_records_is_said_when_the_documents_are_dropped(
    reviewer, options, documents
):
    # Issue #355: the report is then a "confirmed none", so its summary says so too.
    answer, report, metadata = _review_no_records(reviewer, **options)
    assert answer.startswith(f"{NO_MATCHING_RECORDS}\n{documents}")
    assert "指标" not in answer
    assert "尚未续约" not in answer
    assert report.executive_summary == NO_MATCHING_RECORDS
    assert not report.document_findings and not report.complete
    assert metadata["review_status"] == "partial"
    if not options.get("citations_ok", True):
        # The added sentence never hides a failed check.
        assert metadata["answer_validation"]["citations_valid"] is False


@pytest.mark.parametrize(
    "reviewer", [None, _supported, _partial], ids=["off", "supported", "partial"]
)
def test_no_records_is_said_before_the_documents(reviewer):
    answer, report, metadata = _review_no_records(reviewer)
    assert answer.startswith(
        f"{NO_MATCHING_RECORDS}\n文档线索（尚未由当前经营数据验证）"
    )
    assert "尚未续约" in answer and "[引用:42]" in answer
    assert report.executive_summary != NO_MATCHING_RECORDS
    assert report.document_findings and not report.complete
    assert metadata["answer_validation"]["citations_valid"]


@pytest.mark.parametrize(
    ("statuses", "plan", "said"),
    [
        (["no_matching_records"], {}, True),
        (["no_matching_records", "supported"], {}, False),
        (
            ["no_matching_records"],
            {"action_loop_incomplete_reason": "exhausted"},
            False,
        ),
    ],
    ids=["all-empty", "one-has-rows", "cut-short"],
)
def test_the_loops_empty_results_beside_documents(statuses, plan, said):
    # The action loop keeps "ready" when documents came along (#272).
    evidence = [
        {
            "purpose": "退货",
            "sql": "SELECT 1",
            "columns": ["退货数"],
            "rows": [[None if status == "no_matching_records" else 5]],
            "result_assessment": {"status": status},
        }
        for status in statuses
    ]
    answer, _, _ = _review_no_records(
        None, data={"status": "ready", "evidence": evidence}, **plan
    )
    assert "尚未续约" in answer
    assert answer.startswith(NO_MATCHING_RECORDS) is said
    assert answer.count(NO_MATCHING_RECORDS) == said


@pytest.mark.parametrize(
    ("data", "plan"),
    [
        ({"status": "failed", "error_code": "business_db_execution_failed"}, {}),
        (_NO_RECORDS, {"action_loop_incomplete_reason": "exhausted"}),
    ],
    ids=["failed", "cut-short"],
)
def test_unfinished_data_is_never_called_no_records(data, plan):
    answer, _, _ = _review_no_records(None, data=data, **plan)
    assert "尚未续约" in answer
    assert NO_MATCHING_RECORDS not in answer
