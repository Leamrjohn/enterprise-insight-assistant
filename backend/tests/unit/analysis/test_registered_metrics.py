"""Newly registered metrics: right SQL passes, near-miss SQL still fails closed."""

import pytest
from app.modules.analysis.data.query_contract import QueryContract
from app.modules.analysis.metrics.metric_validation import assess_metric_query

GROSS_PROFIT_FILTERS = """
    FROM sales_order_items i JOIN sales_orders o ON o.id = i.order_id
    WHERE o.status = 'delivered' AND o.order_date >= DATE '2025-08-01'
"""


def _contract(reference: str, time_column: str) -> QueryContract:
    return QueryContract.model_validate(
        {
            "required_concepts": ["指标"],
            "expected_columns": ["指标"],
            "result_kind": "aggregate",
            "metric_definition_ref": reference,
            "time_scope_column": time_column,
        }
    )


def _gross_profit(select: str) -> str:
    return assess_metric_query(
        f"SELECT {select} {GROSS_PROFIT_FILTERS}",
        _contract("gross_profit/v1", "sales_orders.order_date"),
    ).status


@pytest.mark.parametrize(
    "expression",
    [
        "i.line_amount - i.unit_cost * i.quantity",
        "i.line_amount - i.quantity * i.unit_cost",
        "i.line_amount - (i.unit_cost * i.quantity)",
        "(i.line_amount - i.unit_cost * i.quantity)",
    ],
)
def test_gross_profit_accepts_the_defined_formula(expression):
    assert _gross_profit(f"SUM({expression})") == "supported"


@pytest.mark.parametrize(
    "expression",
    [
        "i.line_amount + i.unit_cost * i.quantity",
        "(i.line_amount - i.unit_cost) * i.quantity",
        "i.line_amount - i.unit_cost",
        "i.line_amount",
    ],
)
def test_gross_profit_rejects_a_different_formula(expression):
    select = f"SUM({expression}), SUM(i.unit_cost), SUM(i.quantity)"
    assert _gross_profit(select) == "insufficient"


def test_gross_profit_requires_the_delivered_filter():
    status = assess_metric_query(
        "SELECT SUM(i.line_amount - i.unit_cost * i.quantity)"
        " FROM sales_order_items i JOIN sales_orders o ON o.id = i.order_id"
        " WHERE o.order_date >= DATE '2025-08-01' AND o.status IS NOT NULL",
        _contract("gross_profit/v1", "sales_orders.order_date"),
    ).status
    assert status == "insufficient"


def test_delivered_order_count_counts_the_order_id_with_the_filter():
    contract = _contract("delivered_order_count/v1", "sales_orders.order_date")
    good = (
        "SELECT COUNT(o.id) FROM sales_orders o WHERE o.status = 'delivered'"
        " AND o.order_date >= DATE '2025-01-01'"
    )
    assert assess_metric_query(good, contract).status == "supported"
    missing_filter = "SELECT COUNT(o.id) FROM sales_orders o WHERE o.order_date > NULL"
    assert assess_metric_query(missing_filter, contract).status == "insufficient"


def test_count_star_does_not_satisfy_a_count_metric():
    """A join can multiply rows, so the counted column must be visible."""
    status = assess_metric_query(
        "SELECT COUNT(*), COUNT(o.customer_id) FROM sales_orders o"
        " WHERE o.status = 'delivered' AND o.id > 0 AND o.order_date > DATE '2025-01-01'",
        _contract("delivered_order_count/v1", "sales_orders.order_date"),
    ).status
    assert status == "insufficient"


def test_expense_amount_accepts_unqualified_columns_on_a_single_table():
    status = assess_metric_query(
        "SELECT category, SUM(amount) FROM expense_entries"
        " WHERE expense_date >= DATE '2025-04-01' GROUP BY category",
        _contract("expense_amount/v1", "expense_entries.expense_date"),
    ).status
    assert status == "supported"


