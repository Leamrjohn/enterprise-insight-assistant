from dataclasses import replace
from itertools import combinations
from types import SimpleNamespace

import pytest
from app.core.config.flags import FeatureFlags
from app.core.settings import get_settings
from app.modules.analysis.action_loop import _build_system_prompt
from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
from app.modules.analysis.data.data_agent import DataAgent
from app.modules.analysis.data.query_contract import QueryContract
from app.modules.analysis.data.sql_generation import (
    SQL_JOIN_RULE,
    build_sql_generation_system_prompt,
)
from app.modules.analysis.data.tool_agent import build_data_tool_prompt
from app.modules.analysis.metrics.metric_catalog import METRIC_DEFINITIONS
from app.modules.analysis.metrics.metric_validation import (
    assess_metric_query,
    rows_kept_once,
)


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


def test_lookup_joined_by_its_foreign_key_keeps_one_row_per_order() -> None:
    """Recorded model SQL: regions is a lookup by region code, one row per order.

    P0-d2: the snapshot's foreign key customers.region_code -> regions.code proves
    it; before, the join passed only because regions was missing from BUSINESS_JOINS.
    """
    catalog = SnapshotCatalog(
        tables={
            "sales_orders": frozenset(),
            "customers": frozenset(),
            "regions": frozenset(),
        },
        joins=frozenset(
            {
                ("sales_orders", "customer_id", "customers", "id"),
                ("customers", "region_code", "regions", "code"),
            }
        ),
    )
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
        catalog=catalog,
    )

    assert assessment.status == "supported"


# P0-d2: one-to-many joins are judged by the tenant's own foreign keys and unique
# columns, not by the hand-written demo join list.  Keys below mirror the acme demo
# database (scripts/data/generate_business_data.py).

_DEMO_FOREIGN_KEYS = frozenset(
    {
        ("sales_orders", "customer_id", "customers", "id"),
        ("sales_orders", "sales_rep_id", "employees", "id"),
        ("sales_order_items", "order_id", "sales_orders", "id"),
        ("sales_order_items", "product_id", "products", "id"),
        ("invoices", "order_id", "sales_orders", "id"),
        ("payments", "invoice_id", "invoices", "id"),
        ("shipments", "order_id", "sales_orders", "id"),
        ("returns", "order_item_id", "sales_order_items", "id"),
        ("inventory_movements", "product_id", "products", "id"),
        ("purchase_order_items", "product_id", "products", "id"),
        ("customers", "account_manager_id", "employees", "id"),
        ("employees", "cost_center_id", "cost_centers", "id"),
        ("monthly_budgets", "cost_center_id", "cost_centers", "id"),
        ("expense_entries", "cost_center_id", "cost_centers", "id"),
        ("crm_notes", "customer_id", "customers", "id"),
        ("crm_notes", "employee_id", "employees", "id"),
        ("business_documents", "related_customer_id", "customers", "id"),
        ("service_tickets", "customer_id", "customers", "id"),
        ("service_tickets", "order_id", "sales_orders", "id"),
        ("service_tickets", "product_id", "products", "id"),
    }
)
_DEMO_TABLES = {t for fk in _DEMO_FOREIGN_KEYS for t in (fk[0], fk[2])}
_DEMO_UNIQUE = frozenset(
    {(table, "id") for table in _DEMO_TABLES}
    | {("invoices", "order_id"), ("shipments", "order_id")}
)
DEMO_CATALOG = SnapshotCatalog(
    tables={table: frozenset({"id"}) for table in _DEMO_TABLES},
    joins=_DEMO_FOREIGN_KEYS,
    unique_columns=_DEMO_UNIQUE,
)


def _contract(ref: str, time_column: str) -> QueryContract:
    return QueryContract.model_validate(
        {
            "required_concepts": ["指标"],
            "expected_columns": ["指标"],
            "result_kind": "aggregate",
            "metric_definition_ref": ref,
            "time_scope_column": time_column,
        }
    )


_REV = ("revenue/v1", "sales_orders.order_date")
_CNT = ("delivered_order_count/v1", "sales_orders.order_date")
_EXP = ("expense_amount/v1", "expense_entries.expense_date")
_TIX = ("ticket_count/v1", "service_tickets.opened_date")
_W = (
    "o.status = 'delivered' AND o.order_date >= DATE '2025-01-01'"
    " AND o.order_date < DATE '2026-01-01'"
)
_S = "SELECT SUM(o.total_amount) FROM sales_orders o"
_K = "SELECT COUNT(o.id) FROM sales_orders o"
_EW = "e.expense_date >= DATE '2025-01-01'"
_TW = "t.opened_date >= DATE '2025-01-01'"

# (case, metric, sql, repeats_rows) — audit D6 adversarial set, 16 fan-out + 6 safe.
FAN_OUT_CASES = [
    (
        "rev_crm_notes_via_customer",
        _REV,
        f"{_S} JOIN customers c ON c.id = o.customer_id JOIN crm_notes n ON n.customer_id = c.id WHERE {_W}",
        True,
    ),
    (
        "rev_crm_notes_via_rep",
        _REV,
        f"{_S} JOIN employees m ON m.id = o.sales_rep_id JOIN crm_notes n ON n.employee_id = m.id WHERE {_W}",
        True,
    ),
    (
        "rev_documents_via_customer",
        _REV,
        f"{_S} JOIN customers c ON c.id = o.customer_id JOIN business_documents d ON d.related_customer_id = c.id WHERE {_W}",
        True,
    ),
    (
        "rev_returns_via_items",
        _REV,
        f"{_S} JOIN sales_order_items i ON i.order_id = o.id JOIN returns r ON r.order_item_id = i.id WHERE {_W}",
        True,
    ),
    (
        "rev_inventory_via_items",
        _REV,
        f"{_S} JOIN sales_order_items i ON i.order_id = o.id JOIN inventory_movements v ON v.product_id = i.product_id WHERE {_W}",
        True,
    ),
    (
        "rev_customers_of_manager",
        _REV,
        f"{_S} JOIN customers c ON c.id = o.customer_id JOIN employees m ON m.id = c.account_manager_id JOIN customers c2 ON c2.account_manager_id = m.id WHERE {_W}",
        True,
    ),
    (
        "rev_budget_via_rep",
        _REV,
        f"{_S} JOIN employees m ON m.id = o.sales_rep_id JOIN monthly_budgets b ON b.cost_center_id = m.cost_center_id WHERE {_W}",
        True,
    ),
    (
        "rev_tickets_via_customer",
        _REV,
        f"{_S} JOIN service_tickets t ON t.customer_id = o.customer_id WHERE {_W}",
        True,
    ),
    (
        "cnt_crm_notes_via_customer",
        _CNT,
        f"{_K} JOIN customers c ON c.id = o.customer_id JOIN crm_notes n ON n.customer_id = c.id WHERE {_W}",
        True,
    ),
    (
        "cnt_payments_via_invoice",
        _CNT,
        f"{_K} JOIN invoices iv ON iv.order_id = o.id JOIN payments p ON p.invoice_id = iv.id WHERE {_W}",
        True,
    ),
    (
        "exp_employees_via_cost_center",
        _EXP,
        f"SELECT SUM(e.amount) FROM expense_entries e JOIN cost_centers cc ON cc.id = e.cost_center_id JOIN employees m ON m.cost_center_id = cc.id WHERE {_EW}",
        True,
    ),
    (
        "exp_budgets_via_cost_center",
        _EXP,
        f"SELECT SUM(e.amount) FROM expense_entries e JOIN monthly_budgets b ON b.cost_center_id = e.cost_center_id WHERE {_EW}",
        True,
    ),
    (
        "tix_items_via_order",
        _TIX,
        f"SELECT COUNT(t.id) FROM service_tickets t JOIN sales_order_items i ON i.order_id = t.order_id WHERE {_TW}",
        True,
    ),
    (
        "tix_crm_notes_via_customer",
        _TIX,
        f"SELECT COUNT(t.id) FROM service_tickets t JOIN crm_notes n ON n.customer_id = t.customer_id WHERE {_TW}",
        True,
    ),
    (
        "tix_inventory_via_product",
        _TIX,
        f"SELECT COUNT(t.id) FROM service_tickets t JOIN inventory_movements v ON v.product_id = t.product_id WHERE {_TW}",
        True,
    ),
    (
        "tix_po_items_via_product",
        _TIX,
        f"SELECT COUNT(t.id) FROM service_tickets t JOIN purchase_order_items pi ON pi.product_id = t.product_id WHERE {_TW}",
        True,
    ),
    (
        "rev_shipments_one_to_one",
        _REV,
        f"{_S} JOIN shipments s ON s.order_id = o.id WHERE {_W}",
        False,
    ),
    (
        "rev_invoices_one_to_one",
        _REV,
        f"{_S} JOIN invoices iv ON iv.order_id = o.id WHERE {_W}",
        False,
    ),
    (
        "rev_customer_many_to_one",
        _REV,
        f"{_S} JOIN customers c ON c.id = o.customer_id WHERE {_W}",
        False,
    ),
    (
        "rev_rep_many_to_one",
        _REV,
        f"{_S} JOIN employees m ON m.id = o.sales_rep_id WHERE {_W}",
        False,
    ),
    (
        "exp_cost_center_many_to_one",
        _EXP,
        f"SELECT SUM(e.amount) FROM expense_entries e JOIN cost_centers cc ON cc.id = e.cost_center_id WHERE {_EW}",
        False,
    ),
    (
        "tix_customer_many_to_one",
        _TIX,
        f"SELECT COUNT(t.id) FROM service_tickets t JOIN customers c ON c.id = t.customer_id WHERE {_TW}",
        False,
    ),
]


