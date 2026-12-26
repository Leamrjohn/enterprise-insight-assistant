"""Audit A②: SQL shapes that report a different number under a registered metric."""

import pytest
from app.core.settings import get_settings
from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
from app.modules.analysis.data.query_contract import QueryContract
from app.modules.analysis.metrics.metric_validation import assess_metric_query

# sales_orders -> customers is many-to-one, so the join itself repeats no order.
CATALOG = SnapshotCatalog(
    tables={"sales_orders": frozenset(), "customers": frozenset()},
    joins=frozenset({("sales_orders", "customer_id", "customers", "id")}),
)
AUGUST = "o.order_date >= DATE '2025-08-01' AND o.order_date < DATE '2025-09-01'"


def _contract() -> QueryContract:
    return QueryContract.model_validate(
        {
            "required_concepts": ["销售额"],
            "expected_columns": ["销售额"],
            "result_kind": "aggregate",
            "metric_definition_ref": "revenue/v1",
            "time_scope_column": "sales_orders.order_date",
        }
    )


@pytest.mark.parametrize(
    "select",
    [
        # FILTER narrows the sum to a subset but still calls it 销售额.
        "SUM(o.total_amount) FILTER (WHERE o.total_amount > 1000)",
        # Arithmetic outside the aggregate changes the number.
        "SUM(o.total_amount) * 2",
        "SUM(o.total_amount) + 100",
        # An outer CASE turns "no data" into 0, the same as COALESCE(SUM(...), 0).
        "CASE WHEN SUM(o.total_amount) IS NULL THEN 0 ELSE SUM(o.total_amount) END",
        "SUM(o.total_amount) / 2",
        "SUM(o.total_amount) * 100",
    ],
)
def test_aggregate_that_is_not_the_metric_is_not_supported(select):
    sql = f"""
        SELECT {select} AS "销售额"
        FROM sales_orders AS o
        WHERE o.status = 'delivered' AND {AUGUST}
    """
    assert assess_metric_query(sql, _contract()).status != "supported"


def _join(kind: str, status_in: str) -> str:
    on_status = " AND o.status = 'delivered'" if status_in == "on" else ""
    where_status = " AND o.status = 'delivered'" if status_in == "where" else ""
    return f"""
        SELECT SUM(o.total_amount) AS "销售额"
        FROM customers AS c
        {kind} JOIN sales_orders AS o ON o.customer_id = c.id{on_status}
        WHERE {AUGUST}{where_status}
    """


@pytest.mark.parametrize("kind", ["RIGHT", "FULL"])
def test_mandatory_filter_in_an_outer_join_on_clause_filters_nothing(kind):
    # ON conditions of RIGHT / FULL joins keep every sales_orders row.
    assessment = assess_metric_query(_join(kind, "on"), _contract(), catalog=CATALOG)
    assert assessment.status != "supported"


@pytest.mark.parametrize(
    ("kind", "status_in"), [("INNER", "on"), ("LEFT", "on"), ("RIGHT", "where")]
)
def test_mandatory_filter_that_does_filter_orders_is_still_supported(kind, status_in):
    assessment = assess_metric_query(
        _join(kind, status_in), _contract(), catalog=CATALOG
    )
    assert assessment.status == "supported", assessment.reason


@pytest.mark.parametrize(
    "select",
    [
        "ROUND(SUM(o.total_amount), 2)",
        # Ratios seen in real answers: average order value and shares.
        "SUM(o.total_amount) / NULLIF(COUNT(o.id), 0)",
        "ROUND(SUM(o.total_amount) / NULLIF(SUM(o.total_amount), 0) * 100, 2)",
    ],
)
def test_rounded_value_and_ratios_of_aggregates_are_still_supported(select):
    sql = f"""
        SELECT {select} AS "销售额"
        FROM sales_orders AS o
        WHERE o.status = 'delivered' AND {AUGUST}
    """
    assessment = assess_metric_query(sql, _contract())
    assert assessment.status == "supported", assessment.reason


