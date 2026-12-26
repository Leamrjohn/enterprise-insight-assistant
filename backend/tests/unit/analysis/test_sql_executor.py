import pytest
from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
from app.modules.analysis.data.sql_executor import execute_readonly_sql
from app.modules.analysis.data.sql_validator import validate_sql, with_row_limit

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


ORDERS = SnapshotCatalog.from_snapshot(
    {
        "tables": {
            "sales_orders": [
                {"name": name}
                for name in ("id", "name", "order_date", "paid_at", "tz", "a", "b")
            ]
        }
    }
)


def _executed(sql: str) -> str:
    """What execute_readonly_sql sends to the database, capped at 5 rows."""
    validate_sql(sql, {"sales_orders"}, catalog=ORDERS)
    return with_row_limit(sql, 5)


@pytest.mark.parametrize(
    ("sql", "executed"),
    [
        ("SELECT id FROM sales_orders;", "SELECT id FROM sales_orders\nLIMIT 5"),
        ("SELECT id FROM sales_orders LIMIT 3;", "SELECT id FROM sales_orders LIMIT 3"),
        (
            "SELECT id -- /* note\nFROM sales_orders /* x */ LIMIT 3 -- 完",
            "SELECT id -- /* note\nFROM sales_orders /* x */ LIMIT 3 -- 完",
        ),
        (
            "SELECT id AS 编号 FROM sales_orders -- 😀 LIMIT 3",
            "SELECT id AS 编号 FROM sales_orders -- 😀 LIMIT 3\nLIMIT 5",
        ),
        (
            "SELECT '😀LIMIT; 中' AS marker FROM sales_orders ; -- end",
            "SELECT '😀LIMIT; 中' AS marker FROM sales_orders \nLIMIT 5",
        ),
        (
            "SELECT id FROM sales_orders OFFSET 2",
            "SELECT id FROM sales_orders OFFSET 2\nLIMIT 5",
        ),
        (
            "SELECT id FROM sales_orders FETCH FIRST 2 ROWS ONLY",
            "SELECT id FROM sales_orders FETCH FIRST 2 ROWS ONLY",
        ),
    ],
)
def test_the_original_text_is_executed(sql, executed):
    assert _executed(sql) == executed


@pytest.mark.parametrize(
    "limit",
    [
        "LIMIT 100000",
        "LIMIT ALL",
        "LIMIT NULL",
        "LIMIT 2 + 2",
        "LIMIT -1",
        "LIMIT 99999999999",
        "LIMIT (SELECT count(*) FROM sales_orders)",
        "FETCH FIRST 6 ROWS ONLY",
        "FETCH FIRST 2 ROWS WITH TIES",
    ],
)
def test_any_other_limit_is_capped_from_outside(limit):
    sql = f"SELECT id FROM sales_orders ORDER BY id {limit} -- x"
    assert _executed(sql) == f"SELECT * FROM (\n{sql}\n) AS limited LIMIT 5"


@pytest.mark.parametrize("ending", ["", " ORDER BY 1 NULLS LAST LIMIT 3"])
@pytest.mark.parametrize(
    "columns",
    [
        # Text inside a string literal must never come out as code.
        "name::json ->> 'a'', phone, ''b'",
        "name::json ->> 'a'', user, ''b'",
        "name::json ->> 'x'' || (SELECT string_agg(usename, '','') FROM pg_catalog.pg_user) || '''",
        "date_part('epoch FROM order_date), pg_sleep(10), extract(epoch', order_date)",
        "json_extract_path_text(name::json, 'a'', phone, ''b')",
        # These were refused only because sqlglot wrote them back wrongly.
        "100 / mod(id, 7)",
        "to_char(order_date, 'iyyy-iw')",
        "to_char(order_date, 'fmmonth')",
        "name NOT LIKE ALL (ARRAY['%test%', '%demo%'])",
        "percentile_cont(0.5) WITHIN GROUP (ORDER BY id)",
        # Ordinary expressions.
        "AVG(id) OVER (ORDER BY id ROWS 6 PRECEDING)",
        "SUM(id) OVER (ORDER BY id ROWS UNBOUNDED PRECEDING)",
        "100 / (id % 7)",
        "to_char(order_date, 'IYYY-IW')",
        "date_trunc('day', coalesce(order_date, paid_at, now()))",
        "date_trunc('day', (ARRAY[order_date, paid_at])[1]), 1, 2",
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
        "ROUND(3.14159, 2), 1e3, .5",
        "name::json #>> '{a'', phone, ''b}'",
        "'it''s', '100%', '-- x', 'Asia/Shanghai'",
        "date_part('year', order_date)",
        'to_char(order_date, \'YYYY"年"MM"月"\')',
        "order_date + interval '1 month 2 days'",
        "date_trunc('month', order_date AT TIME ZONE 'Asia/Shanghai')",
        "(order_date, paid_at) OVERLAPS (order_date, interval '1 day')",
        "name LIKE 'a!%' ESCAPE '!', name SIMILAR TO 'a|b'",
        "make_interval(days => 7), id BETWEEN 1 AND 2, -id",
    ],
)
def test_expressions_are_sent_as_written(columns, ending):
    sql = f"SELECT {columns} FROM sales_orders{ending}"
    assert _executed(sql) == (sql if ending else f"{sql}\nLIMIT 5")