@pytest.mark.parametrize(
    ("metric", "sql", "repeats_rows"),
    [case[1:] for case in FAN_OUT_CASES],
    ids=[case[0] for case in FAN_OUT_CASES],
)
def test_fan_out_is_judged_by_tenant_keys(metric, sql, repeats_rows) -> None:
    assessment = assess_metric_query(sql, _contract(*metric), catalog=DEMO_CATALOG)

    assert (assessment.status != "supported") is repeats_rows, assessment.reason


def test_old_snapshot_without_unique_columns_treats_one_to_one_as_risky() -> None:
    """Fail closed: without proof that invoices.order_id is unique, it may repeat."""
    old = SnapshotCatalog(tables=DEMO_CATALOG.tables, joins=_DEMO_FOREIGN_KEYS)
    sql = f"{_S} JOIN invoices iv ON iv.order_id = o.id WHERE {_W}"

    assessment = assess_metric_query(sql, _contract(*_REV), catalog=old)

    assert assessment.status == "insufficient"
    assert "invoices" in assessment.reason


def test_rows_kept_once_follows_only_safe_key_steps() -> None:
    aliases = {"e": "expense_entries", "cc": "cost_centers", "m": "employees"}
    equalities = [
        ("cc", "id", "e", "cost_center_id"),
        ("m", "cost_center_id", "cc", "id"),
    ]

    kept = rows_kept_once({"e"}, aliases, equalities, _DEMO_FOREIGN_KEYS, _DEMO_UNIQUE)

    # Expense -> cost centre is many-to-one; cost centre -> employees is one-to-many.
    assert kept == {"e", "cc"}


def test_rows_kept_once_needs_a_unique_child_key_to_step_down() -> None:
    aliases = {"o": "sales_orders", "iv": "invoices"}
    equalities = [("iv", "order_id", "o", "id")]

    with_unique = rows_kept_once(
        {"o"}, aliases, equalities, _DEMO_FOREIGN_KEYS, _DEMO_UNIQUE
    )
    without = rows_kept_once(
        {"o"}, aliases, equalities, _DEMO_FOREIGN_KEYS, frozenset()
    )

    assert with_unique == {"o", "iv"}
    assert without == {"o"}


def test_rows_kept_once_ignores_joins_that_are_not_a_foreign_key() -> None:
    # Two children of customers matched to each other: many-to-many.
    aliases = {"o": "sales_orders", "t": "service_tickets"}
    equalities = [("t", "customer_id", "o", "customer_id")]

    assert rows_kept_once(
        {"o"}, aliases, equalities, _DEMO_FOREIGN_KEYS, _DEMO_UNIQUE
    ) == {"o"}


def test_cte_where_satisfies_frozen_comparison_scope() -> None:
    sql = (
        "WITH jul AS ("
        "  SELECT c.id, SUM(o.total_amount) AS rev FROM sales_orders o"
        "  JOIN customers c ON c.id = o.customer_id"
        "  WHERE c.region_code = 'EAST' AND o.status = 'delivered'"
        "    AND o.order_date >= DATE '2025-07-01' AND o.order_date < DATE '2025-08-01'"
        "  GROUP BY c.id"
        "), aug AS ("
        "  SELECT c.id, SUM(o.total_amount) AS rev FROM sales_orders o"
        "  JOIN customers c ON c.id = o.customer_id"
        "  WHERE c.region_code = 'EAST' AND o.status = 'delivered'"
        "    AND o.order_date >= DATE '2025-08-01' AND o.order_date < DATE '2025-09-01'"
        "  GROUP BY c.id"
        ") SELECT jul.id, aug.rev - jul.rev FROM jul FULL OUTER JOIN aug ON aug.id = jul.id"
    )
    assessment = assess_metric_query(
        sql,
        _contract(*_REV),
        evaluation_scope={
            "period": "2025-08 compared_to 2025-07",
            "entities": ["华东"],
        },
        catalog=DEMO_CATALOG,
    )
    assert assessment.status == "supported", assessment.reason


def test_cte_where_still_rejects_missing_month_or_unfiltered_second_cte() -> None:
    missing_month = (
        "WITH jul AS ("
        "  SELECT c.id, SUM(o.total_amount) AS rev FROM sales_orders o"
        "  JOIN customers c ON c.id = o.customer_id"
        "  WHERE o.status = 'delivered' AND o.order_date >= DATE '2025-07-01'"
        "    AND o.order_date < DATE '2025-08-01' GROUP BY c.id"
        ") SELECT id, rev FROM jul"
    )
    assert (
        assess_metric_query(
            missing_month,
            _contract(*_REV),
            evaluation_scope={"period": "2025-08 compared_to 2025-07", "entities": []},
            catalog=DEMO_CATALOG,
        ).status
        == "incomplete"
    )

    unfiltered_second = (
        "WITH jul AS ("
        "  SELECT c.id, SUM(o.total_amount) AS rev FROM sales_orders o"
        "  JOIN customers c ON c.id = o.customer_id"
        "  WHERE o.status = 'delivered' AND o.order_date >= DATE '2025-07-01'"
        "    AND o.order_date < DATE '2025-08-01' GROUP BY c.id"
        "), aug AS ("
        "  SELECT c.id, SUM(o.total_amount) AS rev FROM sales_orders o"
        "  JOIN customers c ON c.id = o.customer_id"
        "  WHERE o.order_date >= DATE '2025-08-01' AND o.order_date < DATE '2025-09-01'"
        "  GROUP BY c.id"
        ") SELECT jul.id, aug.rev - jul.rev FROM jul JOIN aug ON aug.id = jul.id"
    )
    assert (
        assess_metric_query(
            unfiltered_second,
            _contract(*_REV),
            evaluation_scope={"period": "2025-08 compared_to 2025-07", "entities": []},
            catalog=DEMO_CATALOG,
        ).status
        == "insufficient"
    )


def test_conditional_sum_case_accepts_null_else_and_rejects_else_zero() -> None:
    good = (
        "SELECT c.name,"
        " SUM(CASE WHEN o.order_date >= DATE '2025-07-01' AND o.order_date < DATE '2025-08-01'"
        " THEN o.total_amount END) AS jul_rev,"
        " SUM(CASE WHEN o.order_date >= DATE '2025-08-01' AND o.order_date < DATE '2025-09-01'"
        " THEN o.total_amount ELSE NULL END) AS aug_rev"
        " FROM sales_orders o JOIN customers c ON c.id = o.customer_id"
        " WHERE o.status = 'delivered' AND o.order_date >= DATE '2025-07-01'"
        "   AND o.order_date < DATE '2025-09-01' GROUP BY c.name"
    )
    assert (
        assess_metric_query(
            good,
            _contract(*_REV),
            evaluation_scope={"period": "2025-08 compared_to 2025-07", "entities": []},
            catalog=DEMO_CATALOG,
        ).status
        == "supported"
    )

    bad_else_zero = good.replace("ELSE NULL", "ELSE 0")
    assert (
        assess_metric_query(
            bad_else_zero,
            _contract(*_REV),
            evaluation_scope={"period": "2025-08 compared_to 2025-07", "entities": []},
            catalog=DEMO_CATALOG,
        ).status
        == "insufficient"
    )


def test_narrow_single_table_cte_pk_passthrough_and_anti_spoofing() -> None:
    good = (
        "WITH top_orders AS ("
        "  SELECT o.id, o.customer_id, o.total_amount FROM sales_orders o"
        "  WHERE o.status = 'delivered' AND o.order_date >= DATE '2025-01-01'"
        "    AND o.order_date < DATE '2026-01-01'"
        "  ORDER BY o.total_amount DESC LIMIT 20"
        ") SELECT c.region_code, COUNT(t.id) FROM top_orders t"
        " JOIN customers c ON c.id = t.customer_id GROUP BY c.region_code"
    )
    assert (
        assess_metric_query(good, _contract(*_CNT), catalog=DEMO_CATALOG).status
        == "supported"
    )

    outer_fanout = (
        "WITH top_orders AS ("
        "  SELECT o.id, o.customer_id FROM sales_orders o"
        "  WHERE o.status = 'delivered' AND o.order_date >= DATE '2025-01-01'"
        "  LIMIT 20"
        ") SELECT COUNT(t.id) FROM top_orders t"
        " JOIN sales_order_items i ON i.order_id = t.id"
    )
    assert (
        assess_metric_query(outer_fanout, _contract(*_CNT), catalog=DEMO_CATALOG).status
        == "insufficient"
    )

    spoofed_fk = (
        "WITH bad AS ("
        "  SELECT o.id, o.sales_rep_id AS customer_id FROM sales_orders o"
        "  WHERE o.status = 'delivered' AND o.order_date >= DATE '2025-01-01'"
        "  LIMIT 20"
        ") SELECT c.region_code, COUNT(b.id) FROM bad b"
        " JOIN customers c ON c.id = b.customer_id GROUP BY c.region_code"
    )
    assert (
        assess_metric_query(spoofed_fk, _contract(*_CNT), catalog=DEMO_CATALOG).status
        == "insufficient"
    )


