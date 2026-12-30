"""N4: mixed questions with data keep confirmed documents on partial reviews."""

from __future__ import annotations

import json
from typing import Any

import pytest
from app.core.exceptions import PermanentModelError, RetryableModelError
from app.core.gateway.base import ModelGateway
from app.modules.analysis.agent_protocol import AgentInput
from app.modules.reporting.reviewer_agent import ReviewerAgent
from app.modules.reporting.schemas import FinalAnalysisReport
from app.modules.reporting.semantic_review import EvidenceSemanticReview
from app.modules.reporting.semantic_review_service import SemanticReviewService
from app.modules.runtime.context.engine import (
    ContextBudgetExceeded,
    ContextPolicy,
    SectionRule,
    build_context,
)
from app.modules.workflow.lifecycle.publication import answer_result, decide_completion

_DEFAULT_PASSAGE = "重点客户合同到期后尚未续约。"


def _data_result(rows: list[list[Any]] | None = None) -> dict[str, Any]:
    return {
        "status": "ready",
        "evidence": [
            {
                "sql": "SELECT region, refund FROM monthly_refunds",
                "purpose": "查询区域退款金额",
                "columns": ["区域", "退款金额"],
                "rows": [["华东", 17336], ["华北", 100]] if rows is None else rows,
            }
        ],
    }


def _knowledge_result(
    answer: str = _DEFAULT_PASSAGE,
    evidences: list[dict[str, Any]] | None = None,
    *,
    support_checked: bool = True,
    error_code: str | None = None,
) -> dict[str, Any]:
    attempts: dict[str, Any] = {"support_checked": True} if support_checked else {}
    payload: dict[str, Any] = {
        "status": "ready",
        "answer": answer,
        "evidences": (
            [
                {
                    "chunk_id": 42,
                    "document_id": 9,
                    "content": answer,
                    "score": 0.93,
                }
            ]
            if evidences is None
            else evidences
        ),
        "attempts": attempts,
    }
    if error_code is not None:
        payload["error_code"] = error_code
    return payload


class _FixedReviewer(SemanticReviewService):
    def __init__(self, review: EvidenceSemanticReview) -> None:
        self._review = review

    def review_evidence(self, **kwargs: Any) -> EvidenceSemanticReview:
        return self._review


class _ErrorReviewer(SemanticReviewService):
    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    def review_evidence(self, **kwargs: Any) -> EvidenceSemanticReview:
        raise self._exc


def _run_hybrid(
    *,
    review: EvidenceSemanticReview | SemanticReviewService | None = None,
    data_result: dict[str, Any] | None = None,
    knowledge_result: dict[str, Any] | None = None,
    plan: dict[str, Any] | None = None,
    citation_validator: Any = None,
) -> tuple[Any, dict[str, Any], FinalAnalysisReport]:
    semantic_reviewer = (
        _FixedReviewer(review) if isinstance(review, EvidenceSemanticReview) else review
    )
    agent = ReviewerAgent(
        semantic_reviewer=semantic_reviewer,
        citation_validator=citation_validator or (lambda *a, **k: (True, [])),
    )
    result = agent.run(
        AgentInput(
            question="华东区退款为什么变化？",
            user_id=7,
            context={
                "semantic_review_enabled": semantic_reviewer is not None,
                "plan": plan or {"route": "hybrid", "intent": {"kind": "cause"}},
                "data_result": data_result
                if data_result is not None
                else _data_result(),
                "knowledge_result": (
                    knowledge_result
                    if knowledge_result is not None
                    else _knowledge_result()
                ),
            },
        )
    )
    metadata = result.evidence[0]
    report = FinalAnalysisReport.model_validate(metadata["report"])
    return result, metadata, report


