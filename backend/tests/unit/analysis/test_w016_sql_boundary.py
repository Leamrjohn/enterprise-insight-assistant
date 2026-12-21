"""W0-16: account secrets, multiplied tables, masking and non-finite values."""

from decimal import Decimal

import pytest
from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
from app.modules.analysis.data.sql_executor import _mask_sensitive_rows
from app.modules.analysis.data.sql_validator import validate_sql

CATALOG = SnapshotCatalog.from_snapshot(
    {
        "tables": {
            "users": [
                {"name": "id"},
                {"name": "name"},
                {"name": "password_hash"},
                {"name": "access_token"},
                {"name": "token_count"},
            ],
            "orders": [{"name": "id"}, {"name": "user_id"}],
        },
        "joins": [],
    }
)


def _validate(sql: str) -> None:
    validate_sql(sql, set(CATALOG.tables), catalog=CATALOG)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT password_hash FROM users",
        "SELECT u.name FROM users u WHERE u.access_token = 'x'",
    ],
)
def test_account_secrets_are_refused(sql):
    with pytest.raises(ValueError, match="账号凭据"):
        _validate(sql)


def test_an_ordinary_column_with_token_in_its_name_passes():
    _validate("SELECT token_count FROM users")


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT o.id FROM orders o, orders b",
        "SELECT o.id FROM orders o CROSS JOIN users u",
    ],
)
def test_tables_multiplied_without_a_condition_are_refused(sql):
    with pytest.raises(ValueError, match="JOIN"):
        _validate(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT o.id FROM orders o JOIN users u ON u.id = o.user_id",
        "SELECT o.id FROM orders o LEFT JOIN users u USING (id)",
    ],
)
def test_joins_with_a_condition_pass(sql):
    _validate(sql)


def test_an_order_number_keeps_its_digits_and_an_integer_phone_is_masked():
    rows = [("20251213888888888", 13812345678, 13812345678)]
    assert _mask_sensitive_rows(rows, ["订单号", "手机号", "金额"]) == [
        ("20251213888888888", "138****5678", 13812345678)
    ]


def test_non_finite_values_become_null():
    rows = [(float("nan"), float("inf"), Decimal("NaN"), 1.5)]
    assert _mask_sensitive_rows(rows) == [(None, None, None, 1.5)]


@pytest.mark.parametrize(
    "sql",
    [
        # Aggregated CTEs side by side, as stored real queries do.
        (
            "WITH a AS (SELECT COUNT(*) AS n FROM orders), "
            "b AS (SELECT COUNT(*) AS m FROM users) SELECT a.n, b.m FROM a, b"
        ),
        # Many rows times one total row does not grow.
        (
            "WITH t AS (SELECT COUNT(*) AS total FROM orders) "
            "SELECT o.id, t.total FROM orders o CROSS JOIN t"
        ),
    ],
)
def test_aggregated_or_one_row_sides_may_sit_side_by_side(sql):
    _validate(sql)


def test_a_raw_cte_cannot_be_multiplied():
    with pytest.raises(ValueError, match="JOIN"):
        _validate("WITH a AS (SELECT id FROM orders) SELECT a.id FROM a, a AS b")