def _counted_cte(select: str, tail: str = "", count: str = "COUNT(t.id)") -> str:
    return (
        f"WITH t AS (SELECT {select} FROM sales_orders o WHERE {_W}{tail})"
        f" SELECT {count} FROM t"
    )


# PostgreSQL runs unnest() in the SELECT list, GROUP BY or ORDER BY once per row, and
# several grouping sets give one order several rows.
@pytest.mark.parametrize(
    "sql",
    [
        _counted_cte("o.id, unnest(ARRAY[1, 2]) AS u"),
        _counted_cte("o.id, unnest(ARRAY[1, 2]) + 1 AS u"),
        _counted_cte("o.id", " GROUP BY o.id, unnest(ARRAY[1, 2])"),
        _counted_cte("o.id", " ORDER BY unnest(ARRAY[1, 2])"),
        _counted_cte("o.id", " GROUP BY GROUPING SETS ((o.id), (o.id, o.customer_id))"),
        _counted_cte("o.id", " GROUP BY o.id, CUBE (o.customer_id)"),
        _counted_cte("o.id", " GROUP BY o.id, ROLLUP (o.customer_id)"),
        (
            "WITH t AS (SELECT o.id, unnest(ARRAY[1, 2]) AS u FROM sales_orders o"
            f" WHERE {_W}) SELECT COUNT(o.id) FROM sales_orders o"
            " JOIN invoices iv ON iv.order_id = o.id JOIN t ON t.id = iv.order_id"
            f" WHERE {_W}"
        ),
        (
            f"WITH t AS (SELECT o.id FROM sales_orders o WHERE {_W}) SELECT"
            f" (WITH t AS (SELECT o.id, unnest(ARRAY[1, 2]) AS u FROM sales_orders o"
            f" WHERE {_W}) SELECT COUNT(t.id) FROM t)"
        ),
        f"{_K} WHERE {_W} GROUP BY unnest(ARRAY[1, 1])",
    ],
    ids=[
        "select_list",
        "inside_an_expression",
        "group_by",
        "order_by",
        "grouping_sets",
        "cube",
        "rollup",
        "joined_beside_the_orders",
        "nested_with_reuses_the_name",
        "grouped_beside_the_count",
    ],
)
def test_counting_rows_that_unnest_or_grouping_sets_repeat_is_rejected(sql) -> None:
    assessment = assess_metric_query(sql, _contract(*_CNT), catalog=DEMO_CATALOG)

    assert assessment.status == "insufficient", assessment.reason


@pytest.mark.parametrize(
    "sql",
    [
        _counted_cte("o.id", " GROUP BY o.id"),
        _counted_cte("o.id", " AND o.customer_id IN (SELECT unnest(ARRAY[1, 2]))"),
        _counted_cte(
            "o.id, unnest(ARRAY[1, 2]) AS u", count="COUNT(DISTINCT t.id) AS n"
        ),
        f"SELECT o.status, COUNT(o.id) FROM sales_orders o WHERE {_W} GROUP BY ROLLUP (o.status)",
    ],
    ids=["grouped_by_key", "unnest_only_filters", "count_distinct", "subtotals"],
)
def test_counting_each_order_once_beside_unnest_or_groups_passes(sql) -> None:
    assessment = assess_metric_query(sql, _contract(*_CNT), catalog=DEMO_CATALOG)

    assert assessment.status == "supported", assessment.reason


@pytest.mark.parametrize(
    "sql",
    [
        (
            "WITH d AS (SELECT o.id FROM sales_orders o"
            " WHERE o.order_date >= DATE '2025-07-01' AND o.order_date < DATE '2025-09-01')"
            " SELECT SUM(o.total_amount) FROM sales_orders o WHERE o.status = 'delivered'"
        ),
        (
            "WITH d AS (SELECT o.id FROM sales_orders o"
            " WHERE o.order_date >= DATE '2025-07-01' AND o.order_date < DATE '2025-09-01')"
            " SELECT SUM(o.total_amount) FROM sales_orders o"
            " WHERE o.status = 'delivered' AND o.order_date >= DATE '2020-01-01'"
        ),
        (
            "WITH a AS (SELECT SUM(o.total_amount) AS r FROM sales_orders o"
            " WHERE o.status = 'delivered' AND o.order_date >= DATE '2025-07-01'),"
            " b AS (SELECT SUM(o.total_amount) AS r FROM sales_orders o"
            " WHERE o.status = 'delivered' AND o.order_date >= DATE '2025-08-01'"
            " AND o.order_date < DATE '2025-09-01')"
            " SELECT a.r, b.r FROM a CROSS JOIN b"
        ),
    ],
    ids=[
        "decoy_cte_without_main_time_filter",
        "decoy_cte_with_unbounded_main_time_filter",
        "unbounded_first_metric_cte",
    ],
)
def test_decoy_and_unbounded_ctes_cannot_bypass_comparison_scope(sql: str) -> None:
    assessment = assess_metric_query(
        sql,
        _contract(*_REV),
        evaluation_scope={"period": "2025-08 compared_to 2025-07", "entities": []},
        catalog=DEMO_CATALOG,
    )
    assert assessment.status == "incomplete", assessment.reason


@pytest.mark.parametrize(
    ("other", "reason"),
    [
        (
            f"{_S} JOIN sales_order_items i ON i.order_id = o.id WHERE {_W}",
            "sales_order_items",
        ),
        (
            f"{_S} WHERE o.order_date >= DATE '2025-08-01'",
            "sales_orders.status = delivered",
        ),
    ],
    ids=["fan_out", "missing_filter"],
)
def test_one_honest_occurrence_does_not_cover_a_wrong_one(other, reason) -> None:
    honest = f"{_S} WHERE {_W}"

    def assess(first: str, second: str):
        return assess_metric_query(
            f"SELECT ({first}) AS a, ({second}) AS b",
            _contract(*_REV),
            catalog=DEMO_CATALOG,
        )

    assert assess(honest, honest).status == "supported"
    for assessment in (assess(honest, other), assess(other, honest)):
        assert assessment.status == "insufficient"
        assert reason in assessment.reason


# (declared metric, its aggregate, FROM and WHERE) for queries showing a second figure.
_GROSS = (
    ("gross_profit/v1", "sales_orders.order_date"),
    "SUM(i.line_amount - i.unit_cost * i.quantity)",
    f"sales_orders o JOIN sales_order_items i ON i.order_id = o.id WHERE {_W}",
)
_SALES = (
    _REV,
    "SUM(o.total_amount)",
    f"sales_orders o JOIN customers c ON c.id = o.customer_id WHERE {_W}",
)
_ORDERS = (
    ("purchase_order_count/v1", "purchase_orders.order_date"),
    "COUNT(p.id)",
    "purchase_orders p WHERE p.order_date >= DATE '2025-01-01'",
)


def _assess_with(query: tuple, figure: str):
    metric, aggregate, source = query
    return assess_metric_query(
        f"SELECT {aggregate} AS a, {figure} AS b FROM {source}",
        _contract(*metric),
        catalog=DEMO_CATALOG,
    )


@pytest.mark.parametrize(
    ("query", "figure"),
    [
        # Tasks 1778 and 5137: order totals summed once per order line.
        (_GROSS, "SUM(o.total_amount)"),
        (_GROSS, "SUM(i.line_amount) / NULLIF(SUM(o.total_amount), 0)"),
        (_GROSS, "COUNT(o.id)"),
        (_ORDERS, "SUM(p.total_cost) * 2"),
        (_ORDERS, "SUM(p.total_cost * 2)"),
        (_ORDERS, "SUM(p.total_cost) FILTER (WHERE p.status = 'x')"),
        (_ORDERS, "COALESCE(SUM(p.total_cost), 0)"),
        (_ORDERS, "SUM(CASE WHEN p.status = 'x' THEN p.total_cost ELSE 0 END)"),
        (_SALES, "COUNT(CASE WHEN c.region_code = 'EAST' THEN o.id END) * 2"),
        (_SALES, "COALESCE(COUNT(CASE WHEN c.region_code = 'EAST' THEN o.id END), 0)"),
        # Scaling by 100 is only a percentage when it divides by another aggregate.
        (_ORDERS, "SUM(p.total_cost) * 100"),
        (_ORDERS, "SUM(p.total_cost) * 100.0 / 7"),
        (_ORDERS, "COUNT(p.id) / (SUM(p.total_cost) * 100)"),
        # A period split must use the figure's own business date.
        (
            _SALES,
            "(SELECT SUM(r.refund_amount) FILTER (WHERE r.id > 5) FROM returns r)",
        ),
    ],
)
def test_undeclared_aggregate_with_a_wrong_number_is_rejected(query, figure) -> None:
    assessment = _assess_with(query, figure)

    assert assessment.status == "insufficient"
    assert "未声明" in assessment.reason


