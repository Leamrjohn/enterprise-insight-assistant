import pytest
from app.modules.analysis.data.sql_executor import (
    _apply_row_limit,
    execute_readonly_sql,
)

ALLOWED_TABLES = {
    "customers",
    "products",
    "sales_orders",
    "sales_order_items",
    "complaints",
}


@pytest.mark.skip(reason="需要 Docker 业务数据库，本地非 E2E 环境跳过")
def test_execute_select_returns_data():
    columns, rows = execute_readonly_sql(
        "SELECT * FROM sales_orders LIMIT 3",
        allowed_tables=ALLOWED_TABLES,
    )
    assert len(columns) == 8
    assert len(rows) == 3
    assert rows[0] is not None


@pytest.mark.skip(reason="需要 Docker 业务数据库，本地非 E2E 环境跳过")
def test_auto_limit_applied():
    _columns, rows = execute_readonly_sql(
        "SELECT * FROM sales_orders",
        allowed_tables=ALLOWED_TABLES,
        max_rows=5,
    )
    assert len(rows) <= 5


def test_auto_limit_handles_a_single_trailing_semicolon():
    assert _apply_row_limit("SELECT sales_orders.id FROM sales_orders;", 5) == (
        "SELECT sales_orders.id FROM sales_orders LIMIT 5"
    )


def test_existing_limit_is_preserved_with_a_trailing_semicolon():
    assert _apply_row_limit("SELECT sales_orders.id FROM sales_orders LIMIT 3;", 5) == (
        "SELECT sales_orders.id FROM sales_orders LIMIT 3"
    )


@pytest.mark.parametrize(
    ("sql", "executed"),
    [
        (
            'SELECT U&"\\0069d" FROM sales_orders LIMIT 3',
            'SELECT U & "\\0069d" FROM sales_orders LIMIT 3',
        ),
        (
            "SELECT id -- /* note\nFROM sales_orders /* x */ LIMIT 3",
            "SELECT id FROM sales_orders LIMIT 3",
        ),
    ],
)
def test_the_checked_tree_is_executed_not_the_original_text(sql, executed):
    assert _apply_row_limit(sql, 5) == executed


@pytest.mark.parametrize("limit", ["", " LIMIT 3"])
@pytest.mark.parametrize(
    "columns",
    [
        # Text inside a string literal must never come out as code.
        "name::json ->> 'a'', phone, ''b'",
        "name::json ->> 'a'', user, ''b'",
        "name::json ->> 'a'', U&\"\\0070hone\", ''b'",
        "name::json ->> 'x'' || (SELECT string_agg(usename, '','') FROM pg_catalog.pg_user) || '''",
        "date_part('epoch FROM order_date), pg_sleep(10), extract(epoch', order_date)",
        "json_extract_path_text(name::json, 'a'', phone, ''b')",
        "date_add(order_date, '1'' , phone, ''day')",
        # Written back with another meaning.
        "100 / mod(id, 7)",
        "date_add(order_date, interval '1 day')",
        "date_trunc('month', order_date, 'Asia/Shanghai')",
        "date_trunc('day', order_date, 'Asia/Shanghai'), order_date AT TIME ZONE 'Asia/Shanghai'",
        "date_trunc('day', order_date, tz)",
        "date_trunc('day', order_date, (SELECT usename FROM pg_user))",
        # The dropped text also stands elsewhere in the query.
        "date_trunc('day', order_date, 'UTC'), '2026-01-01 00:00 UTC'",
        "to_char(date_trunc('day', order_date, 'UTC'), 'YYYY-MM-DD \"UTC\"')",
        "date_trunc('day', order_date, 'Asia/Shanghai'), '时区 Asia/Shanghai' AS note",
        "date_trunc('day', order_date, tz) AS d, 'tz'",
        "\"date_trunc\"('day', order_date, zone), 'zone'",
        "date_trunc/**/('day', coalesce(a, b), zone)",
        "interval 'P1M', 'xP1M'",
        "interval '1 week ago', '1 week ago'",
        "interval(0) '1 day'",
        "name::text || 1_000 || '_000'",
        "to_char(order_date, 'iyyy-iw')",
        "to_char(order_date, 'fmmonth')",
        "interval 'P1M'",
        "1_000",
        "$$a$$",
    ],
)
def test_sql_that_cannot_be_written_back_faithfully_is_refused(columns, limit):
    with pytest.raises(ValueError):
        _apply_row_limit(f"SELECT {columns} FROM sales_orders{limit}", 5)


@pytest.mark.parametrize(
    "columns",
    [
        "AVG(id) OVER (ORDER BY id ROWS 6 PRECEDING)",
        "SUM(id) OVER (ORDER BY id ROWS UNBOUNDED PRECEDING)",
        "100 / (id % 7)",
        "to_char(order_date, 'IYYY-IW')",
        "date_trunc('day', coalesce(a, b, c))",
        "date_trunc('day', (ARRAY[a, b, c])[1]), 1, 2",
        "order_date::timestamp without time zone",
        "order_date::timestamp(0) without time zone",
        "order_date::timestamp with time zone",
        "order_date::time without time zone",
        "CAST(order_date AS timestamp without time zone)",
        "trim(both from name)",
        "order_date - interval '1' day",
        "to_char(order_date, 'yyyy-mm-dd hh24:mi')",
        "date_trunc('day', order_date), date_trunc('day', paid_at)",
        'now(), id::int8, name AS "名称"',
        "ROUND(AVG(id), 2)",
        "ROUND(id::float / 3, 2)",
        "ROUND(id::numeric, 2)",
        "ROUND(3.14159, 2)",
        "name::json #>> '{a'', phone, ''b}'",
        "'it''s', '100%', '-- x', 'Asia/Shanghai'",
        "date_part('year', order_date)",
        'to_char(order_date, \'YYYY"年"MM"月"\')',
        "order_date + interval '1 month 2 days'",
        "date_trunc('month', order_date AT TIME ZONE 'Asia/Shanghai')",
    ],
)
def test_ordinary_expressions_are_written_back(columns):
    _apply_row_limit(f"SELECT {columns} FROM sales_orders", 5)


