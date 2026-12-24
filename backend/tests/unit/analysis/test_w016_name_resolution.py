"""W0-16: names are resolved as PostgreSQL resolves them, functions included.

Each query here was run on PostgreSQL 16 with a role that may read the open
columns only: the refused ones fail there or call a function nobody allowed.
"""

import pytest
from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
from app.modules.analysis.data.sql_validator import validate_sql

CATALOG = SnapshotCatalog.from_snapshot(
    {
        "tables": {
            "users": [
                {"name": "id"},
                {"name": "name"},
                *(
                    {"name": name, "exposed": False}
                    for name in ("phone", "text", "date", "count")
                ),
            ],
            "customers": [{"name": "id"}, {"name": "name"}, {"name": "amount"}],
            "shops": [{"name": "id"}, {"name": "phone"}],
        }
    }
)


def _validate(sql: str) -> None:
    validate_sql(sql, set(CATALOG.tables), catalog=CATALOG)


@pytest.mark.parametrize(
    "sql",
    [
        # Renaming a table's columns by position.
        "SELECT u.b FROM users u(a, b, c)",
        "SELECT c FROM users AS u(a, b, c)",
        # ON sees its own two sides, then the outer query, not shops joined later.
        (
            "SELECT id FROM users WHERE EXISTS (SELECT 1 FROM customers a "
            "JOIN customers b ON phone = '1' JOIN shops s ON s.id = b.id)"
        ),
        (
            "SELECT id FROM users u WHERE EXISTS (SELECT 1 FROM customers x "
            "JOIN customers y ON u.phone = '1' JOIN shops u ON u.id = y.id)"
        ),
        # A subquery sees its left neighbours only with LATERAL.
        (
            "SELECT id FROM users WHERE EXISTS (SELECT 1 FROM shops s "
            "JOIN (SELECT phone AS p FROM customers) t ON t.p = s.phone)"
        ),
        # The columns of unnest are not named after its alias here.
        "SELECT u.id, (SELECT phone FROM unnest(ARRAY[1], ARRAY[2]) AS phone) FROM users u",
        (
            "SELECT u.id, (SELECT phone FROM unnest(ARRAY[c]) AS phone) "
            "FROM users u JOIN customers c ON c.id = u.id"
        ),
        # PostgreSQL calls these columns "?column?", not text or date.
        "SELECT u.id, (SELECT text FROM (SELECT (SELECT 1 + 1)::text) s) FROM users u",
        "SELECT u.id, (SELECT count FROM (SELECT count(*) FROM shops) s) FROM users u",
        "SELECT u.id FROM users u JOIN shops s USING (phone)",
        "SELECT u.id FROM users u NATURAL JOIN shops s",
        "SELECT j.phone FROM (users u JOIN customers c ON c.id = u.id) AS j",
        "SELECT count(*) FROM users GROUP BY GROUPING SETS ((phone), ())",
        "SELECT DISTINCT ON (phone) id FROM users",
        "SELECT id AS phone FROM users ORDER BY phone || ''",
        "SELECT sum(id) OVER (ORDER BY phone) AS phone FROM users",
        "SELECT sum(id) OVER w FROM users WINDOW w AS (PARTITION BY phone)",
        "SELECT string_agg(name, ',' ORDER BY phone) FROM users",
        "SELECT count(*) FILTER (WHERE phone = '1') FROM users",
        "SELECT id FROM users LIMIT (SELECT count(*) FROM shops WHERE users.phone = '1')",
        # LIMIT does not see the result's columns: this phone is users.phone.
        (
            "SELECT u.id FROM users u WHERE EXISTS (SELECT id AS phone FROM shops "
            "UNION ALL SELECT id FROM shops "
            "LIMIT (SELECT length(phone) FROM customers LIMIT 1))"
        ),
        "WITH t AS (SELECT * FROM users) SELECT id FROM t",
        "SELECT x.id FROM (SELECT id FROM shops UNION ALL SELECT phone::int FROM users) x",
        "SELECT ARRAY(SELECT u FROM users u)",
        "SELECT count(u) FROM users u",
        "SELECT id FROM users WHERE (users) IS NOT NULL",
        "SELECT (users.*) IS NULL FROM users",
        "SELECT public.users.phone FROM users",
        "SELECT ctid FROM users",
        "SELECT users.tableoid FROM users",
    ],
)
def test_closed_columns_cannot_be_reached(sql):
    with pytest.raises(ValueError):
        _validate(sql)