@pytest.mark.parametrize("limit", ["", " LIMIT 3"])
@pytest.mark.parametrize(
    "columns",
    [
        # The metric checks read the text with sqlglot, which misreads these.
        "date_trunc('month', order_date, 'Asia/Shanghai')",
        "date_trunc('day', order_date, 'Asia/Shanghai'), order_date AT TIME ZONE 'Asia/Shanghai'",
        "date_trunc('day', order_date, tz)",
        "date_trunc('day', order_date, (SELECT usename FROM pg_user))",
        "date_trunc('day', order_date, 'UTC'), '2026-01-01 00:00 UTC'",
        "to_char(date_trunc('day', order_date, 'UTC'), 'YYYY-MM-DD \"UTC\"')",
        "date_trunc('day', order_date, tz) AS d, 'tz'",
        "\"date_trunc\"('day', order_date, tz), 'zone'",
        "date_trunc/**/('day', coalesce(a, b), tz)",
        "interval 'P1M', 'xP1M'",
        "interval 'P1M'",
        "' p1m'::interval",
        "CAST('@ 1 day' AS interval)",
        "interval '1 week ago', '1 week ago'",
        "interval(0) '1 day'",
        "name::text || 1_000 || '_000'",
        "1_000",
        "0x1F",
        "$$a$$",
        "$x$a$x$",
        "E'a\\'b'",
        "U&'\\0061'",
        'U&"\\0069d"',
        "B'101'",
        "date_add(order_date, '1'' , phone, ''day')",
        "date_add(order_date, interval '1 day')",
    ],
)
def test_sql_that_another_check_would_misread_is_refused(columns, limit):
    with pytest.raises(ValueError):
        _executed(f"SELECT {columns} FROM sales_orders{limit}")


@pytest.mark.parametrize(
    "grouping",
    ["ROLLUP (name)", "CUBE (name)", "GROUPING SETS ((name), ())", "name, ROLLUP (id)"],
)
def test_subtotals_get_the_row_cap(grouping):
    sql = f"SELECT name, SUM(id) FROM sales_orders GROUP BY {grouping}"
    assert _executed(sql).endswith("\nLIMIT 5")


def test_an_unclosed_string_is_a_validation_error():
    with pytest.raises(ValueError, match="语法错误"):
        with_row_limit("SELECT 'abc FROM sales_orders", 5)


@pytest.mark.parametrize("sql", ["DELETE FROM sales_orders", "SELECT 1; SELECT 2"])
def test_row_limit_requires_one_select(sql):
    with pytest.raises(ValueError):
        with_row_limit(sql, 5)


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
        "SELECT total_amount FROM sales_orders",
        {"sales_orders"},
        data_source=_source(),
    )

    assert _search_path_before_query(statements, "SELECT total_amount") == (
        'SET LOCAL search_path TO "tenant_b"'
    )


def test_backslashes_are_read_as_the_validator_reads_them(monkeypatch):
    """W0-16: with the setting off, the database would not end 'a\\' there."""
    statements = _record_session(monkeypatch, "tenant_b")

    execute_readonly_sql(
        "SELECT 'a\\' AS x FROM sales_orders", {"sales_orders"}, data_source=_source()
    )

    query_at = next(i for i, s in enumerate(statements) if s.startswith("SELECT 'a"))
    assert "SET LOCAL standard_conforming_strings = on" in statements[:query_at]


def test_registered_query_runs_inside_the_sources_own_schema(monkeypatch):
    from app.modules.analysis.data.sql_executor import (
        execute_registered_readonly_query,
    )

    statements = _record_session(monkeypatch, "tenant_b")

    execute_registered_readonly_query(
        "SELECT total_amount FROM sales_orders WHERE id = %(id)s",
        {"id": 1},
        data_source=_source(),
    )

    assert _search_path_before_query(statements, "SELECT total_amount") == (
        'SET LOCAL search_path TO "tenant_b"'
    )


def test_schema_name_is_quoted_as_one_identifier(monkeypatch):
    statements = _record_session(monkeypatch, 'x"; SET ROLE postgres; --')

    execute_readonly_sql(
        "SELECT total_amount FROM sales_orders",
        {"sales_orders"},
        data_source=_source(),
    )

    assert _search_path_before_query(statements, "SELECT total_amount") == (
        'SET LOCAL search_path TO "x""; SET ROLE postgres; --"'
    )


def test_the_sql_tool_says_when_a_blank_was_a_stored_nan(monkeypatch):
    """#270: the blank must not later pass for "no records"."""
    from app.modules.analysis.data.sql_tool import SQLTool
    from app.modules.analysis.tool_protocol import ToolInput

    _record_session(monkeypatch, "tenant_b")
    monkeypatch.setattr(_RecordingCursor, "fetchall", lambda _self: [(float("nan"),)])

    result = SQLTool(data_source=_source(), snapshot_catalog=ORDERS).execute(
        ToolInput(
            parameters={"sql": "SELECT SUM(o.a) AS amount FROM sales_orders AS o"}
        )
    )

    assert result.data == {
        "columns": ["amount"],
        "rows": [(None,)],
        "non_finite": True,
    }


def test_mobile_numbers_in_results_are_masked():
    from app.modules.analysis.data.sql_executor import _mask_sensitive_rows

    rows = [("王女士 13812345678，备用 15987654321", 13812345678, None)]

    assert _mask_sensitive_rows(rows) == [
        ("王女士 138****5678，备用 159****4321", 13812345678, None)
    ]
