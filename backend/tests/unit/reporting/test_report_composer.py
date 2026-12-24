"""The report composer must preserve evidence links and uncertainty boundaries."""

from app.modules.analysis.agent_protocol import AgentInput
from app.modules.reporting import composer, reviewer_agent
from app.modules.reporting.composer import compose_report
from app.modules.reporting.reviewer_agent import ReviewerAgent
from app.modules.reporting.schemas import Limitation, has_gaps


def test_composes_completed_report_without_unreviewed_hypothesis_or_boilerplate() -> (
    None
):
    report = compose_report(
        route="hybrid",
        data_result={
            "status": "ready",
            "evidence": [
                {
                    "sql": "SELECT revenue FROM monthly_sales",
                    "purpose": "查询华东销售额",
                    "columns": ["revenue"],
                    "rows": [[1847604.72]],
                }
            ],
        },
        knowledge_result={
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
        },
    )

    assert report.complete
    assert report.confirmed_facts[0].data_evidence_ids == ["data-1"]
    assert report.document_citations[0].chunk_id == 42
    assert report.hypotheses == []
    assert report.recommendations == []


def test_composes_partial_report_when_documents_are_insufficient() -> None:
    report = compose_report(
        route="hybrid",
        data_result={
            "status": "ready",
            "evidence": [
                {
                    "purpose": "查询销售额",
                    "columns": ["revenue"],
                    "rows": [[100]],
                }
            ],
        },
        knowledge_result={"status": "insufficient_evidence", "evidences": []},
    )

    assert not report.complete
    assert report.confirmed_facts
    assert report.hypotheses == []
    assert report.limitations[0].code == "insufficient_documents"


def test_document_only_composer_prepares_a_finding_for_reviewer_validation() -> None:
    report = compose_report(
        route="knowledge_only",
        data_result={"status": "not_run", "evidence": []},
        knowledge_result={
            "status": "ready",
            "answer": "合同到期且客户暂停常规采购。",
            "evidences": [
                {
                    "chunk_id": 42,
                    "document_id": 9,
                    "content": "合同到期且客户暂停常规采购。",
                    "score": 0.93,
                }
            ],
        },
    )

    assert report.complete
    assert report.limitations == []
    assert report.document_findings[0].citation_chunk_ids == [42]


def test_hybrid_composer_preserves_a_document_finding_for_reviewer_validation() -> None:
    report = compose_report(
        route="hybrid",
        data_result={
            "status": "ready",
            "evidence": [
                {"columns": ["销售额"], "rows": [[1847604.72]], "purpose": "查询销售额"}
            ],
        },
        knowledge_result={
            "status": "ready",
            "answer": "合同到期且客户暂停常规采购。",
            "evidences": [
                {
                    "chunk_id": 42,
                    "document_id": 9,
                    "content": "合同到期且客户暂停常规采购。",
                    "score": 0.93,
                }
            ],
        },
    )

    assert report.document_findings[0].citation_chunk_ids == [42]


def test_composes_business_facts_without_raw_english_field_names() -> None:
    report = compose_report(
        route="data_only",
        data_result={
            "status": "ready",
            "evidence": [
                {
                    "purpose": "查询华东区已交付订单",
                    "columns": ["order_count", "total_sales"],
                    "rows": [[841, 54864248.76]],
                }
            ],
        },
        knowledge_result={"status": "ready", "evidences": []},
    )

    statement = report.confirmed_facts[0].statement
    assert "订单数量为841" in statement
    assert "销售额为54864248.76" in statement
    assert "order_count" not in statement
    assert "total_sales" not in statement


def test_hides_technical_query_purpose_and_renders_null_in_business_language() -> None:
    report = compose_report(
        route="data_only",
        data_result={
            "status": "ready",
            "evidence": [
                {
                    "purpose": "使用 shipments 的 delivered_date 判断交付月份",
                    "columns": ["total_sales"],
                    "rows": [[None]],
                }
            ],
        },
        knowledge_result={"status": "ready", "evidences": []},
    )

    statement = report.confirmed_facts[0].statement
    assert "已授权经营数据" in statement
    assert "销售额未返回" in statement
    assert "shipments" not in statement
    assert "delivered_date" not in statement
    assert "None" not in statement


def test_composes_failed_report_without_data_or_document_evidence() -> None:
    report = compose_report(
        route="hybrid",
        data_result={"status": "failed"},
        knowledge_result={"status": "failed"},
    )

    assert report.executive_summary == (
        "本次未能取得可确认的经营数据，无法形成经营结论。"
    )
    assert report.confirmed_facts == []
    assert report.recommendations == []
    assert report.limitations


def test_reviewer_returns_explicit_partial_result_for_refuted_claim() -> None:
    result = ReviewerAgent().run(
        AgentInput(
            question="销售额是否大于 100？",
            user_id=1,
            context={
                "plan": {"route": "data_only"},
                "data_result": {
                    "status": "ready",
                    "evidence": [
                        {
                            "purpose": "查询销售额",
                            "columns": ["销售额"],
                            "rows": [[100]],
                            "metric_assessment": {
                                "status": "supported",
                                "reason": "指标已验证。",
                            },
                            "claim_assessment": {
                                "status": "refuted",
                                "reason": "断言不成立。",
                            },
                        }
                    ],
                },
            },
        )
    )

    assert result.success is True
    assert "不支持该数值断言" in (result.answer or "")
    assert has_gaps(result.evidence[0]["report"]["limitations"])
    assert result.evidence[0]["report"]["confirmed_facts"] == []


def test_data_only_answer_that_fails_validation_is_reported_as_partial(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        reviewer_agent,
        "_validate_final_answer",
        lambda **kwargs: (
            False,
            {"schema_valid": True, "numbers_valid": False, "citations_valid": True},
        ),
    )
    result = ReviewerAgent().run(
        AgentInput(
            question="销售额是多少？",
            user_id=1,
            context={
                "plan": {"route": "data_only"},
                "data_result": {
                    "status": "ready",
                    "evidence": [
                        {
                            "purpose": "查询销售额",
                            "columns": ["销售额"],
                            "rows": [[100]],
                            "metric_assessment": {
                                "status": "supported",
                                "reason": "指标已验证。",
                            },
                        }
                    ],
                },
            },
        )
    )

    assert result.evidence[0]["answer_validation"]["numbers_valid"] is False
    assert has_gaps(result.evidence[0]["report"]["limitations"])


def test_a_partial_summary_claims_evidence_only_when_there_is_some() -> None:
    assert composer.summary_text([], [], [], []) == (
        "未获得可确认的证据，无法形成答案。"
    )
    gap = Limitation(code="data_empty", message="无数据。", next_step="重试。")
    assert "已保留可确认的证据" in composer.summary_text([object()], [], [], [gap])
