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


ONE = "WITH one AS (SELECT COUNT(*) AS c FROM orders) "


@pytest.mark.parametrize(
    "sql",
    [
        # Review #2058 A: a one-row table first must not excuse o1 × o2.
        ONE + "SELECT one.c, o1.id, o2.id FROM one, orders o1, orders o2",
        # #2062: nor after a conditioned join has made the left side many rows.
        ONE + "SELECT o1.id FROM one JOIN orders o1 ON o1.id = one.c, orders o2",
        # #2058 B: a window or a nested count keeps every row of orders.
        (
            "WITH a AS (SELECT id, COUNT(*) OVER () AS c FROM orders) "
            "SELECT a.id, u.id FROM a CROSS JOIN users u"
        ),
        (
            "WITH a AS (SELECT id, (SELECT COUNT(*) FROM users) AS c FROM orders) "
            "SELECT a.id, u.id FROM a, users u"
        ),
    ],
)
def test_review_bypasses_of_the_multiplication_rule_are_refused(sql):
    with pytest.raises(ValueError, match="JOIN"):
        _validate(sql)


def test_one_total_row_still_sits_beside_two_totals():
    _validate(
        ONE + ", two AS (SELECT COUNT(*) AS d FROM users) "
        "SELECT one.c, two.d, o.id FROM one, two, orders o"
    )


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM users",
        "SELECT u.* FROM users u",
        "WITH a AS (SELECT * FROM users) SELECT a.id FROM a",
        "SELECT o.id FROM orders o JOIN users u ON u.id = o.user_id, (SELECT * FROM users) s",
    ],
)
def test_a_star_over_a_table_with_secrets_is_refused(sql):
    with pytest.raises(ValueError, match="账号凭据"):
        _validate(sql)


def test_a_star_over_a_table_without_secrets_passes():
    _validate("SELECT o.*, u.name FROM orders o JOIN users u ON u.id = o.user_id")


@pytest.mark.parametrize(
    "sql",
    [
        # Review #2069: the reference name folds case like PostgreSQL does.
        "SELECT U.* FROM users u",
        "SELECT u.* FROM users U",
        "SELECT USERS.* FROM users",
        # PostgreSQL returns the whole row, secrets included, for a bare alias.
        "SELECT u FROM users u",
        "SELECT u.id FROM users u WHERE u::text LIKE '%x%'",
        "SELECT md5(u::text) FROM users u",
    ],
)
def test_case_and_whole_row_references_cannot_carry_secrets(sql):
    with pytest.raises(ValueError, match="账号凭据"):
        _validate(sql)


def test_a_column_named_like_an_alias_is_still_a_column():
    _validate("SELECT name FROM users name")
