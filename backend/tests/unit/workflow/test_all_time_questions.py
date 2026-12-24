"""Only a question that clearly asks for the whole history may skip the date column."""

from __future__ import annotations

from datetime import date

import pytest
from app.modules.analysis.agent_protocol import AgentInput, AgentOutput
from app.modules.analysis.data.data_agent import DataAgent
from app.modules.analysis.data.query_contract import QueryContract
from app.modules.analysis.metrics.metric_catalog import METRIC_DEFINITIONS
from app.modules.analysis.metrics.metric_validation import assess_metric_query
from app.modules.analysis.planner.assumptions import all_time_limitations
from app.modules.analysis.planner.facts import asks_all_time
from app.modules.analysis.tool_protocol import ToolOutput
from app.modules.memory.service import business_valid_until
from app.modules.reporting.schemas import FinalAnalysisReport
from app.modules.workflow.orchestration import nodes

QUESTION = "历史累计销售额是多少？"
NO_DATE = (
    'SELECT SUM(o.total_amount) AS "销售额" FROM sales_orders o'
    " WHERE o.status = 'delivered'"
)
CONTRACT = {
    "required_concepts": ["销售额"],
    "expected_columns": ["销售额"],
    "result_kind": "aggregate",
    "metric_definition_ref": "revenue/v1",
    "time_scope_column": "sales_orders.order_date",
}


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        (QUESTION, True),
        ("累计超过10万的客户有哪些？", True),
        ("有史以来的退款金额", True),
        # A customer code is not a year.
        ("客户CUST-2010的历史销售额", True),
        ("华东区销售额是多少？", False),
        ("全部区域的销售额", False),
        ("今年以来累计销售额", False),
        ("截至6月底累计销售额", False),
        ("第二季度累计销售额", False),
        ("Q2累计销售额", False),
        ("近30天累计销售额", False),
        ("上半年累计销售额", False),
        ("年初至今累计销售额", False),
        ("春节后累计销售额", False),
        ("2025累计销售额", False),
        # Rejected although harmless: a word too many only keeps today's check.
        ("前10名客户的累计销售额", False),
    ],
)
def test_asks_all_time_needs_the_words_and_no_hint_of_a_period(question, expected):
    assert asks_all_time(question) is expected


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({}, True),
        ({"question": "华东区销售额是多少？"}, False),
        ({"plan": {"evaluation_scope": {"period": "2025"}}}, False),
        ({"plan": {"resolved_question": "2025年累计销售额是多少？"}}, False),
        ({"conversation_state": {"constraints": {"period": {"value": "2025"}}}}, False),
        (
            {
                "conversation_context": {
                    "conversation_state": {"constraints": {"period": {}}}
                }
            },
            False,
        ),
        (
            {
                "conversation_context": {
                    "standing_constraints": [{"id": 1, "content": "以后只看2025年"}]
                }
            },
            False,
        ),
        (
            {
                "conversation_context": {
                    "standing_constraints": [{"id": 1, "content": "以后只看华东"}]
                }
            },
            True,
        ),
    ],
)
def test_data_node_passes_all_time_only_when_nothing_limits_the_time(
    monkeypatch, changes, expected
):
    contexts = []

    class _Agent:
        def __init__(self, **_kw):
            pass

        def run(self, inp):
            contexts.append(inp.context)
            return AgentOutput(success=True, evidence=[])

    monkeypatch.setattr(nodes.data, "DataAgent", _Agent)
    nodes.data_node({"question": QUESTION, "user_id": 1, "plan": {}, **changes})

    assert contexts[0].get("all_time", False) is expected


def _assess(sql: str, **overrides):
    contract = QueryContract.model_validate({**CONTRACT, **overrides})
    return [
        assess_metric_query(sql, contract, all_time=all_time).status
        for all_time in (False, True)
    ]


def test_all_time_waives_the_time_column_and_nothing_else():
    assert _assess(NO_DATE) == ["insufficient", "supported"]
    several = {"metric_definition_ref": "revenue/v1,delivered_order_count/v1"}
    both = NO_DATE.replace("SELECT", "SELECT COUNT(o.id) AS n,")
    assert _assess(both, **several) == ["insufficient", "supported"]
    # The fixed filter, the aggregate and repeated rows are still checked.
    for sql in (
        "SELECT SUM(o.total_amount) AS a FROM sales_orders o",
        NO_DATE.replace("SUM(o.total_amount)", "SUM(o.total_amount) * 2"),
        NO_DATE.replace(
            "sales_orders o",
            "sales_orders o JOIN sales_order_items i ON i.order_id = o.id",
        ),
    ):
        assert _assess(sql) == ["insufficient", "insufficient"]


def test_every_metric_normally_requires_its_time_column():
    # all_time_limitations reads a missing one as "computed over all time".
    for metric in METRIC_DEFINITIONS.values():
        assert metric.time_column in metric.source_columns


class _Tools:
    def call(self, _name, _arguments):
        return ToolOutput(success=True, data={"columns": ["销售额"], "rows": [(1,)]})


@pytest.mark.parametrize("all_time", [False, True])
def test_a_replayed_all_time_query_passes_again_and_the_report_says_so(all_time):
    output = DataAgent(tools=_Tools()).run(
        AgentInput(
            question=QUESTION,
            user_id=1,
            context={
                "all_time": all_time,
                "feedback": {
                    "target": "data",
                    "mode": "replay_validated_sql",
                    "previous_sql": NO_DATE,
                    "query_contract": CONTRACT,
                },
            },
        )
    )

    assert output.success is all_time
    notes = all_time_limitations({"evidence": output.evidence})
    assert [note["code"] for note in notes] == (["all_time"] if all_time else [])


def test_the_all_time_note_is_not_a_gap_in_the_report():
    metric = {"status": "supported", "time_column": "sales_orders.order_date"}
    report = {
        "executive_summary": "历史累计销售额 100 元",
        "confirmed_facts": [
            {
                "fact_id": "f1",
                "statement": "历史累计销售额 100 元",
                "data_evidence_ids": ["e1"],
            }
        ],
        "data_evidence": [{"evidence_id": "e1", "purpose": "销售额"}],
        "limitations": all_time_limitations(
            {"evidence": [{"metric_assessment": metric}]}
        ),
    }

    assert FinalAnalysisReport.model_validate(report).limitations[0].code == "all_time"
    # Nor can it alone explain why a report is partial.
    assert FinalAnalysisReport.model_validate(report).complete
    with pytest.raises(ValueError, match="partial 状态必须说明"):
        FinalAnalysisReport.model_validate(
            {**report, "schema_version": "1.2", "status": "partial"}
        )


def test_no_note_when_the_time_column_was_used_or_nothing_was_confirmed():
    metric = {
        "status": "supported",
        "time_column": "sales_orders.order_date",
        "lineage_columns": ["sales_orders.order_date"],
    }
    assert all_time_limitations({"evidence": [{"metric_assessment": metric}]}) == []
    refused = {**metric, "status": "insufficient", "lineage_columns": []}
    assert all_time_limitations({"evidence": [{"metric_assessment": refused}]}) == []
    assert all_time_limitations(None) == []


def test_an_all_time_total_is_remembered_for_today_only():
    today = date(2026, 12, 14)
    assert business_valid_until(QUESTION, today) == today