HIDING_PLACES = [
    "SELECT {} FROM customers",
    "SELECT count(*) AS n FROM customers WHERE {} = 1",
    "SELECT name FROM customers GROUP BY name HAVING {} = 1",
    "SELECT 1 AS n FROM customers GROUP BY {}",
    "SELECT 1 AS n FROM customers GROUP BY ROLLUP ({})",
    "SELECT id FROM customers ORDER BY {}",
    "SELECT DISTINCT ON ({}) id FROM customers",
    "SELECT sum(id) OVER w FROM customers WINDOW w AS (ORDER BY {})",
    "SELECT sum(id) OVER (PARTITION BY {}) FROM customers",
    "SELECT sum(id) OVER (ORDER BY id ROWS {} PRECEDING) FROM customers",
    "SELECT count(*) FILTER (WHERE {} = 1) FROM customers",
    "SELECT array_agg(id ORDER BY {}) FROM customers",
    "SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY {}) FROM customers",
    "SELECT id FROM customers LIMIT {}",
    "SELECT id FROM customers OFFSET {}",
    "SELECT a.id FROM customers a JOIN customers b ON {} = 1",
    "SELECT a.id FROM customers a JOIN LATERAL unnest(ARRAY[{}]) g(x) ON true",
    "SELECT a.id FROM customers a JOIN (SELECT {} AS x) b ON true",
    "SELECT (ARRAY[1, 2])[{}] FROM customers",
    "SELECT CASE {} WHEN 1 THEN 1 ELSE 2 END FROM customers",
    "SELECT id FROM customers WHERE ({}, 1) IN ((1, 1))",
    "WITH t AS (SELECT {} AS x) SELECT t.x FROM t JOIN customers c ON true",
    *(
        f"SELECT a.id FROM customers a JOIN ({body}) b(x) ON true"
        for rows in (
            "SELECT id FROM shops UNION ALL SELECT id FROM shops",
            "VALUES (1)",
        )
        for body in (
            f"{rows} ORDER BY {{}}",
            f"{rows} LIMIT {{}}",
            f"{rows} OFFSET {{}}",
        )
    ),
    "SELECT a.id FROM customers a JOIN (VALUES (1), ({})) b(x) ON true",
    "SELECT a.id FROM customers a JOIN (SELECT 1 UNION ALL SELECT {}) b(x) ON true",
    "SELECT a.id FROM customers a JOIN (WITH t AS (SELECT {} AS x) SELECT x FROM t UNION ALL SELECT 1) b(x) ON true",
    "SELECT a.id FROM customers a JOIN (WITH t AS (SELECT {} AS x) VALUES ((SELECT x FROM t))) b(x) ON true",
]


@pytest.mark.parametrize("place", HIDING_PLACES)
@pytest.mark.parametrize(
    "query",
    [
        "(SELECT count(*) FROM pg_user)",
        "(SELECT count(*) FROM other.customers)",
        "(SELECT count(*) FROM users WHERE phone = '1')",
    ],
)
def test_every_clause_is_checked(place, query):
    with pytest.raises(ValueError):
        _validate(place.format(query))


@pytest.mark.parametrize("place", HIDING_PLACES)
def test_an_open_query_may_stand_in_most_of_them(place):
    """So the refusals above come from what the query reads, not from its place."""
    sql = place.format("(SELECT count(*) FROM shops)")
    if "VALUES (1) " in sql:
        with pytest.raises(ValueError, match="VALUES"):
            _validate(sql)
    else:
        _validate(sql)


