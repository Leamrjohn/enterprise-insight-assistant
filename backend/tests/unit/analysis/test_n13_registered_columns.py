"""N-13: only columns an admin left open ("exposed") may be queried (#2101-#2108)."""

import pytest
from app.modules.analysis.catalog.schema_discovery import apply_exposure
from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
from app.modules.analysis.data.sql_validator import validate_sql

SNAPSHOT = {
    "tables": {
        "customers": [
            {"name": "id"},
            {"name": "name"},
            {"name": "phone", "exposed": True},
        ],
        "users": [
            {"name": "id", "exposed": True},
            {"name": "name", "exposed": True},
            {"name": "phone", "exposed": False},
            {"name": "salary", "exposed": False},
        ],
        "payroll": [
            {"name": "user_id", "exposed": False},
            {"name": "amount", "exposed": False},
        ],
    },
    "joins": [
        {
            "left_table": "payroll",
            "left_column": "user_id",
            "right_table": "users",
            "right_column": "id",
        }
    ],
    "unique_columns": [{"table": "users", "column": "phone"}],
    "entity_values": {"users.phone": ["13800000000"], "customers.name": ["华东"]},
}
CATALOG = SnapshotCatalog.from_snapshot(SNAPSHOT)


def validate(sql: str) -> None:
    validate_sql(sql, allowed_tables=set(CATALOG.tables), catalog=CATALOG)


def test_hidden_columns_leave_what_the_planner_sees() -> None:
    assert CATALOG.columns_for("users") == {"id", "name"}
    assert CATALOG.columns_for("customers") == {"id", "name", "phone"}  # no key = open
    assert not CATALOG.has_table("payroll")  # every column hidden
    assert not CATALOG.joins  # the join used a hidden column
    assert ("users", "phone") not in CATALOG.unique_columns
    assert all(not q.startswith("users.phone") for q, _ in CATALOG.entity_values)
    # The validator still needs to know they exist, to resolve unqualified names.
    assert CATALOG.hidden_columns["users"] == {"phone", "salary"}


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT phone FROM users",
        "SELECT u.salary FROM users u",
        "SELECT name FROM users WHERE salary > 100",
        "SELECT * FROM users",
        "SELECT u.* FROM users u",
        "SELECT COUNT(*) FROM users GROUP BY phone",
        # antigravity #2107: customers.phone is open, but this phone is users'.
        (
            "SELECT c.name FROM customers c "
            "WHERE EXISTS (SELECT 1 FROM users WHERE phone = '138')"
        ),
        "WITH t AS (SELECT salary FROM users) SELECT * FROM t",
    ],
)
def test_hidden_column_is_refused(sql: str) -> None:
    with pytest.raises(ValueError, match="未登记"):
        validate(sql)


def test_hidden_table_is_refused() -> None:
    with pytest.raises(ValueError):
        validate("SELECT amount FROM payroll")


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT c.name, c.phone FROM customers c",
        "SELECT phone FROM customers",
        "SELECT * FROM customers",
        "SELECT u.name, COUNT(*) AS n FROM users u GROUP BY u.name ORDER BY n",
        "SELECT name AS phone FROM users ORDER BY phone",
        "WITH t(total) AS (SELECT COUNT(*) FROM users) SELECT total FROM t",
        "SELECT s.n FROM (SELECT name AS n FROM users) s",
        (
            "SELECT c.name FROM customers c "
            "WHERE EXISTS (SELECT 1 FROM users u WHERE u.name = c.name AND c.phone = '1')"
        ),
    ],
)
def test_open_columns_and_query_made_names_pass(sql: str) -> None:
    validate(sql)


def test_old_snapshot_without_marks_stays_fully_open() -> None:
    old = SnapshotCatalog.from_snapshot(
        {"tables": {"users": [{"name": "id"}, {"name": "phone"}]}}
    )
    assert old.columns_for("users") == {"id", "phone"}
    assert not old.hidden_columns
    validate_sql("SELECT phone FROM users", allowed_tables={"users"}, catalog=old)


def _discovered() -> dict:
    return {
        "tables": {
            "customers": [{"name": "name"}, {"name": "mobile"}, {"name": "region"}],
            "users": [{"name": "password_hash"}, {"name": "salary"}, {"name": "dept"}],
        },
        "entity_values": {"customers.name": ["华东"], "customers.mobile": ["138"]},
    }


def test_first_discovery_closes_personal_and_secret_columns() -> None:
    from app.modules.analysis.catalog.schema_discovery import mark_exposure

    catalog = _discovered()
    mark_exposure(catalog, previous=None)
    flags = {
        (t, c["name"]): c["exposed"]
        for t, cols in catalog["tables"].items()
        for c in cols
    }
    assert flags == {
        ("customers", "name"): True,
        ("customers", "mobile"): False,
        ("customers", "region"): True,
        ("users", "password_hash"): False,
        ("users", "salary"): False,
        ("users", "dept"): True,
    }
    assert catalog["entity_values"] == {"customers.name": ["华东"]}


