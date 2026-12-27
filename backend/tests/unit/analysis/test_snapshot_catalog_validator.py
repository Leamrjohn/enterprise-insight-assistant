"""Tenant schema snapshots must constrain generated SQL before execution."""

import pytest
from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
from app.modules.analysis.data.sql_validator import validate_sql


@pytest.mark.parametrize(
    "snapshot",
    [
        {},
        {"tables": []},
        {"tables": {"orders": "not-columns"}},
        {"tables": {1: [{"name": "id"}]}},
        {"tables": {"orders": [{"name": "id"}]}, "joins": {}},
        {"tables": {"orders": [{"name": "id"}]}, "joins": ["not-a-join"]},
        {"tables": {"orders": [{"name": "id"}]}, "unique_columns": {}},
        {
            "tables": {"orders": [{"name": "id"}]},
            "unique_columns": [{"table": "orders", "column": "missing"}],
        },
    ],
)
def test_malformed_snapshot_contents_keep_value_error_contract(snapshot):
    with pytest.raises(ValueError, match="Schema snapshot"):
        SnapshotCatalog.from_snapshot(snapshot)


CATALOG = SnapshotCatalog.from_snapshot(
    {
        "tables": {
            "inventory_balances": [
                {"name": "product_id"},
                {"name": "on_hand"},
            ],
            "products": [
                {"name": "id"},
                {"name": "sku"},
            ],
        },
        "joins": [
            {
                "left_table": "inventory_balances",
                "left_column": "product_id",
                "right_table": "products",
                "right_column": "id",
            }
        ],
    }
)


def validate(sql: str) -> None:
    validate_sql(sql, allowed_tables=set(CATALOG.tables), catalog=CATALOG)


def test_allows_discovered_table_columns_and_foreign_key_join() -> None:
    validate(
        """
        SELECT i.on_hand, p.sku
        FROM inventory_balances AS i
        JOIN products AS p ON i.product_id = p.id
        """
    )


def test_rejects_table_not_in_catalog() -> None:
    with pytest.raises(ValueError, match="不在当前公司数据目录中"):
        validate("SELECT * FROM unknown_table")


def test_rejects_table_with_wrong_schema() -> None:
    with pytest.raises(ValueError, match="不允许指定数据库或Schema"):
        validate("SELECT * FROM public.inventory_balances")


def test_rejects_table_not_present_in_company_snapshot() -> None:
    with pytest.raises(ValueError, match="不在当前公司数据目录中"):
        validate("SELECT o.total_amount FROM sales_orders AS o")


def test_reads_unique_columns_and_defaults_to_none_for_old_snapshots() -> None:
    """P0-d2: unique columns decide one-to-one joins; old snapshots have none."""
    tables = {"orders": [{"name": "id"}], "invoices": [{"name": "order_id"}]}
    current = SnapshotCatalog.from_snapshot(
        {
            "tables": tables,
            "unique_columns": [
                {"table": "orders", "column": "id"},
                {"table": "invoices", "column": "order_id"},
            ],
        }
    )
    old = SnapshotCatalog.from_snapshot({"tables": tables})

    assert current.unique_columns == {("orders", "id"), ("invoices", "order_id")}
    assert old.unique_columns == frozenset()


CAPITALS = SnapshotCatalog(
    tables={"Customers": frozenset({"id"}), "orders": frozenset({"customer_id"})},
    joins=frozenset(),
)


@pytest.mark.parametrize(
    "name", ['"Customers"', "customers", "Customers", '"CUSTOMERS"', '"ORDERS"']
)
def test_a_cte_may_not_take_a_table_name_in_any_case(name: str) -> None:
    sql = f"WITH {name} AS (SELECT customer_id FROM orders) SELECT * FROM {name}"
    with pytest.raises(ValueError, match="同名"):
        validate_sql(sql, allowed_tables=set(CAPITALS.tables), catalog=CAPITALS)
    # Either list of tables is enough on its own.
    with pytest.raises(ValueError, match="同名"):
        validate_sql(sql, allowed_tables={"orders"}, catalog=CAPITALS)
    with pytest.raises(ValueError, match="同名"):
        validate_sql(sql, allowed_tables=set(CAPITALS.tables))


def test_a_table_name_with_capitals_can_still_be_queried() -> None:
    validate_sql(
        'WITH buyers AS (SELECT c.id FROM "Customers" AS c) '
        "SELECT o.customer_id FROM orders AS o JOIN buyers AS b ON b.id = o.customer_id",
        allowed_tables=set(CAPITALS.tables),
        catalog=CAPITALS,
    )