def test_unqualified_columns_stay_unresolved_when_two_tables_are_joined():
    status = assess_metric_query(
        "SELECT SUM(amount) FROM expense_entries e JOIN cost_centers c"
        " ON c.id = e.cost_center_id WHERE expense_date >= DATE '2025-04-01'",
        _contract("expense_amount/v1", "expense_entries.expense_date"),
    ).status
    assert status == "insufficient"


def test_revenue_target_sums_the_budget_column():
    contract = _contract("revenue_target/v1", "monthly_budgets.month")
    good = (
        "SELECT SUM(b.revenue_target) FROM monthly_budgets b"
        " WHERE b.month = DATE '2025-08-01'"
    )
    assert assess_metric_query(good, contract).status == "supported"
    other = (
        "SELECT SUM(b.expense_budget), MAX(b.revenue_target) FROM monthly_budgets b"
        " WHERE b.month = DATE '2025-08-01'"
    )
    assert assess_metric_query(other, contract).status == "insufficient"


def test_time_column_must_match_the_new_metric():
    status = assess_metric_query(
        "SELECT SUM(amount) FROM expense_entries WHERE expense_date > DATE '2025-01-01'",
        _contract("expense_amount/v1", "sales_orders.order_date"),
    ).status
    assert status == "insufficient"


def test_unregistered_metric_is_still_refused():
    status = assess_metric_query(
        "SELECT SUM(amount) FROM expense_entries",
        _contract("made_up/v1", "expense_entries.expense_date"),
    ).status
    assert status == "irrelevant"


@pytest.mark.parametrize("default", ["0", "0.0"])
def test_sum_metric_must_not_turn_no_data_into_a_number(default):
    """COALESCE(SUM(x), 0) would report "0" where the honest answer is "no data"."""
    status = assess_metric_query(
        f"SELECT COALESCE(SUM(o.total_amount), {default}) FROM sales_orders o"
        " WHERE o.status = 'delivered' AND o.order_date >= DATE '2025-08-01'",
        _contract("revenue/v1", "sales_orders.order_date"),
    ).status
    assert status == "insufficient"


def test_coalesce_on_the_formula_of_a_sum_metric_is_also_refused():
    assert (
        _gross_profit("COALESCE(SUM(i.line_amount - i.unit_cost * i.quantity), 0)")
        == "insufficient"
    )


def _full_demo_catalog():
    from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
    from tests.unit.analysis.test_metric_validation import DEMO_CATALOG

    tables = dict(DEMO_CATALOG.tables)
    tables["product_categories"] = frozenset({"id", "name"})
    joins = DEMO_CATALOG.joins | frozenset(
        {("products", "category_id", "product_categories", "id")}
    )
    return SnapshotCatalog(
        tables=tables, joins=joins, unique_columns=DEMO_CATALOG.unique_columns
    )


