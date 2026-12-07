"""P0.5 model-side contract tests: Planner output mode/depth & reviewed hypotheses."""

from __future__ import annotations

import json

from typing import Any, Literal

import pytest
from app.core.gateway.base import ModelGateway
from app.modules.analysis.agent_protocol import AgentInput
from app.modules.analysis.planner.planner_decision import PlannerDecision
from app.modules.reporting.composer import apply_reviewed_hypothesis, compose_report
from app.modules.reporting.reviewer_agent import ReviewerAgent
from app.modules.reporting.schemas import FinalAnalysisReport, Hypothesis
from app.modules.reporting.semantic_review import EvidenceSemanticReview
from app.modules.reporting.semantic_review_service import SemanticReviewService
from app.modules.runtime.context.engine import (
    ContextBudgetExceeded,
    ContextPolicy,
    SectionRule,
    build_context,
)
from pydantic import ValidationError


def _hybrid_data_result() -> dict:
    return {
        "status": "ready",
        "evidence": [
            {
                "sql": "SELECT revenue FROM monthly_sales",
                "purpose": "查询华东销售额",
                "columns": ["revenue"],
                "rows": [[1847604.72]],
            }
        ],
    }


def _hybrid_knowledge_result() -> dict:
    return {
        "status": "ready",
        "answer": "重点客户合同到期后尚未续约。",
        "evidences": [
            {
                "chunk_id": 42,
                "document_id": 9,
                "content": "重点客户合同到期后尚未续约。",
                "score": 0.93,
            }
        ],
    }


class _FixedEvidenceReviewer(SemanticReviewService):
    def __init__(self, review: EvidenceSemanticReview) -> None:
        self._review = review

    def review_evidence(self, **kwargs: Any) -> EvidenceSemanticReview:
        return self._review


class _BudgetExceededReviewer(SemanticReviewService):
    def __init__(self) -> None:
        pass

    def review_evidence(self, **kwargs: Any) -> EvidenceSemanticReview:
        build = build_context(
            ContextPolicy(
                node="review_evidence",
                version="test/1",
                budget_tokens=1,
                sections={"x": SectionRule(required=True)},
            ),
            {"x": "oversized text " * 20},
        )
        raise ContextBudgetExceeded(build)


class _FakePlanGateway(ModelGateway):
    def __init__(self, response: dict) -> None:
        self._response = response

    def chat(
        self,
        prompt: str,
        system_prompt: str | None = None,
        *,
        json_mode: bool = False,
    ) -> str:
        return json.dumps(self._response, ensure_ascii=False)

    def count_tokens(self, text: str) -> int:
        return len(text)


# ---------------------------------------------------------------------------
# PlannerDecision: requested_output_mode & analysis_depth
# ---------------------------------------------------------------------------


def test_planner_decision_defaults_match_legacy_nine_field_json() -> None:
    legacy_payload = {
        "action": "analyze",
        "route": "data_only",
        "reason": "查询华东区销售额。",
        "clarification_question": None,
        "response_message": None,
        "resolved_question": "华东区 2025 年 8 月销售额是多少？",
    }

    decision = PlannerDecision.model_validate(legacy_payload)

    assert decision.requested_output_mode == "auto"
    assert decision.analysis_depth == "point"


@pytest.mark.parametrize("mode", ["auto", "answer", "report"])
@pytest.mark.parametrize("depth", ["point", "diagnostic"])
def test_planner_decision_accepts_explicit_output_mode_and_depth_for_analyze(
    mode: str, depth: str
) -> None:
    decision = PlannerDecision.model_validate(
        {
            "action": "analyze",
            "route": "hybrid",
            "reason": "需要经营专题复盘。",
            "clarification_question": None,
            "response_message": None,
            "resolved_question": "请输出华东区 Q3 经营复盘报告。",
            "requested_output_mode": mode,
            "analysis_depth": depth,
        }
    )

    assert decision.requested_output_mode == mode
    assert decision.analysis_depth == depth


def test_planner_decision_rejects_diagnostic_depth_for_non_analyze() -> None:
    with pytest.raises(ValidationError):
        PlannerDecision.model_validate(
            {
                "action": "direct_response",
                "route": None,
                "reason": "直接打招呼。",
                "clarification_question": None,
                "response_message": "你好！",
                "resolved_question": None,
                "analysis_depth": "diagnostic",
            }
        )

    refused = PlannerDecision.model_validate(
        {
            "action": "refuse",
            "route": None,
            "reason": "越权查询。",
            "clarification_question": None,
            "response_message": "无法跨公司查询。",
            "resolved_question": None,
            "requested_output_mode": "report",
        }
    )
    assert refused.requested_output_mode == "report"
    assert refused.analysis_depth == "point"