def test_plain_sum_is_still_supported():
    sql = f"""
        SELECT SUM(o.total_amount) AS "销售额"
        FROM sales_orders AS o
        WHERE o.status = 'delivered' AND {AUGUST}
    """
    assert assess_metric_query(sql, _contract()).status == "supported"


def test_comparison_month_must_bound_the_time_column_not_any_column():
    # Only August is queried; '2025-07-01' sits on another column as bait.
    sql = f"""
        SELECT SUM(o.total_amount) AS "销售额"
        FROM sales_orders AS o
        WHERE o.status = 'delivered' AND {AUGUST}
          AND o.status <> '2025-07-01'
    """
    assessment = assess_metric_query(
        sql, _contract(), evaluation_scope={"period": "2025-08 compared_to 2025-07"}
    )
    assert assessment.status != "supported"


def test_two_month_comparison_on_the_time_column_is_still_supported():
    sql = """
        SELECT SUM(o.total_amount) AS "销售额"
        FROM sales_orders AS o
        WHERE o.status = 'delivered'
          AND o.order_date >= DATE '2025-07-01' AND o.order_date < DATE '2025-09-01'
    """
    assessment = assess_metric_query(
        sql, _contract(), evaluation_scope={"period": "2025-08 compared_to 2025-07"}
    )
    assert assessment.status == "supported"


@pytest.mark.parametrize(
    "rewritten",
    [
        "SUM(o.total_amount) FILTER (WHERE o.total_amount > 1000)",
        "SUM(o.total_amount) * 2",
        "CASE WHEN SUM(o.total_amount) IS NULL THEN 0 ELSE SUM(o.total_amount) END",
    ],
)
def test_honest_sum_does_not_cover_a_rewritten_one_in_another_column(rewritten):
    sql = f"""
        SELECT SUM(o.total_amount) AS "销售额", {rewritten} AS "过滤值"
        FROM sales_orders AS o
        WHERE o.status = 'delivered' AND {AUGUST}
    """
    assert assess_metric_query(sql, _contract()).status != "supported"


@pytest.mark.parametrize(
    "extra",
    [
        # Sorting or filtering groups by the metric reports nothing new.
        "ORDER BY SUM(o.total_amount) DESC",
        "HAVING SUM(o.total_amount) > 0",
    ],
)
def test_metric_used_only_to_sort_or_filter_groups_is_still_supported(extra):
    sql = f"""
        SELECT o.customer_id, SUM(o.total_amount) AS "销售额"
        FROM sales_orders AS o
        WHERE o.status = 'delivered' AND {AUGUST}
        GROUP BY o.customer_id {extra}
    """
    assert assess_metric_query(sql, _contract()).status == "supported"


@pytest.mark.parametrize(
    "derived",
    [
        # A zero-denominator guard written as CASE, like NULLIF.
        (
            "CASE WHEN SUM(o.total_amount) = 0 THEN NULL"
            " ELSE SUM(o.total_amount) / SUM(o.total_amount) END"
        ),
        # A change between two periods is a difference of aggregates.
        (
            "SUM(CASE WHEN o.order_date >= DATE '2025-08-15' THEN o.total_amount END)"
            " - SUM(CASE WHEN o.order_date < DATE '2025-08-15' THEN o.total_amount END)"
        ),
    ],
)
def test_figures_derived_from_aggregates_are_still_supported(derived):
    sql = f"""
        SELECT SUM(o.total_amount) AS "销售额", {derived} AS "衍生值"
        FROM sales_orders AS o
        WHERE o.status = 'delivered' AND {AUGUST}
    """
    assert assess_metric_query(sql, _contract()).status == "supported"


def test_filter_on_the_time_column_splits_periods_and_is_supported():
    sql = """
        SELECT
            SUM(o.total_amount) FILTER (
                WHERE o.order_date >= DATE '2025-08-01' AND o.order_date < DATE '2025-08-16'
            ) AS "上半月销售额",
            SUM(o.total_amount) FILTER (
                WHERE o.order_date BETWEEN '2025-08-16' AND '2025-08-31'
            ) AS "下半月销售额"
        FROM sales_orders AS o
        WHERE o.status = 'delivered' AND o.order_date >= DATE '2025-08-01'
            AND o.order_date < DATE '2025-09-01'
    """
    assert assess_metric_query(sql, _contract()).status == "supported"