@pytest.mark.parametrize(
    ("metric_ref", "time_col", "good_sql"),
    [
        (
            "payment_amount/v1",
            "payments.payment_date",
            "SELECT SUM(p.amount) FROM payments p WHERE p.payment_date >= DATE '2025-11-01'",
        ),
        (
            "invoice_amount/v1",
            "invoices.invoice_date",
            "SELECT SUM(iv.invoice_amount) FROM invoices iv WHERE iv.invoice_date >= DATE '2025-10-01'",
        ),
        (
            "invoice_count/v1",
            "invoices.invoice_date",
            "SELECT COUNT(iv.id) FROM invoices iv WHERE iv.invoice_date >= DATE '2025-01-01'",
        ),
        (
            "discount_amount/v1",
            "sales_orders.order_date",
            (
                "SELECT SUM(o.discount_amount) FROM sales_orders o"
                " WHERE o.status = 'delivered' AND o.order_date >= DATE '2025-01-01'"
            ),
        ),
        (
            "sales_quantity/v1",
            "sales_orders.order_date",
            (
                "SELECT pc.name, SUM(i.quantity) FROM sales_order_items i"
                " JOIN sales_orders o ON o.id = i.order_id"
                " JOIN products p ON p.id = i.product_id"
                " JOIN product_categories pc ON pc.id = p.category_id"
                " WHERE o.status = 'delivered' AND o.order_date >= DATE '2025-07-01'"
                " GROUP BY pc.name"
            ),
        ),
        (
            "order_item_amount/v1",
            "sales_orders.order_date",
            (
                "SELECT p.sku, SUM(i.line_amount) FROM sales_order_items i"
                " JOIN sales_orders o ON o.id = i.order_id"
                " JOIN products p ON p.id = i.product_id"
                " WHERE o.status = 'delivered' AND o.order_date >= DATE '2025-01-01'"
                " GROUP BY p.sku"
            ),
        ),
        (
            "avg_ticket_resolution_days/v1",
            "service_tickets.opened_date",
            (
                "SELECT t.severity, AVG(t.resolution_days) FROM service_tickets t"
                " WHERE t.opened_date >= DATE '2025-01-01' GROUP BY t.severity"
            ),
        ),
        (
            "avg_order_amount/v1",
            "sales_orders.order_date",
            (
                "SELECT AVG(o.total_amount) FROM sales_orders o"
                " WHERE o.status = 'delivered' AND o.order_date >= DATE '2025-08-01'"
            ),
        ),
        (
            "refund_amount/v1",
            "returns.return_date",
            "SELECT SUM(r.refund_amount) FROM returns r WHERE r.return_date >= DATE '2025-01-01'",
        ),
        (
            "return_count/v1",
            "returns.return_date",
            "SELECT COUNT(r.id) FROM returns r WHERE r.return_date >= DATE '2025-01-01'",
        ),
        (
            "purchase_order_count/v1",
            "purchase_orders.order_date",
            "SELECT COUNT(po.id) FROM purchase_orders po WHERE po.order_date >= DATE '2025-01-01'",
        ),
        (
            "purchase_order_amount/v1",
            "purchase_orders.order_date",
            "SELECT SUM(po.total_cost) FROM purchase_orders po WHERE po.order_date >= DATE '2025-01-01'",
        ),
        (
            "shipment_count/v1",
            "shipments.shipped_date",
            "SELECT COUNT(s.id) FROM shipments s WHERE s.shipped_date >= DATE '2025-05-01'",
        ),
    ],
)
def test_p3b_new_registered_metrics_accept_valid_sql(
    metric_ref: str, time_col: str, good_sql: str
) -> None:
    assessment = assess_metric_query(
        good_sql, _contract(metric_ref, time_col), catalog=_full_demo_catalog()
    )
    assert assessment.status == "supported", assessment.reason


@pytest.mark.parametrize(
    ("metric_ref", "time_col", "fanout_sql"),
    [
        (
            "avg_ticket_resolution_days/v1",
            "service_tickets.opened_date",
            (
                "SELECT AVG(t.resolution_days) FROM service_tickets t"
                " JOIN sales_order_items i ON i.order_id = t.order_id"
                " WHERE t.opened_date >= DATE '2025-01-01'"
            ),
        ),
        (
            "avg_order_amount/v1",
            "sales_orders.order_date",
            (
                "SELECT AVG(o.total_amount) FROM sales_orders o"
                " JOIN sales_order_items i ON i.order_id = o.id"
                " WHERE o.status = 'delivered' AND o.order_date >= DATE '2025-08-01'"
            ),
        ),
        (
            "sales_quantity/v1",
            "sales_orders.order_date",
            (
                "SELECT SUM(i.quantity) FROM sales_order_items i"
                " JOIN sales_orders o ON o.id = i.order_id"
                " JOIN returns r ON r.order_item_id = i.id"
                " WHERE o.status = 'delivered' AND o.order_date >= DATE '2025-07-01'"
            ),
        ),
        (
            "order_item_amount/v1",
            "sales_orders.order_date",
            (
                "SELECT SUM(i.line_amount) FROM sales_order_items i"
                " JOIN sales_orders o ON o.id = i.order_id"
                " JOIN returns r ON r.order_item_id = i.id"
                " WHERE o.status = 'delivered' AND o.order_date >= DATE '2025-01-01'"
            ),
        ),
    ],
)
def test_p3b_new_metrics_reject_fan_out_joins(
    metric_ref: str, time_col: str, fanout_sql: str
) -> None:
    from tests.unit.analysis.test_metric_validation import DEMO_CATALOG

    assessment = assess_metric_query(
        fanout_sql, _contract(metric_ref, time_col), catalog=DEMO_CATALOG
    )
    assert assessment.status == "insufficient", assessment.reason


