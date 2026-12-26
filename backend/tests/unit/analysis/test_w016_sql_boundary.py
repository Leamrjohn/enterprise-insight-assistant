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
            "orders": [{"name": "id"}, {"name": "user_id"}, {"name": "user"}],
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
    masked = _mask_sensitive_rows(rows)
    assert masked == [(None, None, None, 1.5)]
    assert masked.non_finite  # #270: these blanks are records, not missing ones
    assert not _mask_sensitive_rows([(None, 1.5)]).non_finite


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


REG_TYPES = [
    "regclass",
    "regrole",
    "regproc",
    "regprocedure",
    "regtype",
    "regnamespace",
    "regoper",
    "regoperator",
    "regconfig",
    "regdictionary",
    "regcollation",
]


@pytest.mark.parametrize("name", REG_TYPES)
@pytest.mark.parametrize(
    "form",
    [
        "id::{}",
        "id::{}::text",
        "CAST(id AS {})",
        "CAST(id AS pg_catalog.{})",
        'id::"{}"',
        "{} '1'",
        "{}(id)",
        "id::{}[]",
    ],
)
def test_object_identifier_types_are_refused(name, form):
    with pytest.raises(ValueError):
        _validate(f"SELECT {form.format(name)} FROM orders")


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id FROM orders WHERE 'users'::regclass IS NOT NULL",
        "SELECT o.id FROM orders o JOIN users u ON u.id = o.id::regclass",
        "WITH a AS (SELECT id::regrole AS x FROM orders) SELECT x FROM a",
        "SELECT id FROM orders ORDER BY id::regclass",
        "SELECT id::oid FROM orders",
        "SELECT id::aclitem FROM orders",
        "SELECT id::orders FROM orders",
        "SELECT id::bit(80000000) FROM orders",
    ],
)
def test_only_ordinary_cast_types_pass(sql):
    with pytest.raises(ValueError, match="类型"):
        _validate(sql)


@pytest.mark.parametrize(
    "cast",
    [
        "text",
        "varchar(4000)",
        "char(7)",
        "int8",
        "numeric(18, 2)",
        "double precision",
        "boolean",
        "date",
        "timestamp(0) without time zone",
        "timestamptz",
        "interval day to second",
        "jsonb",
        "text[]",
    ],
)
def test_ordinary_casts_still_pass(cast):
    _validate(f"SELECT id::{cast} FROM orders")


@pytest.mark.parametrize(
    "length", ["1001", "10_000_000", "'10000000'", "0x989680", "id"]
)
@pytest.mark.parametrize("name", ["char", "character", "bpchar", "nchar"])
def test_a_padded_type_cannot_be_long(name, length):
    with pytest.raises(ValueError):
        _validate(f"SELECT id::{name}({length}) FROM orders")


@pytest.mark.parametrize(
    "call",
    [
        "format('%s', id)",
        "format('%200000000s', id)",
        "space(200000000)",
        "generate_series(1, 1000000000)",
        "pg_catalog.generate_series(1, 1000000000)",
        "date_bin(interval '100000 days', now()::timestamp, id)",
        "uuid(id)",
        "unnest(generate_date_array('2020-01-01', '9020-01-01', interval '1 day'))",
        "unnest(generate_timestamp_array('2020-01-01', '9020-01-01', interval '1 day'))",
        "json_object('a': 1 RETURNING char(10000000))",
        "json_objectagg(id: 1 RETURNING char(10000000))",
        "current_schemas(true)",
    ],
)
def test_amplifying_and_schema_functions_are_refused(call):
    with pytest.raises(ValueError):
        _validate(f"SELECT {call} FROM orders")
    with pytest.raises(ValueError):
        _validate(f"SELECT o.id FROM orders o JOIN LATERAL {call} AS r(x) ON true")


@pytest.mark.parametrize(
    "word",
    [
        "user",
        "USER",
        "current_user",
        "session_user",
        "system_user",
        "current_role",
        "current_catalog",
        "current_schema",
    ],
)
@pytest.mark.parametrize(
    "form",
    [
        "SELECT {} FROM orders",
        "SELECT id FROM orders WHERE {} = 'x'",
        "SELECT 'a' ^@ {} FROM orders",
        "SELECT date_trunc({}, id) FROM orders",
        "SELECT r.x FROM orders o JOIN LATERAL {} AS r(x) ON true",
        "SELECT ({})::text FROM orders",
    ],
)
def test_account_and_database_keywords_are_refused(word, form):
    with pytest.raises(ValueError):
        _validate(form.format(word))


@pytest.mark.parametrize(
    "sql",
    [
        'SELECT "user" FROM orders',
        "SELECT o.user FROM orders o",
        "SELECT id AS user FROM orders",
        "SELECT id FROM orders WHERE id::text = 'user' -- user",
    ],
)
def test_the_same_words_as_names_or_text_pass(sql):
    _validate(sql)


@pytest.mark.parametrize("value", ["@id", "$1", ":id", "%(id)s"])
def test_parameters_and_the_abs_operator_are_refused(value):
    with pytest.raises(ValueError):
        _validate(f"SELECT {value} FROM orders")