@pytest.mark.parametrize(
    ("query", "figure"),
    [
        (_ORDERS, "SUM(p.total_cost)"),
        (_ORDERS, "AVG(p.total_cost)"),
        (_ORDERS, "SUM(p.total_cost) FILTER (WHERE p.order_date >= DATE '2025-06-01')"),
        (
            _SALES,
            (
                "(SELECT SUM(r.refund_amount) FILTER"
                " (WHERE r.return_date >= DATE '2025-08-01') FROM returns r)"
            ),
        ),
        (_SALES, "SUM(o.total_amount) / NULLIF(COUNT(o.id), 0)"),
        (_GROSS, "COUNT(DISTINCT o.id)"),
        # A conditional count is its own figure, not a rewritten metric.
        (_SALES, "COUNT(CASE WHEN c.region_code = 'EAST' THEN o.id END)"),
        (_SALES, "COUNT(o.id) FILTER (WHERE c.region_code = 'EAST')"),
        (
            _SALES,
            (
                "ROUND(COUNT(CASE WHEN c.region_code = 'EAST' THEN o.id END) * 100.0"
                " / NULLIF(COUNT(o.id), 0), 2)"
            ),
        ),
        (_SALES, "COUNT(CASE WHEN c.region_code = 'EAST' THEN 1 END)"),
        # More than one column: cost is a different figure.
        (_GROSS, "SUM(i.unit_cost * i.quantity)"),
        # COUNT(*) counts order lines here; a label calling them orders is not caught.
        (_GROSS, "COUNT(*)"),
        (_SALES, "COUNT(*)"),
        (
            _ORDERS,
            (
                "(SELECT COUNT(*) FROM customers c"
                " JOIN sales_orders o ON o.customer_id = c.id)"
            ),
        ),
        # A threshold in WHERE is never shown to the user.
        (
            _SALES,
            (
                "(SELECT MAX(p.id) FROM purchase_orders p WHERE p.total_cost >"
                " (SELECT AVG(q.total_cost) * 2 FROM purchase_orders q))"
            ),
        ),
    ],
)
def test_undeclared_aggregate_with_a_right_number_is_kept(query, figure) -> None:
    assessment = _assess_with(query, figure)

    assert assessment.status == "supported", assessment.reason


def test_a_long_undeclared_aggregate_keeps_the_advice_readable() -> None:
    long_case = " ".join(f"WHEN o.id = {n} THEN o.total_amount" for n in range(50))

    assessment = _assess_with(_GROSS, f"AVG(CASE {long_case} END + o.discount_amount)")

    assert assessment.status == "insufficient"
    assert len(assessment.reason) < 300
    assert assessment.reason.endswith("请先汇总再关联。")


# One query may declare up to three registered metrics sharing a time column.
_PURCHASES = "purchase_order_count/v1,purchase_order_amount/v1"
_PO_DATE = "purchase_orders.order_date"
_PO_SQL = (
    "SELECT COUNT(p.id) AS a, SUM(p.total_cost) AS b FROM purchase_orders p"
    " WHERE p.order_date >= DATE '2025-01-01'"
)
_ORDER_TRIO = "delivered_order_count/v1,revenue/v1,avg_order_amount/v1"
_SO_DATE = "sales_orders.order_date"
_SO_WHERE = "WHERE o.status = 'delivered' AND o.order_date >= DATE '2025-01-01'"


def _assess_declared(reference: str, time_column: str, sql: str):
    contract = QueryContract(
        required_concepts=["指标"],
        expected_columns=["a"],
        result_kind="aggregate",
        metric_definition_ref=reference,
        time_scope_column=time_column,
    )
    return assess_metric_query(sql, contract, catalog=DEMO_CATALOG)


def _recorded(assessment) -> dict:
    other = SimpleNamespace(status="supported", reason="ok", model_dump=dict)
    return DataAgent._build_evidence(
        sql="SELECT 1",
        purpose="p",
        contract=None,
        columns=[],
        rows=[],
        assessment=other,
        claim_assessment=other,
        metric_assessment=assessment,
    )["metric_assessment"]


@pytest.mark.parametrize(
    "reference",
    [
        _PURCHASES,
        "purchase_order_amount/v1, purchase_order_count/v1",
        "purchase_order_amount/v1、purchase_order_count/v1",
    ],
)
def test_two_metrics_are_recorded_in_one_spelling(reference) -> None:
    assessment = _assess_declared(reference, _PO_DATE, _PO_SQL)

    assert assessment.status == "supported", assessment.reason
    assert assessment.definition is None
    recorded = _recorded(assessment)
    assert recorded["metric_definition_ref"] == (
        "purchase_order_amount/v1,purchase_order_count/v1"
    )
    # An amount and a count share no unit.
    assert recorded["unit"] is None
    assert recorded["time_column"] == _PO_DATE
    assert recorded["time_semantics"] == "business_calendar_date"


def test_metrics_with_one_unit_keep_it() -> None:
    assessment = _assess_declared(
        "revenue/v1,avg_order_amount/v1",
        _SO_DATE,
        "SELECT SUM(o.total_amount) AS a, AVG(o.total_amount) AS b"
        f" FROM sales_orders o {_SO_WHERE}",
    )

    assert assessment.status == "supported", assessment.reason
    assert _recorded(assessment)["unit"] == "CNY"


def test_three_metrics_are_supported() -> None:
    assessment = _assess_declared(
        _ORDER_TRIO,
        _SO_DATE,
        "SELECT COUNT(o.id) AS a, SUM(o.total_amount) AS b, AVG(o.total_amount) AS c"
        f" FROM sales_orders o {_SO_WHERE}",
    )

    assert assessment.status == "supported", assessment.reason
    assert len(assessment.definitions) == 3


@pytest.mark.parametrize("reference", ["revenue/v1", "revenue/v1,revenue/v1"])
def test_one_metric_is_recorded_as_before(reference) -> None:
    assessment = _assess_declared(
        reference,
        _SO_DATE,
        f"SELECT SUM(o.total_amount) AS a FROM sales_orders o {_SO_WHERE}",
    )

    assert assessment.definition is METRIC_DEFINITIONS["revenue/v1"]
    assert assessment.definitions == ()
    recorded = _recorded(assessment)
    assert recorded["metric_definition_ref"] == "revenue/v1"
    assert recorded["unit"] == "CNY"
    assert recorded["time_column"] == _SO_DATE


@pytest.mark.parametrize(
    ("reference", "time_column", "sql", "reason"),
    [
        # The second metric is missing, rewritten, repeated or unfiltered.
        (_PURCHASES, _PO_DATE, _PO_SQL.replace("SUM(", "MAX("), "未按指标定义聚合"),
        (_PURCHASES, _PO_DATE, _PO_SQL.replace("cost)", "cost) * 2"), "改写"),
        (
            "gross_profit/v1,revenue/v1",
            _SO_DATE,
            (
                "SELECT SUM(i.line_amount - i.unit_cost * i.quantity) AS a,"
                " SUM(o.total_amount) AS b FROM sales_orders o"
                f" JOIN sales_order_items i ON i.order_id = o.id {_SO_WHERE}"
            ),
            "重复计算",
        ),
        (
            _ORDER_TRIO,
            _SO_DATE,
            (
                "SELECT COUNT(o.id) AS a, SUM(o.total_amount) AS b,"
                " AVG(o.total_amount) AS c FROM sales_orders o"
                " WHERE o.order_date >= DATE '2025-01-01'"
            ),
            "缺少指标定义要求的筛选",
        ),
        # Both must use the contract's time column.
        (
            "invoice_amount/v1,payment_amount/v1",
            "invoices.invoice_date",
            (
                "SELECT SUM(v.invoice_amount) AS a, (SELECT SUM(p.amount) FROM payments p) AS b"
                " FROM invoices v WHERE v.invoice_date >= DATE '2025-01-01'"
            ),
            "时间列",
        ),
        (f"{_PURCHASES},unknown/v1", _PO_DATE, _PO_SQL, "未注册"),
        ("purchase_order_count/v1 与 采购金额", _PO_DATE, _PO_SQL, "未注册"),
        ("purchase_order_count/v1,", _PO_DATE, _PO_SQL, "逗号"),
        (",purchase_order_count/v1", _PO_DATE, _PO_SQL, "逗号"),
        # The limit counts repeats.
        ("revenue/v1," * 3 + "revenue/v1", _SO_DATE, _PO_SQL, "逗号"),
    ],
)
def test_several_metrics_pass_only_when_each_one_does(
    reference, time_column, sql, reason
) -> None:
    assessment = _assess_declared(reference, time_column, sql)

    assert assessment.status in ("insufficient", "irrelevant")
    assert reason in assessment.reason