def test_review_plan_preserves_requested_output_mode_and_depth_when_rewrite_omits_them() -> (
    None
):
    gateway = _FakePlanGateway(
        {
            "action": "analyze",
            "route": "hybrid",
            "reason": "补充时间和区域后执行复盘。",
            "clarification_question": None,
            "response_message": None,
            "resolved_question": "请输出华东区 2025 年 Q3 经营复盘报告。",
        }
    )
    proposed_plan = {
        "action": "analyze",
        "route": "hybrid",
        "reason": "经营复盘请求。",
        "clarification_question": None,
        "response_message": None,
        "resolved_question": "华东区 Q3 经营复盘报告",
        "requested_output_mode": "report",
        "analysis_depth": "diagnostic",
    }

    reviewed = SemanticReviewService(gateway=gateway).review_plan(
        question="给我出份华东区 Q3 经营复盘报告",
        proposed_plan=proposed_plan,
        catalog=None,
    )

    assert reviewed.requested_output_mode == "report"
    assert reviewed.analysis_depth == "diagnostic"


# ---------------------------------------------------------------------------
# EvidenceSemanticReview & Hypothesis schema backward compatibility
# ---------------------------------------------------------------------------


def test_evidence_semantic_review_defaults_preserve_legacy_json() -> None:
    review = EvidenceSemanticReview.model_validate(
        {
            "verdict": "supported",
            "reason": "证据支持结论。",
        }
    )

    assert review.hypothesis_verdict == "none"
    assert review.hypothesis_support_level == "low"


def test_hypothesis_verdict_is_optional_for_legacy_reports() -> None:
    legacy_hypothesis = Hypothesis.model_validate(
        {
            "hypothesis_id": "hypothesis-1",
            "statement": "可能原因（未证实）：客户暂停采购。",
            "related_fact_ids": ["fact-1"],
            "citation_chunk_ids": [42],
            "support_level": "low",
        }
    )

    assert legacy_hypothesis.verdict is None


# ---------------------------------------------------------------------------
# Composer & ReviewerAgent: semantic-review-gated causal hypotheses
# ---------------------------------------------------------------------------


