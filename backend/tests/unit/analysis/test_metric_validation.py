from app.modules.analysis.data.query_contract import QueryContract
from app.modules.analysis.metrics.metric_validation import assess_metric_query


def _revenue_contract(**overrides: object) -> QueryContract:
    values = {
        "required_concepts": ["销售额"],
        "expected_columns": ["销售额"],
        "result_kind": "aggregate",
        "metric_definition_ref": "revenue/v1",
        "time_scope_column": "sales_orders.order_date",
    }
    values.update(overrides)
    return QueryContract.model_validate(values)


def test_revenue_metric_requires_aggregate_filter_time_and_lineage() -> None:
    assessment = assess_metric_query(
        """
        SELECT SUM(o.total_amount) AS "销售额"
        FROM sales_orders AS o
        WHERE o.status = 'delivered'
          AND o.order_date >= DATE '2025-08-01'
          AND o.order_date < DATE '2025-09-01'
        """,
        _revenue_contract(),
    )

    assert assessment.status == "supported"
    assert assessment.definition is not None
    assert assessment.definition.unit == "CNY"
    assert assessment.definition.time_semantics == "business_calendar_date"
    assert set(assessment.lineage_columns) >= {
        "sales_orders.total_amount",
        "sales_orders.order_date",
        "sales_orders.status",
    }


def test_revenue_metric_rejects_missing_mandatory_delivered_filter() -> None:
    assessment = assess_metric_query(
        """
        SELECT SUM(o.total_amount) AS "销售额"
        FROM sales_orders AS o
        WHERE o.order_date >= DATE '2025-08-01'
          AND o.order_date < DATE '2025-09-01'
        """,
        _revenue_contract(),
    )

    assert assessment.status == "insufficient"
    assert "sales_orders.status = delivered" in assessment.reason


def test_metric_contract_rejects_unknown_metric_as_irrelevant() -> None:
    assessment = assess_metric_query(
        'SELECT COUNT(*) AS "广告点击率" FROM sales_orders',
        _revenue_contract(metric_definition_ref="advertising_ctr/v1"),
    )

    assert assessment.status == "irrelevant"


def test_metric_contract_rejects_multiple_sql_statements() -> None:
    assessment = assess_metric_query(
        'SELECT SUM(total_amount) AS "销售额" FROM sales_orders; SELECT 1',
        _revenue_contract(),
    )

    assert assessment.status == "irrelevant"
    assert "单条 SELECT" in assessment.reason


def test_metric_contract_requires_frozen_comparison_months_in_time_predicate() -> None:
    assessment = assess_metric_query(
        """
        SELECT SUM(o.total_amount) AS "销售额"
        FROM sales_orders AS o
        WHERE o.status = 'delivered'
          AND o.order_date >= DATE '2025-08-01'
          AND o.order_date < DATE '2025-09-01'
        """,
        _revenue_contract(),
        evaluation_scope={"period": "2025-08 compared_to 2025-07"},
    )

    assert assessment.status == "incomplete"
    assert "2025-07" in assessment.reason


def test_metric_contract_accepts_a_range_covering_frozen_comparison_months() -> None:
    assessment = assess_metric_query(
        """
        SELECT SUM(o.total_amount) AS "销售额"
        FROM sales_orders AS o
        WHERE o.status = 'delivered'
          AND o.order_date >= DATE '2025-07-01'
          AND o.order_date < DATE '2025-09-01'
        """,
        _revenue_contract(),
        evaluation_scope={"period": "2025-08 compared_to 2025-07"},
    )

    assert assessment.status == "supported"


# P0-d (audit S04-F03): wrong numbers must not reach "supported".
_AUGUST = """
  AND o.order_date >= DATE '2025-08-01'
  AND o.order_date < DATE '2025-09-01'
"""


def _order_count_contract() -> QueryContract:
    return _revenue_contract(
        required_concepts=["已交付订单数"],
        expected_columns=["已交付订单数"],
        metric_definition_ref="delivered_order_count/v1",
    )


def test_summing_order_totals_across_order_items_is_rejected() -> None:
    """Each order with 3 items would be counted 3 times."""
    assessment = assess_metric_query(
        f"""
        SELECT SUM(o.total_amount) AS "销售额"
        FROM sales_orders AS o
        JOIN sales_order_items AS i ON i.order_id = o.id
        JOIN products AS p ON p.id = i.product_id
        WHERE o.status = 'delivered' AND p.category_id = 3 {_AUGUST}
        """,
        _revenue_contract(),
    )

    assert assessment.status == "insufficient"
    assert "sales_order_items" in assessment.reason


def test_counting_orders_across_service_tickets_is_rejected() -> None:
    assessment = assess_metric_query(
        f"""
        SELECT COUNT(o.id) AS "已交付订单数"
        FROM sales_orders AS o
        JOIN service_tickets AS t ON t.order_id = o.id
        WHERE o.status = 'delivered' {_AUGUST}
        """,
        _order_count_contract(),
    )

    assert assessment.status == "insufficient"