@pytest.mark.parametrize(
    "condition",
    [
        "o.total_amount > 1000",
        "o.order_date >= DATE '2025-08-16' AND o.total_amount > 1000",
        "o.customer_id = 7",
        "o.order_date >= DATE '2025-08-01' OR TRUE",
        "o.order_date >= DATE '2025-08-01' AND RANDOM() < 0.5",
        "o.order_date IS NULL",
        "o.order_date >= o.order_date",
    ],
)
def test_filter_on_any_other_column_is_still_a_rewrite(condition):
    sql = f"""
        SELECT SUM(o.total_amount) AS "销售额",
            SUM(o.total_amount) FILTER (WHERE {condition}) AS "过滤值"
        FROM sales_orders AS o
        WHERE o.status = 'delivered' AND {AUGUST}
    """
    assert assess_metric_query(sql, _contract()).status != "supported"


# Issue 311: whatever METRIC_GATE_RELAXED_ENABLED says.
@pytest.fixture(params=[False, True], ids=["strict", "relaxed"])
def gate(request, monkeypatch):
    monkeypatch.setattr(get_settings(), "metric_gate_relaxed_enabled", request.param)


def _beside_revenue(figure: str, scope=None, when: str = AUGUST):
    sql = f"""
        SELECT SUM(o.total_amount) AS revenue, {figure} AS m
        FROM sales_orders AS o
        WHERE o.status = 'delivered' AND {when}
    """
    return assess_metric_query(sql, _contract(), evaluation_scope=scope)


@pytest.mark.parametrize(
    "join",
    [
        "JOIN sales_orders p ON p.customer_id = o.customer_id",
        "JOIN (SELECT i.order_id FROM sales_order_items i) i ON i.order_id = o.id",
    ],
)
def test_a_join_that_repeats_the_orders_is_refused(gate, join):
    sql = f"""
        SELECT SUM(o.total_amount) AS revenue FROM sales_orders o {join}
        WHERE o.status = 'delivered' AND {AUGUST}
    """
    assert not assess_metric_query(sql, _contract(), catalog=CATALOG).usable


@pytest.mark.parametrize(
    "ratio",
    [
        "SUM(CASE WHEN o.subtotal > 9 THEN 1 ELSE 0 END) / COUNT(*)",
        "ROUND(COUNT(DISTINCT o.customer_id) / COUNT(*), 4)",
        "COUNT(DISTINCT o.customer_id) / COUNT(*) * 100",
    ],
)
def test_integers_divided_beside_a_metric_are_refused(gate, ratio):
    assessment = _beside_revenue(ratio)
    assert not assessment.usable
    assert "整数相除" in assessment.reason


def test_a_conditional_count_over_a_count_is_refused(gate):
    figure = "COUNT(o.id) FILTER (WHERE o.subtotal > 9) / COUNT(o.id) * 100"
    assert not _beside_revenue(figure).usable


@pytest.mark.parametrize(
    "figure",
    [
        "MAX(o.total_amount) * 1.1",
        "MAX(o.total_amount * 1.1)",
        "SUM(o.subtotal) * 1.1",
        "SUM(o.subtotal) * 100",
        "SUM(o.subtotal) / 7",
        "AVG(o.subtotal) + 100",
        "MAX(o.subtotal) * (1 + 0.1)",
        "MAX(o.subtotal) * '1.1'::numeric",
        "MAX(o.subtotal) * (SELECT 1.1)",
        "POWER(MAX(o.subtotal), 2)",
        "MAX(o.subtotal) % 7",
        # A division by a constant is no ratio that x 100 may turn into a percentage.
        "SUM(o.subtotal) / 10 * 100",
        "SUM(o.subtotal) * 100 / 10",
        "SUM(o.subtotal) / SUM(10) * 100",
        # Not a rate of the same line, and a rate that is scaled itself.
        "(MAX(o.subtotal) + 1) * 1",
        "SUM(o.subtotal * (1 - o.discount_rate) * 1.1)",
    ],
)
def test_a_figure_scaled_by_a_written_number_is_refused(gate, figure):
    assessment = _beside_revenue(figure)
    assert not assessment.usable
    assert "写死的数字" in assessment.reason