@pytest.mark.parametrize(
    ("metric_ref", "time_col", "bad_sql"),
    [
        (
            "avg_ticket_resolution_days/v1",
            "service_tickets.opened_date",
            (
                "SELECT COALESCE(AVG(t.resolution_days), 0) FROM service_tickets t"
                " WHERE t.opened_date >= DATE '2025-01-01'"
            ),
        ),
        (
            "avg_order_amount/v1",
            "sales_orders.order_date",
            (
                "SELECT COALESCE(AVG(o.total_amount), 0) FROM sales_orders o"
                " WHERE o.status = 'delivered' AND o.order_date >= DATE '2025-08-01'"
            ),
        ),
        (
            "discount_amount/v1",
            "sales_orders.order_date",
            (
                "SELECT SUM(o.discount_amount) FROM sales_orders o"
                " WHERE o.order_date >= DATE '2025-01-01'"
            ),
        ),
        (
            "sales_quantity/v1",
            "sales_orders.order_date",
            (
                "SELECT SUM(i.quantity) FROM sales_order_items i"
                " JOIN sales_orders o ON o.id = i.order_id"
                " WHERE o.order_date >= DATE '2025-07-01'"
            ),
        ),
        (
            "order_item_amount/v1",
            "sales_orders.order_date",
            (
                "SELECT SUM(i.line_amount) FROM sales_order_items i"
                " JOIN sales_orders o ON o.id = i.order_id"
                " WHERE o.order_date >= DATE '2025-01-01'"
            ),
        ),
        (
            "avg_order_amount/v1",
            "sales_orders.order_date",
            (
                "SELECT AVG(o.total_amount) FROM sales_orders o"
                " WHERE o.order_date >= DATE '2025-08-01'"
            ),
        ),
        (
            "avg_order_amount/v1",
            "sales_orders.order_date",
            (
                "SELECT AVG(o.total_amount),"
                " AVG(CASE WHEN o.order_date >= DATE '2025-08-01'"
                " THEN o.total_amount ELSE 0 END)"
                " FROM sales_orders o"
                " WHERE o.status = 'delivered' AND o.order_date >= DATE '2025-07-01'"
            ),
        ),
        (
            "avg_ticket_resolution_days/v1",
            "service_tickets.opened_date",
            (
                "SELECT AVG(t.resolution_days),"
                " AVG(CASE WHEN t.severity = 'high'"
                " THEN t.resolution_days ELSE 0 END)"
                " FROM service_tickets t WHERE t.opened_date >= DATE '2025-01-01'"
            ),
        ),
        (
            "avg_order_amount/v1",
            "sales_orders.order_date",
            (
                "SELECT AVG(o.total_amount), COALESCE(AVG(o.total_amount), 0)"
                " FROM sales_orders o"
                " WHERE o.status = 'delivered' AND o.order_date >= DATE '2025-08-01'"
            ),
        ),
        (
            "avg_ticket_resolution_days/v1",
            "service_tickets.opened_date",
            (
                "SELECT AVG(t.resolution_days), AVG(COALESCE(t.resolution_days, 0))"
                " FROM service_tickets t WHERE t.opened_date >= DATE '2025-01-01'"
            ),
        ),
    ],
)
def test_p3b_new_metrics_enforce_no_coalesce_and_mandatory_filters(
    metric_ref: str, time_col: str, bad_sql: str
) -> None:
    from tests.unit.analysis.test_metric_validation import DEMO_CATALOG

    assessment = assess_metric_query(
        bad_sql, _contract(metric_ref, time_col), catalog=DEMO_CATALOG
    )
    assert assessment.status == "insufficient", assessment.reason


