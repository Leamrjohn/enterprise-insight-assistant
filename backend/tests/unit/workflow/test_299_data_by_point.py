"""#299: one query serves every point, so code says which of them it cannot have
answered: those whose figure is computed from a table no query read."""

import pytest
from app.modules.analysis.metrics.metric_catalog import METRIC_DEFINITIONS
from app.modules.reporting.schemas import FinalAnalysisReport
from app.modules.workflow.lifecycle.coverage import (
    coverage_by_point,
    with_unanswered_points,
)
from tests.unit.workflow.test_w12_coverage import READY
from tests.unit.workflow.test_w25_coverage_opening import _saved

SALES = "SELECT SUM(o.total_amount) AS revenue FROM sales_orders AS o"
REFUNDS = "SELECT SUM(refund_amount) AS refund_amount FROM returns"
REVENUE, REFUND = "2025年8月销售额", "2025年8月退款金额"
OPEN, MISSED = ("evidence", "point_not_checked"), ("insufficient", "point_not_answered")


def _report(*queries: str | None, **assessment) -> dict:
    assessed = {"status": "supported", "reason": "符合口径", **assessment}
    evidence = [
        {
            "evidence_id": f"data-{number}",
            "purpose": "已授权经营数据",
            "sql": sql,
            "columns": ["销售额"],
            "rows": [["100"]],
            "metric_assessment": assessed if assessment.get("status", "x") else None,
        }
        for number, sql in enumerate(queries, start=1)
    ]
    return FinalAnalysisReport.model_validate(
        {
            "executive_summary": "结论。",
            "confirmed_facts": [
                {
                    "fact_id": "fact-1",
                    "statement": "已授权经营数据：销售额为100。",
                    "data_evidence_ids": ["data-1"],
                }
            ],
            "data_evidence": evidence,
        }
    ).model_dump(mode="json")


def _points(*texts: str, sources=("data",)) -> list[dict]:
    return [{"point": text, "sources": list(sources)} for text in texts]


def _rows(points: list[dict], report: dict, route="data_only") -> list[tuple]:
    rows = coverage_by_point(
        question="原问题",
        workflow_result={
            "plan": {"action": "analyze", "route": route},
            "data_result": READY,
            "points": points,
        },
        report=FinalAnalysisReport.model_validate(report),
    )
    return [(r["status"], r["reason_code"]) for r in rows if r["source"] == "data"]


def test_a_point_whose_table_no_query_read_was_not_answered() -> None:
    assert _rows(_points(REVENUE, REFUND), _report(SALES)) == [OPEN, MISSED]
    # The other query may still have answered another point: nothing is claimed.
    assert _rows(_points(REVENUE, REFUND), _report(SALES, REFUNDS)) == [OPEN, OPEN]


@pytest.mark.parametrize("metric", METRIC_DEFINITIONS.values(), ids=lambda m: m.unit)
def test_every_registered_metric_is_told_by_its_own_table(metric) -> None:
    point = f"2025年8月华东区{metric.display_name}是多少？"
    table = metric.aggregate_source_column.split(".")[0]
    own = _report(f'WITH t AS (SELECT * FROM "{table.upper()}") SELECT * FROM t')
    assert _rows(_points(REVENUE, point), own)[1] == OPEN
    assert _rows(_points(REVENUE, point), _report("SELECT 1 FROM regions"))[1] == MISSED


@pytest.mark.parametrize(
    "report",
    [
        _report(SALES, status="unregistered"),
        _report(SALES, status=None),
        _report(SALES, None),
        _report(SALES, "SELECT ((("),
        _report("SELECT 1"),
    ],
    ids=["own definition", "not assessed", "no sql", "unreadable", "no table"],
)
def test_what_the_queries_do_not_prove_stays_open(report) -> None:
    assert _rows(_points(REVENUE, REFUND), report) == [OPEN, OPEN]


@pytest.mark.parametrize(
    ("point", "missed"),
    [
        ("8月退款金额同比变化", True),
        ("各区域的退款金额分别是多少", True),
        ("供应商采购金额", True),
        # The metric is not what is asked for.
        ("影响退款金额的客诉情况", False),
        ("退款金额前三的客户", False),
        ("毛利率", False),
        # Another figure, with a home of its own.
        ("目标回款金额", False),
        ("计划采购金额", False),
        ("预计回款金额", False),
        ("应回款金额", False),
        ("未回款金额", False),
        ("待回款金额", False),
        ("复购客户数", False),
    ],
)
def test_only_a_plainly_named_metric_is_judged(point, missed) -> None:
    rows = _rows(_points(REVENUE, point), _report(SALES))
    assert rows == [OPEN, MISSED if missed else OPEN]


def test_a_point_that_did_not_ask_for_data_misses_none() -> None:
    points = _points(REFUND, "退货笔数", sources=("knowledge",))
    assert _rows(points, _report(SALES), route="hybrid") == [OPEN, OPEN]


@pytest.mark.parametrize(
    ("points", "codes"),
    [
        (_points(REVENUE, REFUND), ["point_not_answered"]),
        (_points(REVENUE, "2025年8月已交付订单数"), []),
        (None, []),  # PLANNER_POINTS_ENABLED off
    ],
)
def test_the_saved_task_is_a_partial_answer(monkeypatch, points, codes) -> None:
    saved = _saved(monkeypatch, _report(SALES), route="data_only", points=points)
    gaps = saved["report"]["limitations"]
    assert [gap["code"] for gap in gaps] == codes
    kind = saved["answer_result"]["kind"]
    assert kind == ("partial_answer" if codes else "full_answer")
    for gap in gaps:
        assert "1 个要点" in gap["message"] and "经营数字" in gap["message"]
        # A colleague may read the report, not the conversation.
        assert "退款" not in gap["message"] + gap["next_step"]


def test_each_source_names_its_own_gaps() -> None:
    """Data misses one point; the documents, looked up point by point, another."""
    report = _report(SALES)
    sentence = {"text": "退货期限为7天。", "chunk_ids": [1]}
    report["document_findings"] = [
        {
            "finding_id": "k1",
            "statement": sentence["text"],
            "citation_chunk_ids": [1],
        }
    ]
    report["document_citations"] = [{"chunk_id": 1, "excerpt": "原文"}]
    checked = [
        {"position": 3, "sentences": [sentence]},
        {"position": 4, "sentences": []},
    ]
    limited = with_unanswered_points(
        FinalAnalysisReport.model_validate(report),
        {
            "plan": {"action": "analyze", "route": "hybrid"},
            "data_result": READY,
            "knowledge_result": {**READY, "attempts": {"points": checked}},
            "points": [
                *_points(REVENUE, REFUND),
                *_points("退货期限", "差旅上限", sources=("knowledge",)),
            ],
        },
    )
    data, documents = limited.limitations
    assert "1 个要点" in data.message and "经营数字" in data.message
    assert "1 个要点" in documents.message and "公司资料" in documents.message
