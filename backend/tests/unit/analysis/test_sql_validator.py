"""受控经营数据 SQL 校验器的规则测试。"""

import pytest
from app.modules.analysis.catalog.semantic_catalog import BUSINESS_TABLES
from app.modules.analysis.data.sql_validator import validate_sql

ALLOWED_TABLES = set(BUSINESS_TABLES)


def validate(sql: str) -> None:
    validate_sql(sql, allowed_tables=ALLOWED_TABLES)


def test_allows_registered_tables_columns_and_join() -> None:
    validate(
        """
        SELECT o.total_amount, c.region_code
        FROM sales_orders AS o
        JOIN customers AS c ON o.customer_id = c.id
        WHERE o.status = 'delivered'
        """
    )


def test_allows_select_alias_only_in_order_by() -> None:
    validate(
        """
        SELECT
            DATE_TRUNC('month', o.order_date) AS month,
            SUM(o.total_amount) AS revenue
        FROM sales_orders AS o
        GROUP BY DATE_TRUNC('month', o.order_date)
        ORDER BY month
        """
    )


def test_allows_select_alias_in_group_by_and_order_by() -> None:
    validate(
        """
        SELECT
            EXTRACT(YEAR FROM o.order_date) AS yr,
            EXTRACT(MONTH FROM o.order_date) AS mon,
            SUM(o.total_amount) AS revenue
        FROM sales_orders AS o
        GROUP BY yr, mon
        ORDER BY yr, mon
        """
    )


def test_rejects_non_select_statement() -> None:
    with pytest.raises(ValueError, match="仅允许SELECT"):
        validate("DELETE FROM sales_orders")


def test_rejects_multiple_statements() -> None:
    with pytest.raises(ValueError, match="不允许执行多条SQL语句"):
        validate("SELECT o.id FROM sales_orders AS o; DELETE FROM sales_orders")


def test_allows_star_from_a_scoped_table() -> None:
    validate("SELECT o.* FROM sales_orders AS o")


def test_allows_cte_when_its_physical_table_is_scoped() -> None:
    validate(
        """
        WITH recent_orders AS (
            SELECT o.id FROM sales_orders AS o
        )
        SELECT r.id FROM recent_orders AS r
        """
    )


def test_allows_subquery_when_its_physical_table_is_scoped() -> None:
    validate(
        """
        SELECT r.id
        FROM (
            SELECT o.id FROM sales_orders AS o
        ) AS r
        """
    )


def test_rejects_table_outside_business_catalogue() -> None:
    with pytest.raises(ValueError, match="不在业务目录"):
        validate("SELECT d.content FROM business_documents AS d")


def test_rejects_explicit_schema() -> None:
    with pytest.raises(ValueError, match="不允许指定数据库或Schema"):
        validate("SELECT t.question FROM evaluation.scenario_truth AS t")


def test_a_cte_name_hides_a_table_only_where_the_cte_is_visible() -> None:
    # The CTE lives inside the subquery; the outer business_documents is the real table.
    with pytest.raises(ValueError, match="不在业务目录"):
        validate(
            """
            SELECT o.id, d.* FROM sales_orders AS o
            CROSS JOIN (
                WITH business_documents AS (SELECT 1 AS x)
                SELECT x FROM business_documents
            ) AS inner_scope
            CROSS JOIN business_documents AS d
            """
        )


def test_a_later_cte_may_read_an_earlier_one() -> None:
    validate(
        """
        WITH delivered AS (
            SELECT id FROM sales_orders WHERE status = 'delivered'
        ),
        recent AS (SELECT id FROM delivered)
        SELECT COUNT(*) FROM recent
        """
    )


def test_rejects_out_of_scope_table_inside_a_cte() -> None:
    with pytest.raises(ValueError, match="不在业务目录"):
        validate(
            """
            WITH hidden AS (
                SELECT d.content FROM business_documents AS d
            )
            SELECT * FROM hidden
            """
        )


@pytest.mark.parametrize(
    "expression",
    [
        "repeat(c.name, 100000000)",
        "lpad(c.name, 100000000, 'x')",
        "rpad(c.name, 100000000, 'x')",
        "REPEAT('x', 100000000)",
    ],
)
def test_string_blow_up_functions_are_rejected(expression):
    # One row can grow to gigabytes in memory before any timeout fires.
    with pytest.raises(ValueError, match="不允许"):
        validate_sql(
            f"SELECT {expression} FROM customers AS c", allowed_tables=ALLOWED_TABLES
        )


@pytest.mark.parametrize(
    "sql",
    [
        # Inside a WITH, a later CTE's name and a CTE's own name are the real table.
        "WITH a AS (SELECT * FROM secret), secret AS (SELECT id FROM customers) SELECT * FROM a",
        "WITH secret AS (SELECT * FROM secret) SELECT * FROM secret, customers",
        # Unquoted SECRET is secret, which the quoted CTE does not cover.
        'WITH "SECRET" AS (SELECT id FROM customers) SELECT * FROM SECRET',
    ],
)
def test_a_cte_cannot_hide_the_real_table_postgres_would_read(sql: str) -> None:
    with pytest.raises(ValueError, match="不在业务目录"):
        validate(sql)


@pytest.mark.parametrize("name", ["pg_user", '"PG_USER"', "sales_orders"])
def test_a_cte_may_not_take_a_real_tables_name(name: str) -> None:
    with pytest.raises(ValueError, match="同名"):
        validate(f"WITH {name} AS (SELECT id FROM customers) SELECT * FROM {name}")


def test_rejects_recursive_cte() -> None:
    with pytest.raises(ValueError, match="递归"):
        validate(
            "WITH RECURSIVE a AS (SELECT * FROM b), b AS (SELECT id FROM customers) "
            "SELECT * FROM a"
        )


def test_unquoted_cte_names_ignore_case() -> None:
    validate(
        "WITH Recent AS (SELECT id FROM sales_orders), r2 AS (SELECT id FROM RECENT) "
        "SELECT * FROM R2"
    )