def test_blank_avg_metric_is_no_records_only_when_its_column_cannot_be_blank() -> None:
    """Never 0; #270: open tickets have no resolution days, so a blank AVG proves nothing."""
    from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
    from app.modules.analysis.data.query_validation import assess_query_result

    catalog = SnapshotCatalog.from_snapshot(
        {
            "tables": {
                "sales_orders": [{"name": "total_amount", "nullable": False}],
                "service_tickets": [{"name": "resolution_days", "nullable": True}],
            }
        }
    )
    for ref, time_column, measured, table, status in (
        (
            "avg_ticket_resolution_days/v1",
            "service_tickets.opened_date",
            "resolution_days",
            "service_tickets",
            "invalid_result_shape",
        ),
        (
            "avg_order_amount/v1",
            "sales_orders.order_date",
            "total_amount",
            "sales_orders",
            "no_matching_records",
        ),
    ):
        assessment = assess_query_result(
            sql=f'SELECT AVG(o.{measured}) AS "指标" FROM {table} o',
            columns=["指标"],
            rows=[[None]],
            contract=_contract(ref, time_column),
            catalog=catalog,
        )
        assert assessment.status == status


@pytest.mark.parametrize(
    "question",
    [
        "2025年第三季度已交付订单中，各产品品类的销售数量和退货金额分别是多少？",
        "2025年全年各产品品类的采购明细金额分别是多少？",
    ],
)
def test_expanded_metric_catalog_fits_sql_and_review_context_budgets(
    question: str,
) -> None:
    from typing import get_args

    from app.modules.analysis.data.query_contract import ClarificationSlot
    from app.modules.analysis.data.sql_generation import (
        build_sql_generation_system_prompt,
        metric_contract_lines,
    )
    from app.modules.reporting.semantic_review_service import (
        _OTHER_TABLES_NOTE,
        _REVIEW_DOCUMENT_NOTE,
        _catalog_payload,
        _filter_values,
    )
    from app.modules.runtime.context.engine import build_context
    from app.modules.runtime.context.policies.review import REVIEW_PLAN, REVIEW_SQL
    from app.modules.runtime.context.policies.sql import SQL
    from app.modules.runtime.prompts import get_prompt_registry

    catalog = _purchase_item_catalog()

    sql_build = build_context(
        SQL,
        {
            "system": build_sql_generation_system_prompt(catalog, question=question),
            "question": question,
        },
    )
    assert sql_build.fits is True, (
        f"sql/1 over budget: {sql_build.tokens} > {SQL.available_tokens}"
    )

    plan_system = get_prompt_registry().render(
        "review.plan_system",
        clarification_slots="|".join(get_args(ClarificationSlot)),
        document_note=_REVIEW_DOCUMENT_NOTE,  # the longest form
        other_tables_note=_OTHER_TABLES_NOTE,
    )
    plan_build = build_context(
        REVIEW_PLAN,
        {
            "system": plan_system,
            "question": question,
            "proposed_plan": {
                "action": "analyze",
                "route": "data_only",
                "reason": "经营数据查询",
            },
            "current_scope": "仅当前登录公司的已授权数据源和文档",
            "schema_snapshot": _catalog_payload(catalog),
            "registered_metrics": metric_contract_lines(
                catalog, brief=True, question=question
            ),
            "filter_value_definitions": _filter_values(catalog, None),
        },
    )
    assert plan_build.fits is True, (
        f"review_plan/3 over budget: {plan_build.tokens} > {REVIEW_PLAN.available_tokens}"
    )

    review_sql_system = get_prompt_registry().render(
        "review.sql_system", other_tables_note=_OTHER_TABLES_NOTE
    )
    review_sql_build = build_context(
        REVIEW_SQL,
        {
            "system": review_sql_system,
            "question": question,
            "plan": {"action": "analyze", "route": "data_only"},
            "candidate": {
                "sql": "SELECT SUM(o.total_amount) FROM sales_orders o WHERE o.status='delivered'",
                "purpose": "查询销售额",
            },
            "schema_snapshot": _catalog_payload(catalog),
            "registered_metrics": metric_contract_lines(catalog, question=question),
            "filter_value_definitions": _filter_values(catalog, None),
        },
    )
    assert review_sql_build.fits is True, (
        f"review_sql/2 over budget: {review_sql_build.tokens} > {REVIEW_SQL.available_tokens}"
    )