@pytest.mark.parametrize(
    "figure",
    [
        "COUNT(*) * 1.0 / NULLIF(COUNT(DISTINCT o.customer_id), 0)",
        "SUM(o.subtotal) * 100.0 / NULLIF(SUM(o.cost), 0)",
        "ROUND((SUM(o.subtotal) / NULLIF(SUM(o.cost), 0) - 1) * 100, 2)",
        "1 - SUM(o.cost) / NULLIF(SUM(o.subtotal), 0)",
        "CASE WHEN SUM(o.cost) > 0 THEN SUM(o.subtotal) / SUM(o.cost) END * 100",
        "SUM(o.subtotal * (1 - o.discount_rate))",
        "SUM(o.subtotal * (1 - o.discount_rate / 100.0))",
        "MAX(o.order_date) - DATE '2025-08-01'",
        "MIN(o.order_date) + INTERVAL '1 month'",
        "COUNT(CASE WHEN o.subtotal > o.cost * 1.5 THEN 1 END)",
        "MAX(o.subtotal) - MIN(o.subtotal)",
    ],
)
def test_ratios_rates_and_dates_beside_a_metric_still_pass(gate, figure):
    assessment = _beside_revenue(figure)
    assert assessment.status == "supported", assessment.reason


MONTHLY = f"""
    SELECT o.customer_id, SUM(o.total_amount) AS revenue,
        SUM(o.total_amount) / NULLIF(SUM(o.subtotal), 0) AS share
    FROM sales_orders o WHERE o.status = 'delivered' AND {AUGUST}
    GROUP BY o.customer_id
"""


@pytest.mark.parametrize(
    ("query", "status"),
    [
        ("SELECT m.revenue, m.revenue * 1.1 AS x FROM m", "insufficient"),
        ("SELECT m.revenue, m.revenue * 100 AS x FROM m", "insufficient"),
        ("SELECT m.revenue, ROUND(m.share * 100, 2) AS x FROM m", "supported"),
        # A threshold only picks rows.
        ("SELECT m.revenue FROM m WHERE m.revenue > m.share * 0.1", "supported"),
        (
            (
                "SELECT m.revenue FROM m WHERE m.revenue > "
                "(SELECT AVG(m.revenue) * 1.5 FROM m)"
            ),
            "supported",
        ),
        # Which of two columns, or what lies behind *, is not proven: no ratio.
        (
            (
                "SELECT m.revenue, x.share * 100 AS x FROM m JOIN "
                "(SELECT * FROM m) x ON x.customer_id = m.customer_id"
            ),
            "insufficient",
        ),
    ],
)
def test_a_figure_scaled_above_the_subquery_that_computes_it(gate, query, status):
    sql = f"WITH m AS ({MONTHLY}) {query}"
    assert assess_metric_query(sql, _contract()).status == status


@pytest.mark.parametrize(
    ("figure", "status"),
    [
        ("SUM(o.subtotal) / MAX(r.fee) * 100", "insufficient"),
        ("SUM(o.subtotal) * 100 / MAX(r.fee)", "insufficient"),
        ("SUM(o.subtotal) * MAX(r.fee)", "insufficient"),
        ("SUM(o.subtotal) + MAX(r.fee)", "insufficient"),
        # A rate applied to every line, and a date to count from.
        ("SUM(o.subtotal * r.fee)", "supported"),
        ("SUM(o.subtotal * (1 - r.fee))", "supported"),
        ("MAX(o.order_date) - MIN(r.start)", "supported"),
    ],
)
def test_a_constant_named_in_a_cte_is_still_a_constant(gate, figure, status):
    sql = f"""
        WITH r AS (SELECT 0.13 AS fee, DATE '2025-08-01' AS start)
        SELECT (SELECT SUM(o.total_amount) FROM sales_orders o
                WHERE o.status = 'delivered' AND {AUGUST}) AS revenue,
            (SELECT {figure} FROM sales_orders o CROSS JOIN r) AS m
    """
    assert assess_metric_query(sql, _contract(), catalog=CATALOG).status == status