def test_reviewer_attaches_supported_hypothesis_with_code_bound_ids_and_label() -> None:
    review = EvidenceSemanticReview(
        verdict="supported",
        reason="销售下降数据与合同到期资料互相印证。",
        hypothesis_verdict="supported",
        hypothesis_support_level="high",
    )
    agent = ReviewerAgent(
        semantic_reviewer=_FixedEvidenceReviewer(review),
        citation_validator=lambda *args, **kwargs: (True, []),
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

    report = FinalAnalysisReport.model_validate(result.evidence[0]["report"])
    assert report.status == "completed"
    assert report.recommendations == []
    assert len(report.hypotheses) == 1
    hypothesis = report.hypotheses[0]
    assert hypothesis.verdict == "supported"
    assert hypothesis.support_level == "high"
    assert hypothesis.related_fact_ids == ["fact-1"]
    assert hypothesis.citation_chunk_ids == [42]
    assert "可能原因（待核验，支持度：高）：重点客户合同到期后尚未续约。" in (
        result.answer or ""
    )
    assert "[引用:42]" in (result.answer or "")


def test_reviewer_attaches_weak_hypothesis_with_medium_support_label() -> None:
    review = EvidenceSemanticReview(
        verdict="supported",
        reason="文档时间接近但未覆盖全部区域。",
        hypothesis_verdict="weak",
        hypothesis_support_level="medium",
    )
    agent = ReviewerAgent(
        semantic_reviewer=_FixedEvidenceReviewer(review),
        citation_validator=lambda *args, **kwargs: (True, []),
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

    report = FinalAnalysisReport.model_validate(result.evidence[0]["report"])
    assert len(report.hypotheses) == 1
    assert report.hypotheses[0].verdict == "weak"
    assert report.hypotheses[0].support_level == "medium"
    assert "可能原因（待核验，支持度：中）：" in (result.answer or "")


@pytest.mark.parametrize("overall_verdict", ["supported", "partial"])
def test_reviewer_drops_contradicted_hypothesis_and_preserves_data_facts(
    overall_verdict: Literal["supported", "partial"],
) -> None:
    review = EvidenceSemanticReview(
        verdict=overall_verdict,
        reason="文档声称华东停产，但已确认数据仍有大额交付。",
        limitations=["文档原因与数据方向冲突。"],
        hypothesis_verdict="contradicted",
        hypothesis_support_level="low",
    )
    agent = ReviewerAgent(
        semantic_reviewer=_FixedEvidenceReviewer(review),
        citation_validator=lambda *args, **kwargs: (True, []),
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

    metadata = result.evidence[0]
    report = FinalAnalysisReport.model_validate(metadata["report"])
    assert metadata["review_status"] == "partial"
    assert report.status == "partial"
    assert report.confirmed_facts
    assert report.hypotheses == []
    assert report.document_findings == []
    assert report.document_citations == []
    assert any(
        item.code == "causal_hypothesis_contradicted" for item in report.limitations
    )
    assert "1847604.72" in (result.answer or "")
    assert "重点客户合同到期后尚未续约" not in (result.answer or "")
    assert "存在冲突" in (result.answer or "")


def test_reviewer_produces_no_hypothesis_when_semantic_review_disabled() -> None:
    agent = ReviewerAgent(citation_validator=lambda *args, **kwargs: (True, []))

    result = agent.run(
        AgentInput(
            question="华东区销售额为什么下降？",
            user_id=7,
            context={
                "semantic_review_enabled": False,
                "plan": {"route": "hybrid"},
                "data_result": _hybrid_data_result(),
                "knowledge_result": _hybrid_knowledge_result(),
            },
        )
    )

    report = FinalAnalysisReport.model_validate(result.evidence[0]["report"])
    assert report.status == "completed"
    assert report.hypotheses == []
    assert report.recommendations == []
    assert "可能原因（待核验" not in (result.answer or "")


def test_reviewer_produces_no_hypothesis_when_semantic_review_hits_context_budget() -> (
    None
):
    agent = ReviewerAgent(
        semantic_reviewer=_BudgetExceededReviewer(),
        citation_validator=lambda *args, **kwargs: (True, []),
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

    report = FinalAnalysisReport.model_validate(result.evidence[0]["report"])
    assert report.hypotheses == []
    assert "证据语义复核未完成" in (result.evidence[0]["semantic_review_error"] or "")


def test_pure_data_only_with_hypothesis_verdict_none_stays_completed() -> None:
    review = EvidenceSemanticReview(
        verdict="supported",
        reason="查询覆盖销售额指标。",
        hypothesis_verdict="none",
        hypothesis_support_level="low",
    )
    agent = ReviewerAgent(
        semantic_reviewer=_FixedEvidenceReviewer(review),
        citation_validator=lambda *args, **kwargs: (True, []),
    )

    result = agent.run(
        AgentInput(
            question="华东区销售额是多少？",
            user_id=7,
            context={
                "semantic_review_enabled": True,
                "plan": {"route": "data_only"},
                "data_result": _hybrid_data_result(),
            },
        )
    )

    report = FinalAnalysisReport.model_validate(result.evidence[0]["report"])
    assert report.status == "completed"
    assert report.hypotheses == []
    assert report.recommendations == []


def test_apply_reviewed_hypothesis_noop_without_semantic_review() -> None:
    base = compose_report(
        route="hybrid",
        data_result=_hybrid_data_result(),
        knowledge_result=_hybrid_knowledge_result(),
    )

    updated = apply_reviewed_hypothesis(
        base,
        semantic_review=None,
        knowledge_answer="重点客户合同到期后尚未续约。",
    )

    assert updated == base
    assert updated.hypotheses == []


@pytest.mark.parametrize("mode", ["sentence_ref", "text"])
def test_evidence_review_prompt_includes_hypothesis_contract(
    mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.settings import get_settings

    monkeypatch.setattr(get_settings(), "review_qualification_mode", mode)
    captured: list[str] = []

    class _CapturingGateway(ModelGateway):
        def chat(
            self,
            prompt: str,
            system_prompt: str | None = None,
            *,
            json_mode: bool = False,
        ) -> str:
            captured.append(system_prompt or "")
            return json.dumps(
                {
                    "verdict": "supported",
                    "reason": "证据互相印证。",
                    "hypothesis_verdict": "supported",
                    "hypothesis_support_level": "medium",
                },
                ensure_ascii=False,
            )

        def count_tokens(self, text: str) -> int:
            return len(text)

    review = SemanticReviewService(gateway=_CapturingGateway()).review_evidence(
        question="华东区销售额为什么下降？",
        plan={"route": "hybrid"},
        data_result=_hybrid_data_result(),
        knowledge_result=_hybrid_knowledge_result(),
        report={"status": "completed"},
    )

    assert review.hypothesis_verdict == "supported"
    assert review.hypothesis_support_level == "medium"
    assert '"hypothesis_verdict"' in captured[0]
    assert '"hypothesis_support_level"' in captured[0]