@pytest.mark.parametrize("hypothesis_verdict", ["none", "weak"])
def test_hybrid_partial_with_all_chunks_supported_keeps_documents(
    hypothesis_verdict: str,
) -> None:
    review = EvidenceSemanticReview(
        verdict="partial",
        reason="资料仅覆盖重点客户情况，未覆盖全部客户。",
        limitations=["资料未覆盖中小客户。"],
        supported_document_chunk_ids=[42, 43],
        hypothesis_verdict=hypothesis_verdict,  # type: ignore[arg-type]
        hypothesis_support_level="medium",
    )
    evidences = [
        {"chunk_id": 42, "document_id": 9, "content": "重点客户合同到期后尚未续约。"},
        {"chunk_id": 43, "document_id": 10, "content": "华东区域按月结算。"},
    ]
    result, metadata, report = _run_hybrid(
        review=review,
        knowledge_result=_knowledge_result(evidences=evidences),
    )

    assert metadata["review_status"] == "partial"
    assert not report.complete
    assert report.hypotheses == []
    assert [item.chunk_id for item in report.document_citations] == [42, 43]
    assert report.document_findings
    assert "17336" in (result.answer or "")
    assert f"文档说明（尚未由当前经营数据验证）：{_DEFAULT_PASSAGE}" in (
        result.answer or ""
    )
    assert "[引用:42] [引用:43]" in (result.answer or "")
    assert "可能原因" not in (result.answer or "")
    assert (
        report.executive_summary
        == "已保留可确认的证据，但资料不足或执行受限，未作确定性归因。"
    )
    assert "资料仅覆盖重点客户情况，未覆盖全部客户。" in metadata["limitations"]
    assert "资料未覆盖中小客户。" in metadata["limitations"]

    decision = decide_completion(
        final_answer=result.answer,
        terminal_outcome="completed",
        review_status=metadata["review_status"],
        report=report,
        company_id=1,
        deterministic_validation={"status": "passed", "checks": {}},
    )
    assert decision.publication == "published_partial"
    assert answer_result(
        decision=decision,
        outcome="completed",
        report=report,
        data_result=_data_result(),
        knowledge_result=_knowledge_result(evidences=evidences),
    ) == {"kind": "partial_answer", "reason_code": "report_partial"}


def test_hybrid_partial_keeps_explicit_date_with_data_backed_figure() -> None:
    answer = "2025年5月退款17336元。"
    review = EvidenceSemanticReview(
        verdict="partial",
        reason="仅覆盖 5 月背景。",
        limitations=["缺少 6 月说明。"],
        supported_document_chunk_ids=[42],
        hypothesis_verdict="none",
    )
    result, metadata, report = _run_hybrid(
        review=review,
        knowledge_result=_knowledge_result(answer=answer),
    )

    assert metadata["review_status"] == "partial"
    assert report.document_findings
    assert [item.chunk_id for item in report.document_citations] == [42]
    assert f"文档说明（尚未由当前经营数据验证）：{answer}" in (result.answer or "")


@pytest.mark.parametrize("hypothesis_verdict", ["none", "weak"])
def test_hybrid_partial_drops_conflicting_document_figure(
    hypothesis_verdict: str,
) -> None:
    answer = "退款金额为 138,688 元。"
    review = EvidenceSemanticReview(
        verdict="partial",
        reason="文档退款金额与查询结果不一致。",
        limitations=["金额口径存在差异。"],
        supported_document_chunk_ids=[42],
        hypothesis_verdict=hypothesis_verdict,  # type: ignore[arg-type]
    )
    result, metadata, report = _run_hybrid(
        review=review,
        knowledge_result=_knowledge_result(answer=answer),
    )

    assert metadata["review_status"] == "partial"
    assert report.document_findings == []
    assert report.document_citations == []
    assert "138,688" not in (result.answer or "")
    assert "138688" not in str(report)
    assert "17336" in (result.answer or "")


@pytest.mark.parametrize(
    "answer",
    [
        "退款金额为2050元。",
        "本月退款2024元。",
        "退款RMB138688。",
        "华东退款金额为100元。",
    ],
)
def test_hybrid_partial_blocks_date_prefix_and_object_figure_bypasses(
    answer: str,
) -> None:
    review = EvidenceSemanticReview(
        verdict="partial",
        reason="文档仅覆盖部分事实。",
        limitations=["存在未确认细节。"],
        supported_document_chunk_ids=[42],
        hypothesis_verdict="none",
    )
    result, metadata, report = _run_hybrid(
        review=review,
        knowledge_result=_knowledge_result(answer=answer),
    )

    assert metadata["review_status"] == "partial"
    assert report.document_findings == []
    assert report.document_citations == []
    assert answer not in (result.answer or "")
    assert "17336" in (result.answer or "")


