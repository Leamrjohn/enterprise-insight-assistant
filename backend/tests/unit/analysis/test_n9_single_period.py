"""N-9: a single planned period is checked against the SQL's time condition."""

import pytest
from app.modules.analysis.metrics.metric_validation import assess_metric_query
from tests.unit.analysis.test_metric_validation import _revenue_contract

BASE = """
    SELECT SUM(o.total_amount) AS "销售额"
    FROM sales_orders AS o
    WHERE o.status = 'delivered' {time}
"""


def _status(period: str, time: str) -> str:
    return assess_metric_query(
        BASE.format(time=time),
        _revenue_contract(),
        evaluation_scope={"period": period},
    ).status


@pytest.mark.parametrize(
    "period, time",
    [
        ("2025-08", ""),  # the time condition is missing
        (
            "2025-08",
            "AND o.order_date >= DATE '2025-07-01' AND o.order_date < DATE '2025-08-01'",
        ),
        (
            "2025年第三季度",
            "AND o.order_date >= DATE '2025-04-01' AND o.order_date < DATE '2025-07-01'",
        ),
        ("2025年全年", "AND EXTRACT(YEAR FROM o.order_date) = 2024"),
        ("2025-08", "AND o.order_date >= DATE '2025-08-01'"),  # no upper bound
    ],
)
def test_a_missing_or_wrong_period_is_refused(period, time):
    assert _status(period, time) != "supported"


@pytest.mark.parametrize(
    "period, time",
    [
        (
            "2025-08",
            "AND o.order_date >= DATE '2025-08-01' AND o.order_date < DATE '2025-09-01'",
        ),
        (
            "2025-Q3",
            "AND o.order_date BETWEEN DATE '2025-07-01' AND DATE '2025-09-30'",
        ),
        ("2025-08", "AND DATE_TRUNC('month', o.order_date) = DATE '2025-08-01'"),
        ("2025年", "AND DATE_TRUNC('year', o.order_date) = DATE '2025-01-01'"),
        (
            "2025-08",
            (
                "AND EXTRACT(YEAR FROM o.order_date) = 2025 "
                "AND EXTRACT(MONTH FROM o.order_date) = 8"
            ),
        ),
        (
            "2025年上半年",
            "AND o.order_date >= DATE '2025-01-01' AND o.order_date < DATE '2025-07-01'",
        ),
        # A form not read here is let through (option A).
        (
            "2025-08",
            (
                "AND o.order_date >= CURRENT_DATE - INTERVAL '1 month' "
                "AND o.order_date < CURRENT_DATE"
            ),
        ),
    ],
)
def test_lawful_forms_of_the_right_period_pass(period, time):
    assert _status(period, time) == "supported"


def test_a_comparison_month_beside_the_planned_one_passes():
    sql = """
        WITH cur AS (SELECT SUM(o.total_amount) AS v FROM sales_orders AS o
                     WHERE o.status = 'delivered'
                       AND o.order_date >= DATE '2025-08-01'
                       AND o.order_date < DATE '2025-09-01'),
             prev AS (SELECT SUM(o.total_amount) AS v FROM sales_orders AS o
                      WHERE o.status = 'delivered'
                        AND o.order_date >= DATE '2025-07-01'
                        AND o.order_date < DATE '2025-08-01')
        SELECT cur.v AS "销售额", prev.v AS "上月销售额" FROM cur, prev
    """
    assessment = assess_metric_query(
        sql, _revenue_contract(), evaluation_scope={"period": "2025-08"}
    )
    assert assessment.status == "supported", assessment.reason


def test_a_replayed_sql_is_checked_against_the_same_period():
    from app.modules.analysis.agent_protocol import AgentInput
    from app.modules.analysis.data.data_agent import DataAgent
    from app.modules.analysis.tool_protocol import ToolOutput
    from tests.unit.analysis.test_agents import FakeSQLTool

    tool = FakeSQLTool(ToolOutput(success=True, data={"columns": [], "rows": []}))
    result = DataAgent(sql_tool=tool).run(
        AgentInput(
            question="8月销售额是多少？",
            user_id=1,
            context={
                "plan": {"evaluation_scope": {"entities": [], "period": "2025-08"}},
                "feedback": {
                    "target": "data",
                    "mode": "replay_validated_sql",
                    "previous_sql": BASE.format(
                        time="AND o.order_date >= DATE '2025-07-01' "
                        "AND o.order_date < DATE '2025-08-01'"
                    ),
                    "query_contract": _revenue_contract().model_dump(),
                },
            },
        )
    )
    assert result.success is False
    assert tool.inputs == []
