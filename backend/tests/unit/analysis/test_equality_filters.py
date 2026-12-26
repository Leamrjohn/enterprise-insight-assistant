"""R4 M13: what an executed query pinned its columns to."""

import pytest
from app.modules.analysis.metrics.metric_validation import (
    equality_filters,
    grouping_columns,
)


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        (
            (
                "SELECT SUM(o.total_amount) FROM sales_orders AS o JOIN customers AS c "
                "ON c.id = o.customer_id WHERE c.region_code = 'EAST' "
                "AND o.status = 'delivered' AND o.order_date >= '2025-08-01'"
            ),
            {"customers.region_code=EAST", "sales_orders.status=delivered"},
        ),
        # Constant on the left, IN lists, one unqualified table.
        (
            (
                "SELECT 1 FROM customers WHERE 'NORTH' = region_code "
                "AND tier IN ('key', 'strategic')"
            ),
            {
                "customers.region_code=NORTH",
                "customers.tier=key",
                "customers.tier=strategic",
            },
        ),
        # What the query leaves out is not what it is about.
        (
            (
                "SELECT 1 FROM customers WHERE region_code NOT IN ('WEST') "
                "AND NOT (tier = 'key')"
            ),
            set(),
        ),
        ("SELECT COUNT(*) FROM customers", set()),
    ],
)
def test_equality_filters(sql, expected) -> None:
    assert equality_filters(sql) == expected


def test_unreadable_sql_is_none() -> None:
    assert equality_filters("SELECT FROM WHERE (((") is None


def test_memory_subject_names_do_not_follow_the_metric_gate() -> None:
    """Stored memories are keyed by these names: another spelling loses them."""
    sql = (
        "WITH a AS (SELECT customer_id, SUM(total_amount) AS v FROM sales_orders "
        "WHERE status = 'delivered' GROUP BY customer_id) "
        "SELECT c.name, s.v FROM (SELECT customer_id, v FROM a) s "
        "JOIN customers c ON c.id = s.customer_id WHERE s.v = '1' GROUP BY s.v, c.name"
    )

    assert equality_filters(sql) == {".status=delivered", "s.v=1"}
    assert grouping_columns(sql) == {".customer_id", "s.v", "customers.name"}
