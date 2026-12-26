"""W4-2: a wrong statement the validator lets through, refused by a real database.

It must go back to the model with the reason, never be replayed as an outage.
The orders table is temporary: it lives and dies with the test's connection.
"""

import psycopg
import pytest
from app.core.settings import get_settings
from app.modules.analysis.data import sql_executor
from app.modules.analysis.data.sql_tool import SQLTool
from app.modules.analysis.tool_protocol import ToolInput
from app.modules.workflow.orchestration.router import RETRYABLE_DATA_CODES


@pytest.fixture
def orders_table(monkeypatch) -> None:
    settings = get_settings()
    connect = psycopg.connect

    def with_orders(**kwargs):
        conn = connect(**kwargs)
        conn.read_only = False  # only while the table is made
        conn.execute(
            "CREATE TEMP TABLE sales_orders (id int, customer_id int, order_date date)"
        )
        conn.execute(
            "INSERT INTO sales_orders VALUES (1, 1, '2025-08-01'), (2, 1, '2025-08-02')"
        )
        conn.commit()
        conn.read_only = None
        return conn

    monkeypatch.setattr(sql_executor.psycopg, "connect", with_orders)
    monkeypatch.setattr(
        sql_executor,
        "_connection_details",
        lambda _source: {
            "host": settings.database_host,
            "port": settings.database_port,
            "dbname": settings.database_name,
            "user": settings.database_user,
            "password": settings.database_password.get_secret_value(),
            "schema": "public",
        },
    )


def _query(sql: str):
    return SQLTool().execute(ToolInput(parameters={"sql": sql}))


def test_the_temporary_orders_can_be_read(orders_table) -> None:
    output = _query("SELECT o.id FROM sales_orders AS o")
    assert output.success, output.error
    assert len(output.data["rows"]) == 2


def test_a_grouping_error_does_not_depend_on_the_rows(orders_table) -> None:
    """#318: so a rewrite that repeats this SQL need not run; WHERE keeps no row."""
    sql = "SELECT o.customer_id, COUNT(o.id) AS n FROM sales_orders AS o"
    outputs = [_query(sql), _query(sql + " WHERE o.id < 0")]
    assert [output.error_code for output in outputs] == ["sql_semantic_error"] * 2


@pytest.mark.parametrize(
    "sql",
    [
        # 42804: a date and a number in one COALESCE.
        "SELECT COALESCE(o.order_date, 0) AS d FROM sales_orders AS o",
        # 42702: both tables have the column.
        "SELECT customer_id FROM sales_orders AS o JOIN sales_orders AS p ON p.id = o.id",
        # 21000: the subquery returns two rows.
        "SELECT (SELECT o.id FROM sales_orders AS o) AS x",
        # 0A000: PostgreSQL has no DISTINCT in window functions.
        "SELECT COUNT(DISTINCT o.customer_id) OVER () AS n FROM sales_orders AS o",
    ],
)
def test_a_wrong_statement_is_rewritten_not_replayed(orders_table, sql) -> None:
    output = _query(sql)
    assert output.error_code == "sql_statement_rejected"
    assert output.repairable is True
    assert output.model_feedback
    assert output.error_code not in RETRYABLE_DATA_CODES
