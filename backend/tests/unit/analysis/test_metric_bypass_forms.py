"""Audit A②: SQL shapes that report a different number under a registered metric."""

import pytest
from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
from app.modules.analysis.data.query_contract import QueryContract
from app.modules.analysis.metrics.metric_validation import assess_metric_query

# sales_orders -> customers is many-to-one, so the join itself repeats no order.
CATALOG = SnapshotCatalog(
    tables={"sales_orders": frozenset(), "customers": frozenset()},
    joins=frozenset({("sales_orders", "customer_id", "customers", "id")}),
)
AUGUST = "o.order_date >= DATE '2025-08-01' AND o.order_date < DATE '2025-09-01'"


def _contract() -> QueryContract:
    return QueryContract.model_validate(
        {
            "required_concepts": ["销售额"],
            "expected_columns": ["销售额"],
            "result_kind": "aggregate",
            "metric_definition_ref": "revenue/v1",
            "time_scope_column": "sales_orders.order_date",
        }
    )


@pytest.mark.parametrize(
    "select",
    [
        # FILTER narrows the sum to a subset but still calls it 销售额.
        "SUM(o.total_amount) FILTER (WHERE o.total_amount > 1000)",
        # Arithmetic outside the aggregate changes the number.
        "SUM(o.total_amount) * 2",
        "SUM(o.total_amount) + 100",
        # An outer CASE turns "no data" into 0, the same as COALESCE(SUM(...), 0).
        "CASE WHEN SUM(o.total_amount) IS NULL THEN 0 ELSE SUM(o.total_amount) END",
        "SUM(o.total_amount) / 2",
        "SUM(o.total_amount) * 100",
    ],
)
def test_aggregate_that_is_not_the_metric_is_not_supported(select):
    sql = f"""
        SELECT {select} AS "销售额"
        FROM sales_orders AS o
        WHERE o.status = 'delivered' AND {AUGUST}
    """
    assert assess_metric_query(sql, _contract()).status != "supported"


def _join(kind: str, status_in: str) -> str:
    on_status = " AND o.status = 'delivered'" if status_in == "on" else ""
    where_status = " AND o.status = 'delivered'" if status_in == "where" else ""
    return f"""
        SELECT SUM(o.total_amount) AS "销售额"
        FROM customers AS c
        {kind} JOIN sales_orders AS o ON o.customer_id = c.id{on_status}
        WHERE {AUGUST}{where_status}
    """


@pytest.mark.parametrize("kind", ["RIGHT", "FULL"])
def test_mandatory_filter_in_an_outer_join_on_clause_filters_nothing(kind):
    # ON conditions of RIGHT / FULL joins keep every sales_orders row.
    assessment = assess_metric_query(_join(kind, "on"), _contract(), catalog=CATALOG)
    assert assessment.status != "supported"


@pytest.mark.parametrize(
    ("kind", "status_in"), [("INNER", "on"), ("LEFT", "on"), ("RIGHT", "where")]
)
def test_mandatory_filter_that_does_filter_orders_is_still_supported(kind, status_in):
    assessment = assess_metric_query(
        _join(kind, status_in), _contract(), catalog=CATALOG
    )
    assert assessment.status == "supported", assessment.reason


@pytest.mark.parametrize(
    "select",
    [
        "ROUND(SUM(o.total_amount), 2)",
        # Ratios seen in real answers: average order value and shares.
        "SUM(o.total_amount) / NULLIF(COUNT(o.id), 0)",
        "ROUND(SUM(o.total_amount) / NULLIF(SUM(o.total_amount), 0) * 100, 2)",
    ],
)
def test_rounded_value_and_ratios_of_aggregates_are_still_supported(select):
    sql = f"""
        SELECT {select} AS "销售额"
        FROM sales_orders AS o
        WHERE o.status = 'delivered' AND {AUGUST}
    """
    assessment = assess_metric_query(sql, _contract())
    assert assessment.status == "supported", assessment.reason


def test_plain_sum_is_still_supported():
    sql = f"""
        SELECT SUM(o.total_amount) AS "销售额"
        FROM sales_orders AS o
        WHERE o.status = 'delivered' AND {AUGUST}
    """
    assert assess_metric_query(sql, _contract()).status == "supported"


def test_comparison_month_must_bound_the_time_column_not_any_column():
    # Only August is queried; '2025-07-01' sits on another column as bait.
    sql = f"""
        SELECT SUM(o.total_amount) AS "销售额"
        FROM sales_orders AS o
        WHERE o.status = 'delivered' AND {AUGUST}
          AND o.status <> '2025-07-01'
    """
    assessment = assess_metric_query(
        sql, _contract(), evaluation_scope={"period": "2025-08 compared_to 2025-07"}
    )
    assert assessment.status != "supported"


def test_two_month_comparison_on_the_time_column_is_still_supported():
    sql = """
        SELECT SUM(o.total_amount) AS "销售额"
        FROM sales_orders AS o
        WHERE o.status = 'delivered'
          AND o.order_date >= DATE '2025-07-01' AND o.order_date < DATE '2025-09-01'
    """
    assessment = assess_metric_query(
        sql, _contract(), evaluation_scope={"period": "2025-08 compared_to 2025-07"}
    )
    assert assessment.status == "supported"