@pytest.mark.parametrize(
    ("ctes", "status"),
    [
        ("r AS (SELECT 0.13 AS fee)", "insufficient"),
        ("p AS (SELECT 0.13 AS fee), r AS (SELECT p.fee FROM p)", "insufficient"),
        (
            (
                "p AS (SELECT 0.13 AS f), q AS (SELECT MAX(p.f) AS g FROM p), "
                "r AS (SELECT x.g AS fee FROM (SELECT * FROM q) x)"
            ),
            "insufficient",
        ),
        ("p AS (SELECT 0.13 AS fee), r AS (SELECT * FROM p)", "insufficient"),
        # Not traced, so not proven to be data.
        ("r AS (SELECT 0.13 AS fee UNION ALL SELECT 0.2)", "insufficient"),
        ("r AS (SELECT v.fee FROM (VALUES (0.13)) AS v(fee))", "insufficient"),
        ("r AS (SELECT r.fee FROM r)", "insufficient"),
        # A table's own value, however many layers it passes.
        ("r AS (SELECT c.credit AS fee FROM customers c)", "supported"),
        (
            (
                "p AS (SELECT c.* FROM customers c), "
                "q AS (SELECT p.*, 1 AS one FROM p), r AS (SELECT * FROM q)"
            ),
            "supported",
        ),
    ],
)
@pytest.mark.parametrize(
    "figure",
    [
        "MAX(o.subtotal) / MAX(r.fee) * 100",
        "MAX(o.subtotal) * 100 / MAX(r.fee)",
        "ROUND((MAX(o.subtotal) / MAX(r.fee) - 1) * 100.0, 2)",
    ],
)
def test_a_percentage_needs_data_on_both_sides(gate, figure, ctes, status):
    sql = f"""
        WITH {ctes}
        SELECT (SELECT SUM(o.total_amount) FROM sales_orders o
                WHERE o.status = 'delivered' AND {AUGUST}) AS revenue,
            (SELECT {figure} FROM sales_orders o CROSS JOIN r) AS m
    """
    assert assess_metric_query(sql, _contract()).status == status


def test_many_layers_of_constants_are_followed_once_each(gate):
    # Ten columns that each add up ten columns, ten layers deep: 10**10 paths.
    names = [f"c{index}" for index in range(10)]
    layers = ["k0 AS (SELECT " + ", ".join(f"1 AS {name}" for name in names) + ")"]
    for depth in range(1, 11):
        total = " + ".join(names)
        shown = ", ".join(f"{total} AS {name}" for name in names)
        layers.append(f"k{depth} AS (SELECT {shown} FROM k{depth - 1})")
    sql = f"""
        WITH {", ".join(layers)}
        SELECT (SELECT SUM(o.total_amount) FROM sales_orders o
                WHERE o.status = 'delivered' AND {AUGUST}) AS revenue,
            (SELECT MAX(o.subtotal) / MAX(k10.c0) * 100
                FROM sales_orders o CROSS JOIN k10) AS m
    """
    assert not assess_metric_query(sql, _contract()).usable


def test_a_cte_that_reads_its_own_name_is_not_traced_for_ever(gate):
    sql = f"""
        WITH m AS (SELECT m.share, m.id FROM m)
        SELECT SUM(o.total_amount) AS revenue, MAX(m.share * 100) AS x
        FROM sales_orders o JOIN m ON m.id = o.customer_id
        WHERE o.status = 'delivered' AND {AUGUST}
    """
    assert not assess_metric_query(sql, _contract()).usable


