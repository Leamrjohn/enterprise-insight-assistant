from app.modules.analysis.catalog.semantic_catalog import (
    FILTER_VALUE_DEFINITIONS,
    allowed_columns,
    is_allowed_join,
    is_allowed_table,
)
from app.modules.analysis.catalog.semantic_catalog import (
    METRIC_DEFINITIONS as SEMANTIC_METRIC_DEFINITIONS,
)
from app.modules.analysis.metrics.metric_catalog import METRIC_DEFINITIONS


def test_allows_catalogued_table() -> None:
    assert is_allowed_table("sales_orders")


def test_rejects_table_outside_catalogue() -> None:
    assert not is_allowed_table("business_documents")
    assert not is_allowed_table("evaluation.scenario_truth")


def test_returns_only_allowed_columns() -> None:
    columns = allowed_columns("sales_orders")

    assert "total_amount" in columns
    assert "customer_id" in columns
    assert "created_at" not in columns


def test_returns_empty_columns_for_unknown_table() -> None:
    assert allowed_columns("unknown_table") == frozenset()


def test_allows_registered_join_in_both_directions() -> None:
    assert is_allowed_join(
        "sales_orders",
        "customer_id",
        "customers",
        "id",
    )
    assert is_allowed_join(
        "customers",
        "id",
        "sales_orders",
        "customer_id",
    )


def test_rejects_unregistered_join() -> None:
    assert not is_allowed_join(
        "payments",
        "invoice_id",
        "customers",
        "id",
    )


def test_records_database_codes_for_business_filter_values() -> None:
    region_values = FILTER_VALUE_DEFINITIONS["customers.region_code"]

    assert region_values["EAST"] == "华东"
    assert region_values["WEST"] == "西部"
    assert FILTER_VALUE_DEFINITIONS["sales_orders.status"]["delivered"]
    assert FILTER_VALUE_DEFINITIONS["payments.method"]["bank_transfer"] == "银行转账"
    assert (
        FILTER_VALUE_DEFINITIONS["payments.method"]["bank_acceptance"] == "银行承兑汇票"
    )
    assert FILTER_VALUE_DEFINITIONS["purchase_orders.status"]["received"]
    assert FILTER_VALUE_DEFINITIONS["returns.status"]["refunded"]
    assert FILTER_VALUE_DEFINITIONS["shipments.status"]["delivered"]


def test_semantic_metrics_derive_from_registered_metric_catalog() -> None:
    expected_keys = {ref.split("/", 1)[0] for ref in METRIC_DEFINITIONS}
    original_seven = {
        "revenue",
        "gross_profit",
        "open_receivable",
        "ticket_count",
        "delivered_order_count",
        "expense_amount",
        "revenue_target",
    }
    assert original_seven <= set(SEMANTIC_METRIC_DEFINITIONS)
    assert set(SEMANTIC_METRIC_DEFINITIONS) == expected_keys | {"open_receivable"}
    assert "未回款余额" in SEMANTIC_METRIC_DEFINITIONS["open_receivable"]
    assert "不按状态筛，含全部状态" in SEMANTIC_METRIC_DEFINITIONS["invoice_amount"]
    assert "不按状态筛，含全部状态" in SEMANTIC_METRIC_DEFINITIONS["refund_amount"]