def test_rediscovery_keeps_the_admins_choices() -> None:
    from app.modules.analysis.catalog.schema_discovery import mark_exposure

    previous = {
        "tables": {
            "customers": [
                {"name": "name", "exposed": False},  # admin closed an ordinary column
                {"name": "mobile", "exposed": True},  # admin opened a personal one
            ],
            "users": [
                {"name": "password_hash", "exposed": True},  # cannot stay open
                {"name": "dept"},  # pre-N-13 snapshot: no flag = open
            ],
        }
    }
    catalog = _discovered()
    mark_exposure(catalog, previous)
    flags = {
        (t, c["name"]): c["exposed"]
        for t, cols in catalog["tables"].items()
        for c in cols
    }
    assert flags[("customers", "name")] is False
    assert flags[("customers", "mobile")] is True
    assert flags[("customers", "region")] is True  # new column: rule
    assert flags[("users", "password_hash")] is False
    assert flags[("users", "salary")] is False  # new column: rule
    assert flags[("users", "dept")] is True


def test_a_qualified_unknown_column_is_a_validation_error() -> None:
    with pytest.raises(ValueError):
        validate("SELECT u.nonexistent FROM users u")


def _template_catalog(region_open: bool) -> SnapshotCatalog:
    return SnapshotCatalog.from_snapshot(
        {
            "tables": {
                "customers": [
                    {"name": "id"},
                    {"name": "region_code", "exposed": region_open},
                    {"name": "phone", "exposed": False},
                ],
                "sales_orders": [
                    {"name": "customer_id"},
                    {"name": "order_date"},
                    {"name": "status"},
                    {"name": "total_amount"},
                ],
            }
        }
    )


@pytest.mark.parametrize("region_open", [True, False])
def test_fixed_template_query_runs_only_on_open_columns(
    monkeypatch, region_open
) -> None:
    from app.modules.analysis.data.template_query import TemplateQueryTool
    from app.modules.analysis.tool_protocol import ToolInput

    ran: list[str] = []
    monkeypatch.setattr(
        "app.modules.analysis.data.template_query.execute_registered_readonly_query",
        lambda sql, parameters, *, data_source: ran.append(sql) or (["region"], []),
    )
    tool = TemplateQueryTool(snapshot_catalog=_template_catalog(region_open))
    result = tool.execute(
        ToolInput(
            parameters={
                "query_id": "regional_revenue_comparison",
                "current_month": "2026-06-01",
                "comparison_month": "2026-05-01",
            }
        )
    )

    assert bool(ran) is region_open
    if not region_open:
        assert result.error_code == "template_query_not_registered"


# codex #2137 finding 1: a whole-row reference reads every column of the row.
@pytest.mark.parametrize(
    "sql",
    [
        "SELECT u FROM users u",
        "SELECT u::text FROM users u",
        "SELECT (u).* FROM users u",
        "SELECT (u).salary FROM users u",
        "SELECT users FROM users",
        "SELECT c.name FROM customers c WHERE EXISTS (SELECT 1 FROM users u WHERE u::text LIKE '%9%')",
    ],
)
def test_a_whole_row_of_a_table_with_closed_columns_is_refused(sql: str) -> None:
    with pytest.raises(ValueError, match="未登记"):
        validate(sql)


def test_a_whole_row_of_a_fully_open_table_still_passes() -> None:
    validate("SELECT c::text FROM customers c")


# codex #2137 finding 2: closing a column later drops its stored values.
def test_closing_a_column_drops_its_stored_entity_values() -> None:
    catalog = {
        "tables": {"customers": [{"name": "name"}, {"name": "salary"}]},
        "entity_values": {"customers.name": ["华东"], "customers.salary": ["9000"]},
    }
    opened, _, _ = apply_exposure(catalog, {"customers": ["name", "salary"]})
    assert opened["entity_values"]["customers.salary"] == ["9000"]
    closed, _, _ = apply_exposure(opened, {"customers": ["name"]})
    assert closed["entity_values"] == {"customers.name": ["华东"]}


# codex #2137 finding 3: a closed column must not hide a broken join.
def test_a_join_to_an_unknown_column_fails_even_beside_a_closed_column() -> None:
    snapshot = {
        **SNAPSHOT,
        "joins": [
            {
                "left_table": "payroll",
                "left_column": "user_id",
                "right_table": "users",
                "right_column": "does_not_exist",
            }
        ],
    }
    with pytest.raises(ValueError, match="unknown"):
        SnapshotCatalog.from_snapshot(snapshot)