@pytest.mark.parametrize(
    "scope", [{"period": "2025-08"}, {"period": "2025-08 compared_to 2025-07"}]
)
@pytest.mark.parametrize(
    "bounds",
    [
        "o.order_date >= DATE '{0}' AND o.order_date <= CURRENT_DATE",
        "o.order_date >= DATE '{0}' AND o.order_date < NOW()",
        (
            "o.order_date >= DATE '{0}'"
            " AND o.order_date <= DATE '2025-08-31' + INTERVAL '1 year'"
        ),
        "o.order_date BETWEEN DATE '{0}' AND CURRENT_DATE",
        "o.order_date >= DATE '{0}' AND o.order_date <= o.due_date",
        (
            "o.order_date - INTERVAL '1 year' >= DATE '{0}'"
            " AND o.order_date < DATE '2025-09-01'"
        ),
    ],
)
def test_an_end_that_is_not_a_written_date_is_no_end(gate, scope, bounds):
    first = "2025-07-01" if "compared_to" in scope["period"] else "2025-08-01"
    when = bounds.format(first)
    assessment = _beside_revenue("COUNT(*)", scope, when)
    assert not assessment.usable
    assert "起止日期请直接写明" in assessment.reason


@pytest.mark.parametrize(
    "when",
    [
        AUGUST,
        "o.order_date BETWEEN '2025-08-01' AND '2025-08-31'::date",
        "DATE_TRUNC('month', o.order_date) = DATE '2025-08-01'",
        "TO_CHAR(o.order_date, 'YYYY-MM') = '2025-08'",
        "o.order_date::date >= '2025-08-01' AND DATE '2025-08-31' >= o.order_date",
    ],
)
def test_written_dates_still_bound_the_period(gate, when):
    assessment = _beside_revenue("COUNT(*)", {"period": "2025-08"}, when)
    assert assessment.status == "supported", assessment.reason


def _joined_to_a_cte(cte: str, joined: str) -> str:
    # One row per order, so a customer's orders repeat each other.
    return f"""
        WITH {cte} AS (SELECT s.customer_id AS id FROM sales_orders s)
        SELECT SUM(o.total_amount) AS revenue
        FROM sales_orders o JOIN {joined} c ON c.id = o.customer_id
        WHERE o.status = 'delivered' AND {AUGUST}
    """


@pytest.mark.parametrize(
    ("cte", "joined"),
    [
        ("customers", "customers"),
        ("Customers", "customers"),
        ('"customers"', "CUSTOMERS"),
    ],
)
@pytest.mark.parametrize("catalog", [CATALOG, None], ids=["snapshot", "no-snapshot"])
def test_a_cte_named_as_a_table_does_not_borrow_its_keys(gate, cte, joined, catalog):
    sql = _joined_to_a_cte(cte, joined)
    assessment = assess_metric_query(sql, _contract(), catalog=catalog)
    assert not assessment.usable
    assert "与数据表同名" in assessment.reason


def test_a_cte_named_as_a_table_with_capitals_is_refused(gate):
    catalog = SnapshotCatalog(
        tables={"sales_orders": frozenset(), "Customers": frozenset()},
        joins=frozenset({("sales_orders", "customer_id", "Customers", "id")}),
    )
    sql = _joined_to_a_cte('"Customers"', '"Customers"')
    assert not assess_metric_query(sql, _contract(), catalog=catalog).usable


def test_a_cte_named_as_a_table_in_a_nested_with_is_refused(gate):
    sql = f"SELECT x.revenue FROM ({_joined_to_a_cte('customers', 'customers')}) x"
    assert not assess_metric_query(sql, _contract(), catalog=CATALOG).usable


@pytest.mark.parametrize(
    ("name", "status"), [("customer_list", "supported"), ("customers", "insufficient")]
)
def test_a_harmless_cte_passes_only_under_a_name_of_its_own(gate, name, status):
    # On purpose: the SQL validator refuses the name too, whatever the CTE holds.
    sql = f"""
        WITH {name} AS (SELECT c.id FROM customers c)
        SELECT SUM(o.total_amount) AS revenue FROM sales_orders o
        WHERE o.status = 'delivered' AND {AUGUST}
            AND o.customer_id IN (SELECT l.id FROM {name} l)
    """
    assessment = assess_metric_query(sql, _contract(), catalog=CATALOG)
    assert assessment.status == status, assessment.reason