def test_any_three_combinable_references_fit_the_contract() -> None:
    limit = next(
        item.max_length
        for item in QueryContract.model_fields["metric_definition_ref"].metadata
        if hasattr(item, "max_length")
    )
    for trio in combinations(METRIC_DEFINITIONS.values(), 3):
        if len({metric.time_column for metric in trio}) == 1:
            assert len(", ".join(metric.reference for metric in trio)) <= limit


@pytest.mark.parametrize(
    ("flag", "hint"),
    [
        (
            "sql_multi_metric_enabled",
            "需要多个指标时用英文逗号分隔，最多 3 个，且业务时间列必须相同。",
        ),
        ("sql_join_rules_enabled", SQL_JOIN_RULE),
    ],
)
@pytest.mark.parametrize(
    "build",
    [
        lambda: build_sql_generation_system_prompt(DEMO_CATALOG),
        lambda: build_data_tool_prompt(DEMO_CATALOG),
        lambda: _build_system_prompt(
            catalog=DEMO_CATALOG, seeded_tables=set(), has_documents=False
        ),
    ],
)
def test_prompts_carry_a_rule_only_when_enabled(monkeypatch, build, flag, hint) -> None:
    assert FeatureFlags.model_fields[flag].default is False
    monkeypatch.setattr(get_settings(), flag, False)
    off = build()
    monkeypatch.setattr(get_settings(), flag, True)
    on = build()

    assert hint not in off
    assert on.replace(hint, "") == off
    assert on != off


@pytest.mark.parametrize(
    "sql",
    [
        # Each figure summed on its own table.
        (
            f"SELECT (SELECT {_GROSS[1]} FROM {_GROSS[2]}) AS a,"
            f" (SELECT SUM(o.total_amount) FROM sales_orders o WHERE {_W}) AS b"
        ),
        # Grouped, each figure in its own CTE, joined without aggregating again.
        (
            f"WITH g AS (SELECT o.customer_id, {_GROSS[1]} AS v FROM {_GROSS[2]}"
            " GROUP BY o.customer_id), r AS (SELECT o.customer_id,"
            f" SUM(o.total_amount) AS v FROM sales_orders o WHERE {_W}"
            " GROUP BY o.customer_id) SELECT g.v / NULLIF(r.v, 0) AS a"
            " FROM g JOIN r ON r.customer_id = g.customer_id"
        ),
        # The detail table only filters.
        (
            "SELECT SUM(o.total_amount) AS a FROM sales_orders o"
            f" WHERE {_W} AND EXISTS"
            " (SELECT 1 FROM sales_order_items i WHERE i.order_id = o.id)"
        ),
    ],
)
def test_sql_written_as_the_join_rule_advises_passes(sql) -> None:
    metric = _GROSS[0] if "line_amount" in sql else _REV

    assessment = assess_metric_query(sql, _contract(*metric), catalog=DEMO_CATALOG)

    assert assessment.status == "supported", assessment.reason


@pytest.mark.parametrize(
    "sql",
    [
        f"SELECT SUM(o.total_amount) FROM (sales_orders o JOIN sales_order_items i ON i.order_id = o.id) WHERE {_W}",
        f"SELECT SUM(o.total_amount) FROM (((sales_orders o JOIN sales_order_items i ON i.order_id = o.id))) WHERE {_W}",
        (
            "SELECT SUM(o.total_amount) FROM sales_orders o"
            " JOIN (customers c JOIN crm_notes n ON n.customer_id = c.id)"
            f" ON c.id = o.customer_id WHERE {_W}"
        ),
        (
            "SELECT SUM(o.total_amount)"
            " FROM (sales_orders o JOIN customers c ON c.id = o.customer_id)"
            f" JOIN sales_order_items i ON i.order_id = o.id WHERE {_W}"
        ),
        (
            "SELECT SUM(o.total_amount)"
            " FROM (customers c JOIN crm_notes n ON n.customer_id = c.id)"
            f" JOIN sales_orders o ON o.customer_id = c.id WHERE {_W}"
        ),
        (
            "SELECT SUM(o.total_amount) FROM ("
            "(sales_orders o JOIN customers c ON c.id = o.customer_id)"
            " JOIN (sales_order_items i JOIN products p ON p.id = i.product_id)"
            f" ON i.order_id = o.id) WHERE {_W}"
        ),
        (
            "SELECT SUM(o.total_amount) FROM sales_orders o"
            " JOIN (SELECT order_id FROM sales_order_items) i ON i.order_id = o.id"
            f" WHERE {_W}"
        ),
        (
            "SELECT SUM(o.total_amount) FROM sales_orders o"
            f" JOIN unnest(ARRAY[1, 2]) AS u(x) ON TRUE WHERE {_W}"
        ),
        (
            "SELECT SUM(o.total_amount) FROM sales_orders o"
            f" JOIN sales_orders o2 ON o2.customer_id = o.customer_id WHERE {_W}"
        ),
        (
            "SELECT SUM(o.total_amount) FROM sales_orders o"
            " JOIN customers c ON TRUE"
            " LEFT JOIN invoices iv ON iv.order_id = o.id AND c.id = o.customer_id"
            f" WHERE {_W}"
        ),
    ],
    ids=[
        "single_parens",
        "nested_parens",
        "mixed_right_parens",
        "mixed_left_parens_target_inside",
        "mixed_left_parens_fanout_inside",
        "both_sides_nested_parens",
        "derived_table_join",
        "unnest_join",
        "self_join_fanout",
        "outer_join_on_cannot_rescue_preserved_side",
    ],
)
def test_nested_and_non_table_joins_cannot_bypass_fan_out_check(sql: str) -> None:
    assessment = assess_metric_query(sql, _contract(*_REV), catalog=DEMO_CATALOG)

    assert assessment.status == "insufficient", assessment.reason
    assert "重复计算" in assessment.reason


@pytest.mark.parametrize(
    "sql",
    [
        (
            "SELECT SUM(o.total_amount)"
            " FROM (sales_orders o JOIN customers c ON c.id = o.customer_id)"
            f" WHERE {_W}"
        ),
        (
            "SELECT SUM(o.total_amount) FROM ("
            "(sales_orders o JOIN customers c ON c.id = o.customer_id)"
            " JOIN shipments s ON s.order_id = o.id)"
            f" WHERE {_W}"
        ),
        (
            "SELECT SUM(o.total_amount)"
            " FROM (sales_orders o JOIN customers c ON c.id = o.customer_id)"
            " JOIN shipments s ON s.order_id = o.id"
            f" WHERE {_W}"
        ),
    ],
    ids=[
        "single_parens_many_to_one",
        "nested_parens_many_to_one_and_one_to_one",
        "mixed_parens_safe_joins",
    ],
)
def test_safe_key_joins_inside_parentheses_still_pass(sql: str) -> None:
    assessment = assess_metric_query(sql, _contract(*_REV), catalog=DEMO_CATALOG)

    assert assessment.status == "supported", assessment.reason


def test_undeclared_aggregate_checks_see_tables_inside_parenthesized_joins() -> None:
    rewritten_in_parens = (
        "SELECT SUM(o.total_amount) AS a,"
        " (SELECT SUM(iv.invoice_amount * 2)"
        "  FROM (invoices iv JOIN sales_orders o2 ON o2.id = iv.order_id)"
        "  JOIN customers c ON c.id = o2.customer_id) AS b"
        f" FROM sales_orders o WHERE {_W}"
    )
    assessment = assess_metric_query(
        rewritten_in_parens, _contract(*_REV), catalog=DEMO_CATALOG
    )
    assert assessment.status == "insufficient", assessment.reason
    assert "未声明" in assessment.reason

    repeated_in_parens = (
        "SELECT SUM(i.line_amount - i.unit_cost * i.quantity) AS a,"
        " SUM(o.total_amount) AS b"
        f" FROM (sales_orders o JOIN sales_order_items i ON i.order_id = o.id) WHERE {_W}"
    )
    repeated_assessment = assess_metric_query(
        repeated_in_parens, _contract(*_GROSS[0]), catalog=DEMO_CATALOG
    )
    assert repeated_assessment.status == "insufficient", repeated_assessment.reason
    assert "未声明" in repeated_assessment.reason


def test_cte_passthrough_rejects_parenthesized_outer_and_inner_fanout() -> None:
    outer_paren = (
        "WITH top_orders AS ("
        "  SELECT o.id, o.customer_id FROM sales_orders o"
        f"  WHERE {_W} LIMIT 20"
        ") SELECT COUNT(t.id) FROM (top_orders t"
        " JOIN sales_order_items i ON i.order_id = t.id)"
    )
    inner_paren = (
        "WITH bad_orders AS ("
        "  SELECT o.id FROM (sales_orders o"
        "  JOIN sales_order_items i ON i.order_id = o.id)"
        f"  WHERE {_W}"
        ") SELECT COUNT(t.id) FROM bad_orders t"
    )
    outer_assessment = assess_metric_query(
        outer_paren, _contract(*_CNT), catalog=DEMO_CATALOG
    )
    assert outer_assessment.status == "insufficient", outer_assessment.reason
    assert "sales_order_items" in outer_assessment.reason
    assert "重复计算" in outer_assessment.reason

    inner_assessment = assess_metric_query(
        inner_paren, _contract(*_CNT), catalog=DEMO_CATALOG
    )
    assert inner_assessment.status == "insufficient", inner_assessment.reason