def _purchase_item_catalog():
    from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
    from tests.unit.analysis.test_metric_validation import DEMO_CATALOG

    tables = dict(DEMO_CATALOG.tables)
    tables.update(
        {
            "purchase_orders": frozenset(
                {"id", "supplier_id", "order_date", "status", "total_cost"}
            ),
            "purchase_order_items": frozenset(
                {
                    "id",
                    "purchase_order_id",
                    "product_id",
                    "quantity",
                    "unit_cost",
                    "line_cost",
                }
            ),
            "products": DEMO_CATALOG.tables["products"]
            | frozenset({"sku", "name", "category_id", "supplier_id"}),
            "product_categories": frozenset({"id", "name"}),
            "suppliers": frozenset({"id", "supplier_code", "name"}),
        }
    )
    joins = DEMO_CATALOG.joins | frozenset(
        {
            ("purchase_order_items", "purchase_order_id", "purchase_orders", "id"),
            ("purchase_order_items", "product_id", "products", "id"),
            ("products", "category_id", "product_categories", "id"),
            ("purchase_orders", "supplier_id", "suppliers", "id"),
        }
    )
    unique_columns = DEMO_CATALOG.unique_columns | frozenset(
        {
            ("purchase_orders", "id"),
            ("purchase_order_items", "id"),
            ("product_categories", "id"),
            ("suppliers", "id"),
        }
    )
    return SnapshotCatalog(tables=tables, joins=joins, unique_columns=unique_columns)


@pytest.mark.parametrize(
    "sql",
    [
        (
            'SELECT pc.name AS "产品品类", SUM(poi.line_cost) AS "采购明细金额"'
            " FROM purchase_order_items poi"
            " JOIN purchase_orders po ON po.id = poi.purchase_order_id"
            " JOIN products p ON p.id = poi.product_id"
            " JOIN product_categories pc ON pc.id = p.category_id"
            " WHERE po.order_date >= DATE '2025-01-01'"
            " AND po.order_date < DATE '2026-01-01'"
            " GROUP BY pc.name"
        ),
        (
            'SELECT s.supplier_code AS "供应商", SUM(poi.line_cost) AS "采购明细金额"'
            " FROM purchase_order_items poi"
            " JOIN purchase_orders po ON po.id = poi.purchase_order_id"
            " JOIN suppliers s ON s.id = po.supplier_id"
            " WHERE po.order_date >= DATE '2025-01-01'"
            " AND po.order_date < DATE '2026-01-01'"
            " GROUP BY s.supplier_code"
        ),
    ],
    ids=["by_category", "by_supplier"],
)
def test_purchase_order_item_amount_accepts_category_and_supplier_queries(
    sql: str,
) -> None:
    assessment = assess_metric_query(
        sql,
        _contract("purchase_order_item_amount/v1", "purchase_orders.order_date"),
        catalog=_purchase_item_catalog(),
    )
    assert assessment.status == "supported", assessment.reason