def test_hybrid_partial_drops_documents_when_query_returns_zero_rows() -> None:
    review = EvidenceSemanticReview(
        verdict="partial",
        reason="查无记录，仅返回文档。",
        limitations=["经营数据无匹配记录。"],
        supported_document_chunk_ids=[42],
        hypothesis_verdict="none",
    )
    result, metadata, report = _run_hybrid(
        review=review,
        data_result=_data_result(rows=[]),
        knowledge_result=_knowledge_result(),
    )

    assert metadata["review_status"] == "partial"
    assert report.confirmed_facts == []
    assert report.document_findings == []
    assert report.document_citations == []
    assert _DEFAULT_PASSAGE not in (result.answer or "")


def test_hybrid_partial_drops_documents_when_contradicted_answer_refs_present() -> None:
    review = EvidenceSemanticReview(
        verdict="partial",
        reason="第一句与数据冲突。",
        limitations=["文档原因待核实。"],
        supported_document_chunk_ids=[42],
        hypothesis_verdict="none",
        contradicted_answer_refs=["A1"],
    )
    result, metadata, report = _run_hybrid(review=review)

    assert metadata["review_status"] == "partial"
    assert report.document_findings == []
    assert report.document_citations == []
    assert _DEFAULT_PASSAGE not in (result.answer or "")


@pytest.mark.parametrize(
    ("support_checked", "error_code"),
    [
        (False, None),
        (False, "knowledge_support_unverified"),
    ],
)
def test_hybrid_partial_drops_documents_without_support_checked(
    support_checked: bool, error_code: str | None
) -> None:
    review = EvidenceSemanticReview(
        verdict="partial",
        reason="资料仅支持部分事实。",
        limitations=["部分内容待核实。"],
        supported_document_chunk_ids=[42],
        hypothesis_verdict="none",
    )
    result, metadata, report = _run_hybrid(
        review=review,
        knowledge_result=_knowledge_result(
            support_checked=support_checked,
            error_code=error_code,
        ),
    )

    assert metadata["review_status"] == "partial"
    assert report.document_findings == []
    assert report.document_citations == []
    assert _DEFAULT_PASSAGE not in (result.answer or "")


