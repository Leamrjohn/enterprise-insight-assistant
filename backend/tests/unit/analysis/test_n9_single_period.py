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


AUG = "o.order_date >= DATE '2025-08-01' AND o.order_date < DATE '2025-09-01'"
JUL = "o.order_date >= DATE '2025-07-01' AND o.order_date < DATE '2025-08-01'"
JUL_AUG = "o.order_date >= DATE '2025-07-01' AND o.order_date < DATE '2025-09-01'"


def _sql_status(sql: str, period: str = "2025-08") -> str:
    return assess_metric_query(
        sql, _revenue_contract(), evaluation_scope={"period": period}
    ).status


@pytest.mark.parametrize(
    "time",
    [
        # Review #2058 3B: the whole year, or months around August, only surround it.
        "AND EXTRACT(YEAR FROM o.order_date) = 2025",
        "AND o.order_date >= DATE '2025-01-01' AND o.order_date < DATE '2026-01-01'",
        "AND EXTRACT(YEAR FROM o.order_date) = 2025 AND EXTRACT(MONTH FROM o.order_date) IN (7, 9)",
    ],
)
def test_a_wider_period_without_august_split_out_is_refused(time):
    assert _status("2025-08", time) != "supported"


def test_a_second_scope_without_any_time_condition_is_refused():
    # Review #2058 3A: cur covering August must not excuse prev.
    sql = f"""
        WITH cur AS (SELECT SUM(o.total_amount) AS v FROM sales_orders o
                     WHERE o.status = 'delivered' AND {AUG}),
             prev AS (SELECT SUM(o.total_amount) AS v FROM sales_orders o
                      WHERE o.status = 'delivered')
        SELECT cur.v AS "销售额", prev.v FROM cur, prev
    """
    assert _sql_status(sql) != "supported"


@pytest.mark.parametrize(
    "sql",
    [
        # Month on month as stored real queries write it: July and August in one
        # WHERE, August split out again by GROUP BY month or CASE.
        f"""SELECT DATE_TRUNC('month', o.order_date)::date AS "月份",
                   SUM(o.total_amount) AS "销售额"
            FROM sales_orders o WHERE o.status = 'delivered' AND {JUL_AUG}
            GROUP BY DATE_TRUNC('month', o.order_date)::date""",
        f"""SELECT SUM(CASE WHEN {AUG} THEN o.total_amount END) AS "销售额",
                   SUM(CASE WHEN {JUL} THEN o.total_amount END) AS "上月销售额"
            FROM sales_orders o WHERE o.status = 'delivered' AND {JUL_AUG}""",
        # Two CTEs, one per month.
        f"""WITH cur AS (SELECT SUM(o.total_amount) AS v FROM sales_orders o
                         WHERE o.status = 'delivered' AND {AUG}),
                 prev AS (SELECT SUM(o.total_amount) AS v FROM sales_orders o
                          WHERE o.status = 'delivered' AND {JUL})
            SELECT cur.v AS "销售额", prev.v FROM cur, prev""",
    ],
)
def test_month_on_month_forms_pass(sql):
    assert _sql_status(sql) == "supported"


def test_july_and_august_without_splitting_august_out_is_refused():
    sql = f"""SELECT SUM(o.total_amount) AS "销售额" FROM sales_orders o
              WHERE o.status = 'delivered' AND {JUL_AUG}"""
    assert _sql_status(sql) != "supported"


@pytest.mark.parametrize(
    "time",
    [
        # a few days too many or too few still read as the whole of August
        "AND o.order_date >= DATE '2025-08-01' AND o.order_date < DATE '2025-09-15'",
        "AND o.order_date >= DATE '2025-08-01' AND o.order_date < DATE '2026-01-15'",
        "AND o.order_date >= DATE '2025-08-01' AND o.order_date < DATE '2025-08-31'",
        "AND o.order_date >= DATE '2025-08-10' AND o.order_date < DATE '2025-09-01'",
        "AND o.order_date BETWEEN DATE '2025-08-01' AND DATE '2025-08-30'",
        "AND o.order_date = DATE '2025-08-15'",
        "AND o.order_date > DATE '2025-08-01' AND o.order_date < DATE '2025-09-01'",
    ],
)
def test_a_period_cut_inside_a_month_is_refused(time):
    assert _status("2025-08", time) != "supported"


@pytest.mark.parametrize(
    "time",
    [
        "AND o.order_date >= DATE '2025-08-01' AND o.order_date <= DATE '2025-08-31'",
        "AND o.order_date BETWEEN DATE '2025-08-01' AND DATE '2025-08-31'",
        "AND DATE '2025-09-01' > o.order_date AND DATE '2025-08-01' <= o.order_date",
        # a month-truncated column holds whole months, whatever the comparison
        (
            "AND DATE_TRUNC('month', o.order_date) >= DATE '2025-08-01' "
            "AND DATE_TRUNC('month', o.order_date) <= DATE '2025-08-01'"
        ),
        (
            "AND DATE_TRUNC('month', o.order_date) "
            "BETWEEN DATE '2025-08-01' AND DATE '2025-08-01'"
        ),
    ],
)
def test_a_period_on_the_month_edges_still_passes(time):
    assert _status("2025-08", time) == "supported"


def test_month_on_month_cut_inside_a_month_is_refused():
    sql = BASE.format(
        time="AND o.order_date >= DATE '2025-07-01' AND o.order_date < DATE '2025-09-15'"
    )
    status = assess_metric_query(
        sql,
        _revenue_contract(),
        evaluation_scope={"period": "2025-08 compared_to 2025-07"},
    ).status
    assert status != "supported"