@pytest.mark.parametrize(
    ("metric_ref", "bad_sql", "expected_fragment"),
    [
        (
            "purchase_order_item_amount/v1",
            (
                'SELECT pc.name, SUM(poi.line_cost) AS "采购明细金额"'
                " FROM purchase_order_items poi"
                " JOIN purchase_orders po ON po.id = poi.purchase_order_id"
                " JOIN products p ON p.id = poi.product_id"
                " JOIN product_categories pc ON pc.id = p.category_id"
                " JOIN inventory_movements im ON im.product_id = p.id"
                " WHERE po.order_date >= DATE '2025-01-01'"
                " GROUP BY pc.name"
            ),
            "重复计算",
        ),
        (
            "purchase_order_item_amount/v1",
            (
                "SELECT COALESCE(SUM(poi.line_cost), 0)"
                " FROM purchase_order_items poi"
                " JOIN purchase_orders po ON po.id = poi.purchase_order_id"
                " WHERE po.order_date >= DATE '2025-01-01'"
            ),
            None,
        ),
        (
            "purchase_order_item_amount/v1",
            (
                "SELECT SUM(poi.line_cost) * 2"
                " FROM purchase_order_items poi"
                " JOIN purchase_orders po ON po.id = poi.purchase_order_id"
                " WHERE po.order_date >= DATE '2025-01-01'"
            ),
            None,
        ),
        (
            "purchase_order_item_amount/v1",
            (
                "SELECT SUM(poi.line_cost * 2)"
                " FROM purchase_order_items poi"
                " JOIN purchase_orders po ON po.id = poi.purchase_order_id"
                " WHERE po.order_date >= DATE '2025-01-01'"
            ),
            None,
        ),
        (
            "purchase_order_item_amount/v1",
            (
                "SELECT SUM(poi.quantity * poi.unit_cost)"
                " FROM purchase_order_items poi"
                " JOIN purchase_orders po ON po.id = poi.purchase_order_id"
                " WHERE po.order_date >= DATE '2025-01-01'"
            ),
            None,
        ),
        (
            "purchase_order_item_amount/v1",
            (
                "SELECT SUM(poi.line_cost)"
                " FROM purchase_order_items poi"
                " JOIN purchase_orders po ON po.id = poi.purchase_order_id"
            ),
            None,
        ),
        (
            "purchase_order_amount/v1",
            (
                "SELECT SUM(poi.line_cost)"
                " FROM purchase_order_items poi"
                " JOIN purchase_orders po ON po.id = poi.purchase_order_id"
                " WHERE po.order_date >= DATE '2025-01-01'"
            ),
            None,
        ),
        (
            "purchase_order_amount/v1",
            (
                "SELECT pc.name, SUM(po.total_cost)"
                " FROM purchase_orders po"
                " JOIN purchase_order_items poi ON poi.purchase_order_id = po.id"
                " JOIN products p ON p.id = poi.product_id"
                " JOIN product_categories pc ON pc.id = p.category_id"
                " WHERE po.order_date >= DATE '2025-01-01'"
                " GROUP BY pc.name"
            ),
            "重复计算",
        ),
        (
            "purchase_order_amount/v1,purchase_order_item_amount/v1",
            (
                "SELECT SUM(po.total_cost), SUM(poi.line_cost)"
                " FROM purchase_order_items poi"
                " JOIN purchase_orders po ON po.id = poi.purchase_order_id"
                " WHERE po.order_date >= DATE '2025-01-01'"
            ),
            "重复计算",
        ),
    ],
    ids=[
        "fan_out_join",
        "coalesce_zero",
        "times_two_outer",
        "times_two_inner",
        "qty_times_unit_cost",
        "missing_time_column",
        "wrong_old_metric_ref",
        "total_cost_joined_with_items",
        "two_metrics_same_select_fan_out",
    ],
)
def test_purchase_order_item_amount_still_blocks_invalid_queries(
    metric_ref: str, bad_sql: str, expected_fragment: str | None
) -> None:
    assessment = assess_metric_query(
        bad_sql,
        _contract(metric_ref, "purchase_orders.order_date"),
        catalog=_purchase_item_catalog(),
    )
    assert assessment.status == "insufficient", assessment.reason
    if expected_fragment is not None:
        assert expected_fragment in assessment.reason


