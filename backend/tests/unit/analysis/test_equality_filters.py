"""R4 M13: what an executed query pinned its columns to."""

import pytest
from app.modules.analysis.metrics.metric_validation import equality_filters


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