@pytest.mark.parametrize(
    ("metric", "sql"),
    [
        (
            _GROSS[0],
            (
                "SELECT SUM(i.line_amount - i.unit_cost * i.quantity)"
                " FROM sales_orders o"
                " JOIN employees e ON TRUE"
                " LEFT JOIN customers c ON c.id = o.customer_id AND c.account_manager_id = e.id"
                f" JOIN sales_order_items i ON i.order_id = o.id WHERE {_W}"
            ),
        ),
        (
            _GROSS[0],
            (
                "SELECT SUM(i.line_amount - i.unit_cost * i.quantity)"
                " FROM sales_order_items i"
                " JOIN ((sales_orders o JOIN employees e ON TRUE)"
                " LEFT JOIN customers c ON c.id = o.customer_id AND c.account_manager_id = e.id)"
                f" ON o.id = i.order_id WHERE {_W}"
            ),
        ),
        (
            _GROSS[0],
            (
                "SELECT SUM(i.line_amount - i.unit_cost * i.quantity)"
                " FROM ((sales_orders o JOIN employees e ON TRUE)"
                " LEFT JOIN customers c1 ON c1.id = o.customer_id AND c1.account_manager_id = e.id"
                " LEFT JOIN customers c2 ON c2.id = o.customer_id AND c2.account_manager_id = e.id)"
                f" JOIN sales_order_items i ON i.order_id = o.id WHERE {_W}"
            ),
        ),
        (
            _REV,
            (
                "SELECT SUM(o.total_amount)"
                " FROM (SELECT o.total_amount, o.status, o.order_date"
                " FROM sales_orders o JOIN sales_order_items i ON i.order_id = o.id) o"
                f" WHERE {_W}"
            ),
        ),
        (
            _CNT,
            (
                "SELECT COUNT(o.id)"
                " FROM (SELECT o.id, o.status, o.order_date"
                " FROM sales_orders o JOIN sales_order_items i ON i.order_id = o.id) o"
                f" WHERE {_W}"
            ),
        ),
        (
            _REV,
            (
                "SELECT SUM(sales_orders.total_amount)"
                " FROM (SELECT o.total_amount, o.status, o.order_date"
                " FROM sales_orders o JOIN sales_order_items i ON i.order_id = o.id) sales_orders"
                " WHERE sales_orders.status = 'delivered'"
                " AND sales_orders.order_date >= DATE '2025-01-01'"
                " AND sales_orders.order_date < DATE '2026-01-01'"
            ),
        ),
        (
            _REV,
            (
                "SELECT SUM(total_amount)"
                " FROM (SELECT o.total_amount, o.status, o.order_date"
                " FROM sales_orders o JOIN sales_order_items i ON i.order_id = o.id) sales_orders"
                " WHERE status = 'delivered'"
                " AND order_date >= DATE '2025-01-01'"
                " AND order_date < DATE '2026-01-01'"
            ),
        ),
        (
            _REV,
            (
                "SELECT SUM(o.total_amount), SUM(i.q)"
                " FROM sales_orders o"
                " JOIN (SELECT customer_id, COUNT(*) q FROM service_tickets GROUP BY customer_id) i"
                f" ON i.customer_id = o.customer_id WHERE {_W}"
            ),
        ),
        (
            _REV,
            (
                "SELECT SUM(o.total_amount), SUM(t.total)"
                " FROM sales_orders o"
                f" CROSS JOIN (SELECT SUM(o.total_amount) AS total FROM sales_orders o WHERE {_W}) t"
                f" WHERE {_W}"
            ),
        ),
        (
            _REV,
            (
                "SELECT SUM(o.total_amount) FROM (sales_order_items o"
                f" JOIN sales_orders o ON o.id = o.order_id) WHERE {_W}"
            ),
        ),
        (
            ("payment_amount/v1", "payments.payment_date"),
            (
                "SELECT SUM(p.amount) FROM payments p"
                " LEFT JOIN ((invoices iv LEFT JOIN shipments s ON TRUE)"
                " FULL JOIN sales_orders o ON s.order_id = o.id AND iv.order_id = o.id)"
                " ON p.invoice_id = iv.id"
                " WHERE p.payment_date >= DATE '2025-01-01'"
            ),
        ),
    ],
    ids=[
        "outer_join_preserved_side_flat_later_target",
        "outer_join_preserved_side_nested_later_target",
        "two_outer_joins_cannot_cross_validate_preserved_side",
        "derived_table_reusing_inner_alias_sum",
        "derived_table_reusing_inner_alias_count",
        "derived_table_named_after_table_qualified",
        "derived_table_named_after_table_unqualified",
        "grouped_derived_table_summed_across_many_orders",
        "one_row_derived_table_summed_across_many_orders",
        "duplicate_alias_shadowing",
        "full_join_inside_nullable_side_of_left_join",
    ],
)
def test_outer_join_and_derived_alias_shadowing_are_rejected(
    metric: tuple[str, str], sql: str
) -> None:
    assessment = assess_metric_query(sql, _contract(*metric), catalog=DEMO_CATALOG)

    assert assessment.status == "insufficient", assessment.reason


@pytest.mark.parametrize(
    ("metric", "sql"),
    [
        (
            ("payment_amount/v1", "payments.payment_date"),
            (
                "SELECT SUM(p.amount)"
                " FROM (sales_orders o LEFT JOIN invoices iv ON iv.order_id = o.id)"
                " JOIN payments p ON p.invoice_id = iv.id"
                " WHERE p.payment_date >= DATE '2025-01-01'"
            ),
        ),
        (
            _REV,
            (
                "SELECT AVG(t.a)"
                " FROM (SELECT o.customer_id, SUM(o.total_amount) a"
                f" FROM sales_orders o WHERE {_W} GROUP BY o.customer_id) t"
            ),
        ),
        (
            _REV,
            (
                "SELECT COUNT(t.customer_id), SUM(t.a)"
                " FROM (SELECT o.customer_id, SUM(o.total_amount) a"
                f" FROM sales_orders o WHERE {_W} GROUP BY o.customer_id) t"
            ),
        ),
        (
            _REV,
            (
                "SELECT SUM(o.total_amount), SUM(i.q)"
                " FROM sales_orders o"
                " JOIN (SELECT order_id, SUM(quantity) q FROM sales_order_items GROUP BY order_id) i"
                f" ON i.order_id = o.id WHERE {_W}"
            ),
        ),
        (
            _REV,
            (
                "SELECT c.region_code,"
                " SUM(o.total_amount) / NULLIF(MAX(t.total), 0) * 100"
                " FROM sales_orders o"
                " JOIN customers c ON c.id = o.customer_id"
                f" CROSS JOIN (SELECT SUM(o.total_amount) AS total FROM sales_orders o WHERE {_W}) t"
                f" WHERE {_W} GROUP BY c.region_code"
            ),
        ),
    ],
    ids=[
        "nullable_side_walking_back_to_preserved_side",
        "two_stage_avg_over_grouped_subquery",
        "two_stage_count_and_sum_over_grouped_subquery",
        "pre_aggregated_subquery_joined_by_unique_key",
        "cross_join_one_row_total_denominator",
    ],
)
def test_legitimate_two_stage_and_outer_join_queries_pass(
    metric: tuple[str, str], sql: str
) -> None:
    assessment = assess_metric_query(sql, _contract(*metric), catalog=DEMO_CATALOG)

    assert assessment.status == "supported", assessment.reason


_REGION_CATALOG = replace(
    DEMO_CATALOG,
    tables={**DEMO_CATALOG.tables, "regions": frozenset({"code"})},
    joins=_DEMO_FOREIGN_KEYS | {("customers", "region_code", "regions", "code")},
)
_LEFT_C = "LEFT JOIN customers c ON c.id = o.customer_id"
_LEFT_S = "LEFT JOIN shipments s ON s.order_id = o.id"