def test_filtering_through_a_subquery_does_not_multiply_rows() -> None:
    assessment = assess_metric_query(
        f"""
        SELECT SUM(o.total_amount) AS "销售额"
        FROM sales_orders AS o
        WHERE o.status = 'delivered'
          AND o.id IN (
            SELECT i.order_id FROM sales_order_items AS i
            JOIN products AS p ON p.id = i.product_id
            WHERE p.category_id = 3
          ) {_AUGUST}
        """,
        _revenue_contract(),
    )

    assert assessment.status == "supported"


def test_joining_the_one_side_keeps_the_revenue_metric() -> None:
    assessment = assess_metric_query(
        f"""
        SELECT c.region_code, SUM(o.total_amount) AS "销售额"
        FROM sales_orders AS o
        JOIN customers AS c ON c.id = o.customer_id
        WHERE o.status = 'delivered' {_AUGUST}
        GROUP BY c.region_code
        """,
        _revenue_contract(),
    )

    assert assessment.status == "supported"


def test_count_distinct_order_id_is_accepted() -> None:
    assessment = assess_metric_query(
        f"""
        SELECT COUNT(DISTINCT o.id) AS "已交付订单数"
        FROM sales_orders AS o
        JOIN sales_order_items AS i ON i.order_id = o.id
        WHERE o.status = 'delivered' {_AUGUST}
        """,
        _order_count_contract(),
    )

    assert assessment.status == "supported"


def test_negated_status_filter_is_not_the_mandatory_filter() -> None:
    assessment = assess_metric_query(
        f"""
        SELECT SUM(o.total_amount) AS "销售额" FROM sales_orders AS o
        WHERE NOT (o.status = 'delivered') {_AUGUST}
        """,
        _revenue_contract(),
    )

    assert assessment.status == "insufficient"


def test_or_widened_status_filter_is_not_the_mandatory_filter() -> None:
    assessment = assess_metric_query(
        f"""
        SELECT SUM(o.total_amount) AS "销售额" FROM sales_orders AS o
        WHERE (o.status = 'delivered' OR o.status = 'cancelled') {_AUGUST}
        """,
        _revenue_contract(),
    )

    assert assessment.status == "insufficient"


def test_status_only_inside_a_case_expression_is_not_a_filter() -> None:
    assessment = assess_metric_query(
        """
        SELECT SUM(o.total_amount) AS "销售额",
               SUM(CASE WHEN o.status = 'delivered' THEN 1 ELSE 0 END) AS n
        FROM sales_orders AS o
        WHERE o.order_date >= DATE '2025-08-01'
          AND o.order_date < DATE '2025-09-01'
        """,
        _revenue_contract(),
    )

    assert assessment.status == "insufficient"


def test_single_value_in_list_is_the_mandatory_filter() -> None:
    assessment = assess_metric_query(
        f"""
        SELECT SUM(o.total_amount) AS "销售额" FROM sales_orders AS o
        WHERE o.status IN ('delivered') {_AUGUST}
        """,
        _revenue_contract(),
    )

    assert assessment.status == "supported"


def test_single_condition_where_is_the_mandatory_filter() -> None:
    """Recorded model SQL: gross profit with only the status filter."""
    assessment = assess_metric_query(
        """
        SELECT pc.name, SUM(soi.line_amount - soi.unit_cost * soi.quantity) AS "毛利",
               MIN(so.order_date) AS "最早订单日期"
        FROM sales_order_items soi
        JOIN sales_orders so ON soi.order_id = so.id
        JOIN products p ON soi.product_id = p.id
        JOIN product_categories pc ON p.category_id = pc.id
        WHERE so.status = 'delivered'
        GROUP BY pc.name
        """,
        _revenue_contract(
            required_concepts=["毛利"],
            expected_columns=["毛利"],
            metric_definition_ref="gross_profit/v1",
        ),
    )

    assert assessment.status == "supported"


def test_status_filter_in_the_on_of_the_metric_table_counts() -> None:
    """Recorded model SQL: customers LEFT JOIN orders ON ... AND o.status = 'delivered'."""
    assessment = assess_metric_query(
        """
        SELECT c.name, COUNT(o.id) AS "已交付订单数", MAX(o.order_date) AS "最近下单"
        FROM customers c
        LEFT JOIN sales_orders o ON o.customer_id = c.id AND o.status = 'delivered'
        WHERE c.tier IN ('key', 'strategic')
        GROUP BY c.id, c.name
        """,
        _order_count_contract(),
    )

    assert assessment.status == "supported"


def test_lookup_tables_outside_the_join_catalog_are_not_judged() -> None:
    """Recorded model SQL: regions is a lookup by region code, one row per order."""
    assessment = assess_metric_query(
        f"""
        SELECT r.name, SUM(o.total_amount) AS "销售额"
        FROM sales_orders o
        JOIN customers c ON o.customer_id = c.id
        JOIN regions r ON c.region_code = r.code
        WHERE o.status = 'delivered' {_AUGUST}
        GROUP BY r.name
        """,
        _revenue_contract(),
    )

    assert assessment.status == "supported"