@pytest.mark.parametrize(
    "sql",
    [
        # value.name and (value).name call the function "name".
        "SELECT (5.0::float8).pg_sleep FROM customers",
        "SELECT g.pg_sleep FROM customers c JOIN LATERAL unnest(ARRAY[5.0]) g ON true",
        "SELECT g.pg_sleep FROM customers c JOIN LATERAL unnest(ARRAY[5.0]) g(x) ON true",
        "SELECT pg_typeof.pg_typeof FROM customers c JOIN LATERAL unnest(ARRAY[1], ARRAY[2]) AS pg_typeof ON true",
        "SELECT c.to_jsonb FROM customers c",
        "SELECT s.to_jsonb FROM (SELECT id FROM customers) s",
        "SELECT (c).to_jsonb FROM customers c",
        "SELECT (SELECT c FROM customers c LIMIT 1).pg_typeof FROM customers",
        "SELECT (c).* FROM customers c",
        # Written by the grammar as calls or operators.
        "SELECT treat(id AS regclass) FROM customers",
        "SELECT collation for (name) FROM customers",
        "SELECT id OPERATOR(pg_catalog.+) 1 FROM customers",
        "SELECT pg_catalog.timezone('UTC', now()) FROM customers",
        "SELECT pg_catalog.pg_sleep(1) FROM customers",
        "SELECT concat(VARIADIC ARRAY[name]) FROM customers",
        "SELECT id FROM customers ORDER BY id USING <",
        "SELECT c.id FROM customers c JOIN ROWS FROM (unnest(ARRAY[1])) g ON true",
        "SELECT c.id FROM customers c JOIN unnest(ARRAY[1]) WITH ORDINALITY g ON true",
        "SELECT id FROM customers TABLESAMPLE SYSTEM (10)",
        "SELECT xmlelement(name a, id) FROM customers",
        "SELECT ROW(id, name) FROM customers",
    ],
)
def test_no_way_around_the_function_list(sql):
    with pytest.raises(ValueError):
        _validate(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id FROM customers\0; DROP TABLE customers",
        "SELECT " + "NOT " * 20_000 + "true FROM customers",
        "SELECT " + "(" * 2_000 + "- " * 2_000 + "id" + ")" * 2_000 + " FROM customers",
        "SELECT * FROM Customers",
        "(SELECT id FROM customers)",
        "TABLE customers",
        "VALUES ((SELECT count(*) FROM customers))",
        "WITH a AS (SELECT id FROM customers) TABLE a",
        "WITH a AS (SELECT id FROM customers) VALUES ((SELECT count(*) FROM a))",
        "SELECT id FROM customers UNION ALL SELECT id FROM shops",
    ],
)
def test_statement_forms_that_stay_refused(sql):
    with pytest.raises(ValueError):
        _validate(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT s.name FROM (SELECT c.name::text FROM customers c) s",
        "SELECT s.count FROM (SELECT count(*) FROM customers) s",
        "SELECT count(*) FROM customers ORDER BY count",
        "SELECT name AS phone FROM users ORDER BY phone",
        "SELECT name AS n, count(*) FROM users GROUP BY n",
        "SELECT g FROM customers c JOIN LATERAL unnest(ARRAY[1, 2]) g ON true",
        "SELECT g.x FROM customers c JOIN LATERAL unnest(ARRAY[c.id]) AS g(x) ON true",
        "SELECT v.region FROM customers c JOIN (VALUES (1, '华东')) AS v(id, region) ON v.id = c.id",
        "SELECT t.n FROM customers c JOIN LATERAL (SELECT c.name AS n) t ON true",
        "WITH t(k, total) AS (SELECT name, sum(amount) FROM customers GROUP BY 1) SELECT k, total FROM t",
        "WITH t AS (SELECT * FROM customers) SELECT t.id, name FROM t ORDER BY amount",
        "SELECT x.id FROM (SELECT id FROM customers UNION ALL SELECT id FROM shops ORDER BY id) x",
        "SELECT c.id FROM customers c JOIN shops s USING (id) WHERE s.phone = '1'",
        "SELECT id FROM users u WHERE EXISTS (SELECT 1 FROM shops WHERE phone = u.name)",
        "SELECT sum(amount) OVER w FROM customers WINDOW w AS (PARTITION BY name ORDER BY id)",
        "SELECT name COLLATE \"C\" FROM customers WHERE (id, name) IN ((1, 'a'))",
        "SELECT CASE WHEN id = ANY (ARRAY[1, 2]) THEN 1 END FROM customers",
        "SELECT id FROM customers c WHERE amount > (SELECT avg(amount) FROM customers WHERE name = c.name)",
    ],
)
def test_ordinary_names_still_resolve(sql):
    _validate(sql)