@pytest.mark.parametrize(
    ("metric", "sql"),
    [
        (_REV, f"{_S} {_LEFT_C} {_LEFT_S} WHERE {_W}"),
        (
            _REV,
            (
                "SELECT c.region_code, m.id, SUM(o.total_amount) FROM sales_orders o"
                f" {_LEFT_C} LEFT JOIN employees m ON m.id = o.sales_rep_id"
                f" WHERE {_W} GROUP BY c.region_code, m.id"
            ),
        ),
        (
            _REV,
            f"{_S} {_LEFT_C} LEFT JOIN regions r ON r.code = c.region_code WHERE {_W}",
        ),
        (
            _REV,
            (
                f"{_S} {_LEFT_C} LEFT JOIN regions r ON r.code = c.region_code"
                f" {_LEFT_S} WHERE {_W}"
            ),
        ),
        (
            _CNT,
            f"{_K} {_LEFT_C} LEFT JOIN invoices iv ON iv.order_id = o.id WHERE {_W}",
        ),
        (
            _GROSS[0],
            (
                "SELECT SUM(i.line_amount - i.unit_cost * i.quantity)"
                " FROM sales_order_items i JOIN sales_orders o ON o.id = i.order_id"
                f" LEFT JOIN products p ON p.id = i.product_id {_LEFT_C} {_LEFT_S}"
                f" WHERE {_W}"
            ),
        ),
        (
            _CNT,
            (
                "WITH t AS (SELECT o.id, o.customer_id, o.sales_rep_id"
                f" FROM sales_orders o WHERE {_W})"
                " SELECT c.region_code, COUNT(t.id) FROM t"
                " LEFT JOIN customers c ON c.id = t.customer_id"
                " LEFT JOIN employees m ON m.id = t.sales_rep_id GROUP BY c.region_code"
            ),
        ),
        (
            _REV,
            (
                "SELECT SUM(o.total_amount) FROM shipments s"
                " RIGHT JOIN (customers c RIGHT JOIN sales_orders o"
                f" ON c.id = o.customer_id) ON s.order_id = o.id WHERE {_W}"
            ),
        ),
        (
            _REV,
            (
                f"{_S} LEFT JOIN (customers c JOIN regions r ON r.code = c.region_code)"
                f" ON c.id = o.customer_id {_LEFT_S} WHERE {_W}"
            ),
        ),
        (
            _REV,
            (
                f"{_S} LEFT JOIN (SELECT MAX(id) AS m FROM customers) t ON TRUE"
                f" {_LEFT_S} WHERE {_W}"
            ),
        ),
    ],
    ids=[
        "customer_then_shipment",
        "two_dimensions_grouped",
        "order_customer_region_chain",
        "chain_then_shipment",
        "count_with_two_left_joins",
        "gross_profit_with_three_left_joins",
        "count_cte_with_two_left_joins",
        "two_right_joins",
        "inner_join_inside_the_optional_side",
        "one_row_subquery_then_shipment",
    ],
)
def test_consecutive_outer_joins_along_keys_pass(
    metric: tuple[str, str], sql: str
) -> None:
    assessment = assess_metric_query(sql, _contract(*metric), catalog=_REGION_CATALOG)

    assert assessment.status == "supported", assessment.reason


@pytest.mark.parametrize(
    "joins",
    [
        f"{_LEFT_C} LEFT JOIN sales_order_items i ON i.order_id = o.id",
        f"LEFT JOIN sales_order_items i ON i.order_id = o.id {_LEFT_C}",
        # The first ON matches one employee at most, yet every employee's row stays.
        (
            "JOIN employees m ON TRUE LEFT JOIN customers c"
            f" ON c.id = o.customer_id AND c.account_manager_id = m.id {_LEFT_S}"
        ),
        (
            f"JOIN invoices iv ON TRUE {_LEFT_C}"
            " FULL JOIN shipments s ON s.order_id = o.id AND iv.order_id = s.order_id"
        ),
        (
            "LEFT JOIN ((customers c JOIN employees m ON TRUE)"
            " LEFT JOIN crm_notes n ON n.customer_id = c.id AND n.employee_id = m.id)"
            f" ON c.id = o.customer_id {_LEFT_S}"
        ),
        (
            "JOIN (SELECT order_id, unnest(ARRAY[1, 2]) AS u"
            " FROM sales_order_items GROUP BY order_id) i ON i.order_id = o.id"
        ),
        "JOIN (SELECT MAX(id) AS m, unnest(ARRAY[1, 2]) AS u FROM customers) t ON TRUE",
    ],
    ids=[
        "second_left_join_is_order_items",
        "first_left_join_is_order_items",
        "first_left_join_cannot_vouch_for_its_kept_side",
        "full_join_cannot_vouch_for_its_kept_side",
        "cross_join_inside_the_optional_side",
        "unnest_beside_a_group_key",
        "unnest_beside_a_one_row_total",
    ],
)
def test_repeating_joins_beside_outer_joins_are_rejected(joins: str) -> None:
    assessment = assess_metric_query(
        f"{_S} {joins} WHERE {_W}", _contract(*_REV), catalog=_REGION_CATALOG
    )

    assert assessment.status == "insufficient", assessment.reason
    assert "重复计算" in assessment.reason


_PO = ("purchase_order_amount/v1", "purchase_orders.order_date")
_PO_JOINED = (
    " FROM purchase_orders p JOIN purchase_order_items i ON i.purchase_order_id = p.id"
    " WHERE p.order_date >= DATE '2025-01-01'"
)
_PO_ALONE = (
    "(SELECT SUM(q.total_cost) FROM purchase_orders q"
    " WHERE q.order_date >= DATE '2025-01-01')"
)
_PO_CATALOG = replace(
    DEMO_CATALOG,
    tables={
        **DEMO_CATALOG.tables,
        "purchase_orders": frozenset({"id", "status", "total_cost", "order_date"}),
    },
)


# The database computes an aggregate of outer columns alone in the outer query, over
# its joined rows; one with a condition on the inner table repeats per inner row.
@pytest.mark.parametrize(
    ("metric", "sql"),
    [
        (_PO, f"SELECT (SELECT SUM(p.total_cost) FROM customers c){_PO_JOINED}"),
        (_PO, f"SELECT (SELECT SUM(p.total_cost)){_PO_JOINED}"),
        (
            _PO,
            (
                "SELECT (SELECT SUM(p.total_cost)"
                f" FROM (SELECT c.id FROM customers c) z){_PO_JOINED}"
            ),
        ),
        (
            _PO,
            (
                "SELECT (SELECT SUM(CASE WHEN c.id > 0 THEN p.total_cost END)"
                f" FROM customers c){_PO_JOINED}"
            ),
        ),
        (
            _REV,
            (
                f"SELECT (SELECT SUM(o.total_amount) FROM customers c WHERE {_W})"
                " FROM sales_orders o JOIN sales_order_items i ON i.order_id = o.id"
                " GROUP BY o.status, o.order_date"
            ),
        ),
        *(
            (_PO, f"SELECT {_PO_ALONE}, {figure}{_PO_JOINED}")
            for figure in (
                "(SELECT SUM(p.total_cost) FROM customers c)",
                "(SELECT SUM(total_cost))",
                "(SELECT SUM(total_cost) FROM customers c)",
                "(SELECT SUM(total_cost) FROM (SELECT c.id FROM customers c) z)",
                "(SELECT COUNT(CASE WHEN p.status = 'paid' THEN 1 END))",
                "(SELECT COUNT(*) FILTER (WHERE p.status = 'paid'))",
                "(SELECT COUNT(p))",
                (
                    "(SELECT SUM(p.total_cost - (SELECT MAX(c.id) FROM employees c))"
                    " FROM customers c)"
                ),
            )
        ),
    ],
    ids=[
        "inner_from_another_table",
        "inner_without_from",
        "inner_from_a_subquery",
        "condition_on_the_inner_table",
        "revenue_grouped_outside",
        "undeclared_inner_from_another_table",
        "undeclared_unqualified_without_from",
        "undeclared_unqualified_from_another_table",
        "undeclared_unqualified_from_a_subquery",
        "undeclared_conditional_count",
        "undeclared_filtered_count",
        "undeclared_whole_row_count",
        "undeclared_alias_reused_one_level_deeper",
    ],
)
def test_aggregates_of_outer_columns_in_a_subquery_are_rejected(
    metric: tuple[str, str], sql: str
) -> None:
    assessment = assess_metric_query(sql, _contract(*metric), catalog=_PO_CATALOG)

    assert assessment.status == "insufficient", assessment.reason


@pytest.mark.parametrize(
    "select",
    [
        f"(SELECT SUM(o.total_amount) FROM sales_orders o WHERE o.customer_id = c.id AND {_W})",
        (
            "(SELECT SUM(CASE WHEN o.customer_id = c.id THEN o.total_amount END)"
            f" FROM sales_orders o WHERE {_W})"
        ),
        # Another table's own total beside it, one unqualified and one scaled per customer.
        (
            f"(SELECT SUM(o.total_amount) FROM sales_orders o WHERE o.customer_id = c.id AND {_W}),"
            " (SELECT COUNT(id) FROM crm_notes WHERE customer_id = c.id),"
            " (SELECT SUM(t.hours * c.hourly_rate) FROM service_tickets t WHERE t.customer_id = c.id)"
        ),
    ],
    ids=["filtered_by_customer", "conditional_by_customer", "own_totals_beside_it"],
)
def test_correlated_subqueries_over_their_own_table_pass(select: str) -> None:
    assessment = assess_metric_query(
        f"SELECT c.id, {select} FROM customers c", _contract(*_REV), catalog=_PO_CATALOG
    )

    assert assessment.status == "supported", assessment.reason


def _beside_revenue(figure: str, source: str = "customers c") -> str:
    revenue = f"(SELECT SUM(o.total_amount) FROM sales_orders o WHERE {_W})"
    return f"SELECT {revenue}, {figure} FROM {source}"


def _per_customer(value: str, where: str = "t.customer_id = c.id") -> str:
    return _beside_revenue(
        f"(SELECT SUM({value}) FROM service_tickets t WHERE {where})"
    )