def test_hybrid_partial_blocks_inference_writer_hypotheses_and_directions() -> None:
    class _Gateway(ModelGateway):
        def __init__(self) -> None:
            self.calls: list[str] = []
            self._responses = [
                json.dumps(
                    {
                        "hypotheses": [
                            {
                                "ref": "H1",
                                "statement": "华东客户可能受未续约影响",
                                "reasoning": "重点客户合同到期后尚未续约",
                                "fact_ids": ["fact-1"],
                                "citation_chunk_ids": [42],
                            }
                        ],
                        "directions": [
                            {
                                "action": "核对大客户续约进度",
                                "rationale": "可能影响回款",
                                "method": "按客户统计续约情况",
                                "basis": ["H1"],
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
                json.dumps(
                    {
                        "verdict": "partial",
                        "reason": "只支持部分背景。",
                        "limitations": ["未覆盖全部区域。"],
                        "supported_document_chunk_ids": [42],
                        "hypothesis_verdict": "none",
                        "inference_reviews": [
                            {
                                "id": "inference-1",
                                "verdict": "supported",
                                "support_level": "high",
                            },
                            {
                                "id": "direction-1",
                                "verdict": "supported",
                                "support_level": "high",
                            },
                        ],
                    },
                    ensure_ascii=False,
                ),
            ]

        def chat(
            self,
            prompt: str,
            system_prompt: str | None = None,
            *,
            json_mode: bool = False,
        ) -> str:
            self.calls.append(prompt)
            return self._responses.pop(0)

        def count_tokens(self, text: str) -> int:
            return len(text)

    gateway = _Gateway()
    agent = ReviewerAgent(
        semantic_reviewer=SemanticReviewService(
            gateway=gateway, sleeper=lambda _: None
        ),
        citation_validator=lambda *a, **k: (True, []),
    )
    result = agent.run(
        AgentInput(
            question="华东区退款为什么变化？",
            user_id=7,
            context={
                "semantic_review_enabled": True,
                "inference_writer_enabled": True,
                "plan": {"route": "hybrid", "analysis_depth": "diagnostic"},
                "data_result": _data_result(),
                "knowledge_result": _knowledge_result(),
            },
        )
    )

    assert len(gateway.calls) == 2
    metadata = result.evidence[0]
    report = FinalAnalysisReport.model_validate(metadata["report"])
    assert metadata["review_status"] == "partial"
    assert report.hypotheses == []
    assert report.recommendations == []
    assert report.document_citations
    assert "可能原因" not in (result.answer or "")


@pytest.mark.parametrize(
    "review_kwargs",
    [
        {"supported_document_chunk_ids": [42]},
        {"supported_document_chunk_ids": []},
        {"supported_document_chunk_ids": [99]},
        {"supported_document_chunk_ids": [42, 43], "hypothesis_verdict": "supported"},
        {"verdict": "unsupported", "supported_document_chunk_ids": [42, 43]},
    ],
    ids=[
        "partial-chunks-subset",
        "empty-supported-chunks",
        "unknown-chunk-id",
        "partial-with-supported-hypothesis",
        "verdict-unsupported",
    ],
)
def test_hybrid_partial_other_boundaries_still_drop_documents(
    review_kwargs: dict[str, Any],
) -> None:
    evidences = [
        {"chunk_id": 42, "document_id": 9, "content": _DEFAULT_PASSAGE},
        {"chunk_id": 43, "document_id": 10, "content": "补充说明。"},
    ]
    review = EvidenceSemanticReview(
        verdict=review_kwargs.pop("verdict", "partial"),
        reason="限制说明。",
        limitations=["未覆盖全部事实。"],
        **review_kwargs,
    )
    _, metadata, report = _run_hybrid(
        review=review,
        knowledge_result=_knowledge_result(evidences=evidences),
    )

    assert metadata["review_status"] == "partial"
    assert report.document_findings == []
    assert report.document_citations == []


def test_hybrid_partial_with_contradicted_hypothesis_keeps_contradiction_branch() -> (
    None
):
    review = EvidenceSemanticReview(
        verdict="partial",
        reason="原因与数据矛盾。",
        limitations=["与数据不一致。"],
        supported_document_chunk_ids=[42],
        hypothesis_verdict="contradicted",
    )
    result, metadata, report = _run_hybrid(review=review)

    assert metadata["review_status"] == "partial"
    assert report.document_findings == []
    assert "causal_hypothesis_contradicted" in {
        item.code for item in report.limitations
    }
    assert "存在冲突" in (result.answer or "")


def test_hybrid_errors_and_budget_exceeded_keep_existing_drop_behavior() -> None:
    build = build_context(
        ContextPolicy(
            node="review_evidence",
            version="test/1",
            budget_tokens=1,
            sections={"x": SectionRule(required=True)},
        ),
        {"x": "oversized text " * 20},
    )
    for exc in (
        RetryableModelError("timeout"),
        PermanentModelError("down"),
        ContextBudgetExceeded(build),
    ):
        _, metadata, report = _run_hybrid(review=_ErrorReviewer(exc))
        assert metadata["review_status"] == "partial"
        assert report.document_findings == []
        assert report.document_citations == []


def test_hybrid_partial_still_enforces_final_citation_and_number_gates() -> None:
    review = EvidenceSemanticReview(
        verdict="partial",
        reason="只支持部分背景。",
        limitations=["未覆盖全部区域。"],
        supported_document_chunk_ids=[42],
        hypothesis_verdict="none",
    )
    result, metadata, report = _run_hybrid(
        review=review,
        citation_validator=lambda *a, **k: (False, [42]),
    )

    assert metadata["review_status"] == "partial"
    assert metadata["answer_validation"]["citations_valid"] is False
    assert report.document_findings == []
    assert report.document_citations == []
    assert "final_answer_validation_failed" in {
        item.code for item in report.limitations
    }
    assert _DEFAULT_PASSAGE not in (result.answer or "")


def test_document_question_with_data_and_partial_review_marks_partial() -> None:
    review = EvidenceSemanticReview(
        verdict="partial",
        reason="只覆盖部分合同条款。",
        limitations=["缺少补充协议。"],
        supported_document_chunk_ids=[42],
        hypothesis_verdict="weak",
    )
    result, metadata, report = _run_hybrid(
        review=review,
        plan={"route": "hybrid", "intent": {"kind": "document_question"}},
    )

    assert metadata["review_status"] == "partial"
    assert not report.complete
    assert report.hypotheses == []
    assert report.document_findings
    assert f"文档说明（尚未由当前经营数据验证）：{_DEFAULT_PASSAGE}" in (
        result.answer or ""
    )
    assert (
        report.executive_summary
        == "已保留可确认的证据，但资料不足或执行受限，未作确定性归因。"
    )
    assert "只覆盖部分合同条款。" in metadata["limitations"]


@pytest.mark.parametrize(
    ("columns", "rows", "answer"),
    [
        (
            ["月份", "退款金额"],
            [["2025-05", 10000], ["2025-06", 17336]],
            "6月退款金额较上月明显回落，降幅为 30%。",
        ),
        (
            ["月份", "退款金额"],
            [["2025-05", 10000], ["2025-06", 17336]],
            "6月退款环比下降 30%。",
        ),
        (
            ["月份", "退款金额"],
            [["2025-05", 10000], ["2025-06", 17336]],
            "6月退款减少三成。",
        ),
        (
            ["月份", "退款金额"],
            [["2025-05", 10000], ["2025-06", 17336]],
            "6月退款翻倍。",
        ),
        (
            ["区域", "退款金额"],
            [["华东", 17336], ["华北", 100]],
            "华东退款占比 30%。",
        ),
        (
            ["区域", "退款金额"],
            [["华东", 17336], ["华北", 100]],
            "业绩 13.8 万。",
        ),
        (
            ["区域", "退款金额"],
            [["华东", 17336], ["华北", 100]],
            "华东方面，退款为 100 元，违约金 30%。",
        ),
        (
            ["区域", "退款金额", "退货笔数"],
            [["华东", 17336, 8]],
            "华东共退货 15 笔。",
        ),
        (
            ["区域", "退款金额", "平均处理天数"],
            [["华东", 17336, 3.5]],
            "退货处理平均需要 9 天。",
        ),
        (
            ["region", "return_count", "amount_paid"],
            [["华东", 8, 17336]],
            "华东业绩 138,688 元。",
        ),
        (
            ["区域", "高毛利率产品销售额"],
            [["华东", 17336]],
            "华东业绩 138,688 元。",
        ),
    ],
    ids=[
        "month-refund-drop-30pct-two-clauses",
        "month-refund-mom-down-30pct",
        "month-refund-down-three-tenths",
        "month-refund-doubled",
        "region-refund-share-30pct",
        "yeji-13_8-wan",
        "east-comma-refund-100-penalty-30pct",
        "return-count-15-vs-8",
        "avg-days-9-vs-3_5",
        "english-cols-amount-paid-yeji",
        "rate-substring-in-sales-col-yeji",
    ],
)
def test_hybrid_partial_drops_unbacked_document_figures_even_when_verbatim_in_chunk(
    columns: list[str],
    rows: list[list[Any]],
    answer: str,
) -> None:
    data = {
        "status": "ready",
        "evidence": [
            {
                "sql": "SELECT * FROM summary",
                "purpose": "查询经营数据",
                "columns": columns,
                "rows": rows,
            }
        ],
    }
    review = EvidenceSemanticReview(
        verdict="partial",
        reason="资料仅覆盖部分背景。",
        limitations=["部分口径待核实。"],
        supported_document_chunk_ids=[42],
        hypothesis_verdict="none",
        contradicted_answer_refs=[],
    )
    result, metadata, report = _run_hybrid(
        review=review,
        data_result=data,
        knowledge_result=_knowledge_result(answer=answer),
    )

    assert metadata["review_status"] == "partial"
    assert report.document_findings == []
    assert report.document_citations == []
    assert answer not in (result.answer or "")