@pytest.mark.parametrize(
    "grouping",
    ["ROLLUP (name)", "CUBE (name)", "GROUPING SETS ((name), ())", "name, ROLLUP (id)"],
)
def test_subtotals_get_the_row_cap(grouping):
    sql = f"SELECT name, SUM(id) FROM sales_orders GROUP BY {grouping}"
    assert _apply_row_limit(sql, 5).endswith(" LIMIT 5")


def test_an_unclosed_string_is_a_validation_error():
    with pytest.raises(ValueError, match="语法错误"):
        _apply_row_limit("SELECT 'abc FROM sales_orders", 5)


def test_existing_large_limit_is_capped():
    assert _apply_row_limit(
        "SELECT sales_orders.id FROM sales_orders LIMIT 100000;", 5
    ) == ("SELECT sales_orders.id FROM sales_orders LIMIT 5")


def test_limit_token_in_a_literal_does_not_bypass_the_cap():
    assert _apply_row_limit("SELECT 'LIMIT' AS marker FROM sales_orders", 5) == (
        "SELECT 'LIMIT' AS marker FROM sales_orders LIMIT 5"
    )


@pytest.mark.parametrize("sql", ["DELETE FROM sales_orders", "SELECT 1; SELECT 2"])
def test_row_limit_requires_one_select(sql):
    with pytest.raises(ValueError):
        _apply_row_limit(sql, 5)


def test_invalid_sql_rejected():
    try:
        execute_readonly_sql("DELETE FROM orders", allowed_tables=ALLOWED_TABLES)
        assert False
    except ValueError as e:
        assert "仅允许SELECT" in str(e)


class _RecordingCursor:
    """Stands in for a psycopg cursor; keeps the SQL text of every statement."""

    description = (("amount",),)

    def __init__(self, statements: list[str]) -> None:
        self.statements = statements

    def execute(self, query, params=None) -> None:
        text = query if isinstance(query, str) else query.as_string(None)
        self.statements.append(text)

    def fetchall(self):
        return [(100,)]

    def close(self) -> None:
        pass


class _RecordingConnection:
    def __init__(self, statements: list[str]) -> None:
        self.statements = statements

    def cursor(self) -> _RecordingCursor:
        return _RecordingCursor(self.statements)

    def close(self) -> None:
        pass


def _record_session(monkeypatch, schema: str) -> list[str]:
    from app.modules.analysis.data import sql_executor

    statements: list[str] = []
    monkeypatch.setattr(
        sql_executor,
        "resolve_connection",
        lambda _source: {
            "host": "db",
            "port": 5432,
            "dbname": "business",
            "user": "reader",
            "password": "x",
            "schema": schema,
        },
    )
    monkeypatch.setattr(
        sql_executor.psycopg,
        "connect",
        lambda **_kwargs: _RecordingConnection(statements),
    )
    return statements


def _source():
    from app.modules.organizations.models import BusinessDataSource

    return BusinessDataSource(company_id=2, dialect="postgresql")


def _search_path_before_query(statements: list[str], query_prefix: str) -> str:
    query_at = next(i for i, s in enumerate(statements) if s.startswith(query_prefix))
    paths = [s for s in statements[:query_at] if "search_path" in s]
    assert paths, f"no search_path set before the query: {statements}"
    return paths[-1]


def test_model_sql_runs_inside_the_sources_own_schema(monkeypatch):
    """S04-F02: unqualified tables must resolve in the tenant schema, never public."""
    statements = _record_session(monkeypatch, "tenant_b")

    execute_readonly_sql(
        "SELECT amount FROM sales_orders",
        {"sales_orders"},
        data_source=_source(),
    )

    assert _search_path_before_query(statements, "SELECT amount") == (
        'SET LOCAL search_path TO "tenant_b"'
    )


def test_registered_query_runs_inside_the_sources_own_schema(monkeypatch):
    from app.modules.analysis.data.sql_executor import (
        execute_registered_readonly_query,
    )

    statements = _record_session(monkeypatch, "tenant_b")

    execute_registered_readonly_query(
        "SELECT amount FROM sales_orders WHERE id = %(id)s",
        {"id": 1},
        data_source=_source(),
    )

    assert _search_path_before_query(statements, "SELECT amount") == (
        'SET LOCAL search_path TO "tenant_b"'
    )


def test_schema_name_is_quoted_as_one_identifier(monkeypatch):
    statements = _record_session(monkeypatch, 'x"; SET ROLE postgres; --')

    execute_readonly_sql(
        "SELECT amount FROM sales_orders",
        {"sales_orders"},
        data_source=_source(),
    )

    assert _search_path_before_query(statements, "SELECT amount") == (
        'SET LOCAL search_path TO "x""; SET ROLE postgres; --"'
    )


def test_mobile_numbers_in_results_are_masked():
    from app.modules.analysis.data.sql_executor import _mask_sensitive_rows

    rows = [("王女士 13812345678，备用 15987654321", 13812345678, None)]

    assert _mask_sensitive_rows(rows) == [
        ("王女士 138****5678，备用 159****4321", 13812345678, None)
    ]