def test_purchase_order_item_amount_listed_only_when_purchase_is_asked_or_unfiltered() -> (
    None
):
    import json

    from app.modules.analysis.data.sql_candidate import SQLCandidate
    from app.modules.analysis.data.sql_generation import (
        SQLGenerationService,
        available_metrics,
        build_sql_generation_system_prompt,
        metric_contract_lines,
    )
    from app.modules.analysis.data.tool_agent import build_data_tool_prompt
    from app.modules.analysis.metrics.metric_catalog import METRIC_DEFINITIONS
    from app.modules.analysis.planner.capability import capability_cards
    from app.modules.reporting.semantic_review_service import SemanticReviewService
    from app.tool_service.lookups import metric_lookup

    catalog = _purchase_item_catalog()
    purchase_q = "2025年全年各产品品类的采购明细金额分别是多少"
    unrelated_q = "2025年8月华东区销售额是多少"
    synonym_q = "2025年全年进货明细金额分别是多少"

    # Question containing "采购" lists it everywhere.
    assert any(
        m.reference == "purchase_order_item_amount/v1"
        for m in available_metrics(catalog, purchase_q)
    )
    assert "purchase_order_item_amount/v1" in build_sql_generation_system_prompt(
        catalog, question=purchase_q
    )
    assert "purchase_order_item_amount/v1" in build_data_tool_prompt(
        catalog, question=purchase_q
    )
    cards = capability_cards(purchase_q, catalog=catalog, document_ids=None)
    assert "采购明细金额" in cards[0]["can_answer"]

    # question=None lists all metrics including lookups.
    assert any(
        m.reference == "purchase_order_item_amount/v1"
        for m in available_metrics(catalog, None)
    )
    lookup_refs = [
        item["reference"]
        for item in metric_lookup(None, catalog)({"name": None})["metrics"]
    ]
    assert "purchase_order_item_amount/v1" in lookup_refs

    # Without "采购", neither unrelated nor synonym questions list it.
    for q in (unrelated_q, synonym_q):
        assert all(
            m.reference != "purchase_order_item_amount/v1"
            for m in available_metrics(catalog, q)
        )
        assert not any(
            "purchase_order_item_amount/v1" in line
            for line in metric_contract_lines(catalog, question=q)
        )

    # Byte-for-byte prompt invariance when "采购" is absent.
    class _Stop(Exception):
        pass

    class _Capture:
        def __init__(self) -> None:
            self.sent = ""

        def chat(self, **kwargs):
            self.sent = json.dumps(kwargs, ensure_ascii=False, default=str)
            raise _Stop

    def _capture_prompts(q: str) -> tuple[str, str, str, str]:
        sql_prompt = build_sql_generation_system_prompt(catalog, question=q)
        tool_prompt = build_data_tool_prompt(catalog, question=q)

        gw_sql = _Capture()
        with pytest.raises(_Stop):
            SQLGenerationService(gw_sql, catalog=catalog).generate(q)

        gw_rev = _Capture()
        with pytest.raises(_Stop):
            SemanticReviewService(gateway=gw_rev).review_sql(
                question=q,
                plan={"action": "analyze", "route": "data_only", "reason": "查数"},
                candidate=SQLCandidate(
                    sql="SELECT SUM(o.total_amount) FROM sales_orders o",
                    purpose="销售额",
                ),
                catalog=catalog,
            )
        return sql_prompt, tool_prompt, gw_sql.sent, gw_rev.sent

    snapshot = dict(METRIC_DEFINITIONS)
    try:
        with_metric = _capture_prompts(unrelated_q)
        del METRIC_DEFINITIONS["purchase_order_item_amount/v1"]
        without_metric = _capture_prompts(unrelated_q)
    finally:
        METRIC_DEFINITIONS.clear()
        METRIC_DEFINITIONS.update(snapshot)
    assert with_metric == without_metric


def test_purchase_order_item_amount_still_refused_without_ref_when_relaxed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.settings import get_settings

    monkeypatch.setattr(get_settings(), "metric_gate_relaxed_enabled", True)
    contract = QueryContract.model_validate(
        {
            "required_concepts": ["采购明细金额"],
            "expected_columns": ["采购明细金额"],
            "result_kind": "aggregate",
            "metric_definition_ref": None,
            "time_scope_column": "purchase_orders.order_date",
        }
    )
    sql = (
        'SELECT SUM(poi.line_cost) AS "金额"'
        " FROM purchase_order_items poi"
        " JOIN purchase_orders po ON po.id = poi.purchase_order_id"
        " WHERE po.order_date >= DATE '2025-01-01'"
        " AND po.order_date < DATE '2026-01-01'"
    )
    assessment = assess_metric_query(sql, contract, catalog=_purchase_item_catalog())
    assert assessment.status == "insufficient", assessment.reason
    assert "purchase_order_item_amount/v1" in assessment.reason