# Outer value x inner sum is right for each outer row; an outer value added by itself
# comes back once per inner row.
@pytest.mark.parametrize(
    "sql",
    [
        # The inner join repeats items, whatever outer column the formula also reads.
        _beside_revenue(
            "(SELECT SUM(m.quantity * p.id) FROM sales_order_items m"
            " JOIN returns r ON r.order_item_id = m.id WHERE m.product_id = p.id)",
            "customers p",
        ),
        _beside_revenue(
            "(SELECT AVG(m.quantity - p.id) FROM sales_order_items m"
            " JOIN returns r ON r.order_item_id = m.id WHERE m.product_id = p.id)",
            "customers p",
        ),
        _beside_revenue(
            "SUM(o2.id - (SELECT MAX(n.id) FROM crm_notes n))",
            "sales_orders o2 JOIN sales_order_items i ON i.order_id = o2.id",
        ),
        _per_customer("t.hours + c.fee"),
        _per_customer("(t.hours + c.fee) * 2"),
        _per_customer("c.fee * (1 + t.hours)"),
        _per_customer("COALESCE(t.hours, c.fee)"),
        _per_customer("CASE WHEN t.id > 1 THEN c.fee ELSE t.hours END"),
        _per_customer("ROUND(c.fee * 1.5, 2) + t.hours / 2"),
        _per_customer("+".join(["t.hours"] * 1200) + " + c.fee"),
        _per_customer("t.hours * c.fee", "t.id > 1"),
        _per_customer("t.hours * c.fee", "t.customer_id = c.id OR t.id > 1"),
        _per_customer(
            "t.hours * c.fee",
            "t.order_id NOT IN (SELECT o.id FROM sales_orders o WHERE o.customer_id = c.id)",
        ),
        _beside_revenue(
            "(SELECT SUM(t.hours * c.fee) FROM service_tickets t LEFT JOIN sales_orders o"
            " ON o.id = t.order_id AND o.customer_id = c.id)"
        ),
    ],
    ids=[
        "inner_join_repeats",
        "inner_join_repeats_in_an_average",
        "deeper_column_beside_a_repeated_one",
        "added",
        "added_then_scaled",
        "multiplied_out",
        "fallback_value",
        "case_branch",
        "rounded_and_scaled",
        "very_long",
        "not_tied",
        "tied_inside_or",
        "tied_by_not_in",
        "tied_in_a_left_join",
    ],
)
def test_adding_an_outer_value_per_inner_row_is_rejected(sql: str) -> None:
    assessment = assess_metric_query(sql, _contract(*_REV), catalog=_PO_CATALOG)

    assert assessment.status == "insufficient", assessment.reason
    assert "重复计算" in assessment.reason


@pytest.mark.parametrize(
    "sql",
    [
        _per_customer("t.hours * c.fee", "(t.id > 1 AND (t.customer_id = c.id))"),
        _per_customer("(t.hours + c.fee) * t.id"),
        _per_customer("t.hours * (1 - c.fee / 100.0)"),
        _per_customer("ROUND(t.hours / NULLIF(c.fee, 0), 2)"),
        _per_customer("CASE WHEN t.id > 1 THEN t.hours * c.fee ELSE 0 END"),
        _per_customer(
            "t.hours * c.fee",
            "t.order_id IN (SELECT o.id FROM sales_orders o WHERE o.customer_id = c.id)",
        ),
        _per_customer(
            "t.hours * c.fee",
            (
                "EXISTS (SELECT 1 FROM sales_orders o"
                " WHERE o.id = t.order_id AND o.customer_id = c.id)"
            ),
        ),
        _beside_revenue(
            "(SELECT SUM(t.hours * c.fee) FROM service_tickets t JOIN sales_orders o"
            " ON o.id = t.order_id AND o.customer_id = c.id)"
        ),
        _beside_revenue(
            "(SELECT SUM(z.hours * c.fee) FROM (SELECT t.hours FROM service_tickets t"
            " WHERE t.customer_id = c.id) z)"
        ),
        _beside_revenue(
            "(SELECT AVG(t.hours - c.fee) FROM service_tickets t WHERE t.customer_id = c.id)"
        ),
        # At most one row each: an order's only invoice, a ticket's own order.
        _beside_revenue(
            "(SELECT SUM(iv.invoice_amount - o2.fee) FROM invoices iv WHERE iv.order_id = o2.id)",
            "sales_orders o2",
        ),
        _beside_revenue(
            "(SELECT SUM(o2.fee - t.hours) FROM sales_orders o2 WHERE o2.id = t.order_id)",
            "service_tickets t",
        ),
        # A total or a parameter is one value, not a row to belong to.
        _beside_revenue(
            "(SELECT SUM(t.hours * r.fee) FROM service_tickets t)",
            "customers c CROSS JOIN (SELECT MAX(p.fee) AS fee FROM customers p) r",
        ),
        (
            "WITH r AS (SELECT 0.13 AS fee) "
            + _beside_revenue(
                "(SELECT SUM(t.hours * r.fee) FROM service_tickets t)", "r"
            )
        ),
        _beside_revenue("(SELECT SUM(t.hours) FROM service_tickets t) * c.fee"),
    ],
    ids=[
        "condition_in_parentheses",
        "every_part_has_an_inner_factor",
        "discount",
        "ratio",
        "conditional_product",
        "tied_by_in",
        "tied_by_exists",
        "tied_in_an_inner_join",
        "tied_in_a_derived_table",
        "average_difference",
        "one_to_one_difference",
        "difference_from_the_parent",
        "one_row_total",
        "one_row_parameter",
        "scaled_outside_the_sum",
    ],
)
def test_scaling_an_inner_sum_by_an_outer_value_passes(sql: str) -> None:
    assessment = assess_metric_query(sql, _contract(*_REV), catalog=_PO_CATALOG)

    assert assessment.status == "supported", assessment.reason


_AUG = (
    "status = 'delivered' AND order_date >= DATE '2025-08-01'"
    " AND order_date < DATE '2025-09-01'"
)
_JUL = (
    "status = 'delivered' AND order_date >= DATE '2025-07-01'"
    " AND order_date < DATE '2025-08-01'"
)
_TOTAL = "SELECT SUM(total_amount) FROM sales_orders WHERE"
_TWO_PERIODS = f"SELECT ({_TOTAL} {_AUG}) AS cur, ({_TOTAL} {_JUL}) AS prev"
_OLD_CUSTOMERS = (
    "SELECT customer_id FROM sales_orders WHERE order_date < DATE '2025-08-01'"
)


@pytest.mark.parametrize(
    ("metric", "sql", "period"),
    [
        (_REV, _TWO_PERIODS, None),
        (_REV, _TWO_PERIODS, "2025-08 compared_to 2025-07"),
        (_REV, f"SELECT ({_TOTAL} {_AUG}) - ({_TOTAL} {_JUL}) AS diff", None),
        (
            _REV,
            (
                "SELECT customer_id,"
                f" SUM(total_amount) / NULLIF(({_TOTAL} {_AUG}), 0) AS share"
                f" FROM sales_orders WHERE {_AUG} GROUP BY customer_id"
            ),
            None,
        ),
        (
            _REV,
            (
                f"{_TOTAL} {_AUG}"
                " AND total_amount > (SELECT AVG(total_amount) FROM sales_orders)"
            ),
            None,
        ),
        (_REV, f"{_TOTAL} {_AUG} AND customer_id NOT IN ({_OLD_CUSTOMERS})", None),
        (
            _CNT,
            (
                f"SELECT COUNT(id) FROM sales_orders WHERE {_AUG}"
                f" AND customer_id NOT IN ({_OLD_CUSTOMERS})"
            ),
            None,
        ),
    ],
    ids=[
        "two_periods",
        "two_periods_in_scope",
        "difference_of_two_periods",
        "share_of_the_total",
        "above_average_orders",
        "new_customers",
        "count_of_new_customers",
    ],
)
def test_one_table_read_twice_without_aliases_passes(
    metric: tuple[str, str], sql: str, period: str | None
) -> None:
    assessment = assess_metric_query(
        sql,
        _contract(*metric),
        catalog=DEMO_CATALOG,
        evaluation_scope={"period": period, "entities": []} if period else None,
    )

    assert assessment.status == "supported", assessment.reason


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT SUM(total_amount) FROM sales_orders WHERE status = 'delivered",
        'SELECT SUM(total_amount) AS "销售额 FROM sales_orders',
        "SELECT SUM(total_amount) FROM sales_orders /* 本月",
        "SELECT SUM(total_amount) FROM sales_orders WHERE status = $$delivered",
    ],
    ids=["string", "identifier", "comment", "dollar_quote"],
)
@pytest.mark.parametrize(
    "reference", ["revenue/v1", "revenue/v1,delivered_order_count/v1"]
)
def test_unclosed_text_is_refused_not_raised(sql: str, reference: str) -> None:
    assessment = assess_metric_query(
        sql, _revenue_contract(metric_definition_ref=reference)
    )

    assert assessment.status == "irrelevant"
    assert not assessment.usable
    assert assessment.reason == "无法从候选 SQL 提取指标血缘。"
    assert assessment.unreadable
