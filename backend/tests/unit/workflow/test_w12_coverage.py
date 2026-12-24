"""W1-2a: what the coverage table says of each source."""

import pytest
from app.modules.reporting.schemas import FinalAnalysisReport
from app.modules.workflow.lifecycle.coverage import coverage_points

READY = {"status": "ready"}
REPORT = FinalAnalysisReport.model_validate(
    {
        "status": "completed",
        "executive_summary": "结论。",
        "confirmed_facts": [
            {
                "fact_id": "f1",
                "statement": "销售额为 100。",
                "data_evidence_ids": ["d1"],
            }
        ],
        "data_evidence": [
            {"evidence_id": "d1", "purpose": "销售额", "columns": ["a"], "rows": [[1]]}
        ],
        "document_findings": [
            {
                "finding_id": "k1",
                "statement": "客户减少采购。",
                "citation_chunk_ids": [1],
            }
        ],
        "document_citations": [{"chunk_id": 1, "excerpt": "客户减少采购。"}],
    }
)


def _points(*, route="hybrid", data=None, knowledge=None, report=None, **plan):
    return coverage_points(
        question="原问题",
        workflow_result={
            "plan": {"action": "analyze", "route": route, **plan},
            "data_result": data,
            "knowledge_result": knowledge,
        },
        report=report,
    )


def _data(result, report=None):
    (point,) = _points(route="data_only", data=result, report=report)
    return point["status"], point["reason_code"]


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        (
            {"status": "insufficient_evidence", "error_code": "no_matching_records"},
            ("confirmed_none", "no_matching_records"),
        ),
        # Found, but the review or the final gate kept it out of the report.
        (READY, ("insufficient", "not_in_report")),
        (None, ("unavailable", "not_run")),
        ({"status": "not_run"}, ("unavailable", "not_run")),
        (
            {"status": "failed", "error_code": "sql_generation_invalid_output"},
            ("unavailable", "sql_generation_invalid_output"),
        ),
        # The node says failed; the table says the evidence did not suffice.
        (
            {"status": "failed", "error_code": "metric_contract_irrelevant"},
            ("insufficient", "metric_contract_irrelevant"),
        ),
        # In neither error table: the node's own status decides.
        (
            {"status": "insufficient_evidence", "error_code": "invalid_result_shape"},
            ("insufficient", "invalid_result_shape"),
        ),
        (
            {"status": "failed", "error_code": "nobody_knows"},
            ("unavailable", "nobody_knows"),
        ),
        (
            {"status": "insufficient_evidence"},
            ("insufficient", "insufficient_evidence"),
        ),
    ],
)
def test_a_source_without_reported_content_says_why(result, expected) -> None:
    assert _data(result) == expected


def test_reported_content_is_evidence_and_keeps_its_caveat() -> None:
    assert _data(READY, REPORT) == ("evidence", None)
    unverified = {**READY, "error_code": "knowledge_support_unverified"}
    (point,) = _points(route="knowledge_only", knowledge=unverified, report=REPORT)
    assert (point["status"], point["reason_code"]) == (
        "evidence",
        "knowledge_support_unverified",
    )


def test_a_mixed_question_is_one_point_with_a_row_per_source() -> None:
    points = _points(data=READY, report=REPORT, resolved_question="完整问题")
    assert [(p["position"], p["source"], p["point"]) for p in points] == [
        (0, "data", "完整问题"),
        (0, "knowledge", "完整问题"),
    ]
    assert _points()[0]["point"] == "原问题"


def test_a_reply_that_analysed_nothing_has_no_points() -> None:
    assert _points(route=None) == []
    assert coverage_points(question="你好", workflow_result={}, report=None) == []


def test_the_action_loop_writes_no_rows_that_would_hide_its_gaps() -> None:
    loop = {**READY, "attempts": {"action_loop": {}}}
    assert _points(route="data_only", data=loop, report=REPORT) == []


def test_documents_behind_a_cause_count_as_reported() -> None:
    # W2-3: an unverified cause replaces the document finding, not its evidence.
    cause = {
        "hypothesis_id": "h1",
        "statement": "可能原因（未核验）：客户减少采购。",
        "related_fact_ids": ["f1"],
        "citation_chunk_ids": [1],
        "support_level": "low",
        "unverified": True,
    }
    for citations, expected in ([1], "evidence"), ([], "insufficient"):
        report = FinalAnalysisReport.model_validate(
            {
                **REPORT.model_dump(mode="json"),
                "document_findings": [],
                "hypotheses": [{**cause, "citation_chunk_ids": citations}],
            }
        )
        (point,) = _points(route="knowledge_only", knowledge=READY, report=report)
        assert point["status"] == expected
