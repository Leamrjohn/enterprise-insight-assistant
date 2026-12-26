"""W2-0: unregistered queries run and are marked; registered figures stay registered."""

import pytest
from app.core.settings import get_settings
from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
from app.modules.analysis.data.query_contract import QueryContract
from app.modules.analysis.data.sql_validator import validate_sql
from app.modules.analysis.metrics.metric_validation import assess_metric_query

CATALOG = SnapshotCatalog(
    tables={
        "sales_orders": frozenset(
            {"id", "customer_id", "total_amount", "subtotal", "discount_amount"}
            | {"order_date", "status"}
        ),
        "sales_order_items": frozenset(
            {"id", "order_id", "product_id", "quantity", "unit_cost", "line_amount"}
        ),
        "customers": frozenset({"id", "name", "region_code", "signup_date"}),
        "service_tickets": frozenset(
            {"id", "customer_id", "severity", "opened_date", "resolution_days"}
        ),
        "invoices": frozenset({"id", "order_id", "invoice_amount", "invoice_date"}),
        "inventory_movements": frozenset({"id", "product_id", "quantity", "moved_at"}),
    },
    joins=frozenset(
        {
            ("sales_orders", "customer_id", "customers", "id"),
            ("sales_order_items", "order_id", "sales_orders", "id"),
            ("service_tickets", "customer_id", "customers", "id"),
            ("invoices", "order_id", "sales_orders", "id"),
        }
    ),
    hidden_columns={"customers": frozenset({"phone"})},
)
AUG = "o.order_date >= DATE '2025-08-01' AND o.order_date < DATE '2025-09-01'"
TICKETS = "t.opened_date >= DATE '2025-08-01' AND t.opened_date < DATE '2025-09-01'"
ORDER_TIME = "sales_orders.order_date"
AUGUST = {"period": "2025-08"}


@pytest.fixture
def relaxed(monkeypatch):
    monkeypatch.setattr(get_settings(), "metric_gate_relaxed_enabled", True)


def _contract(time_column=ORDER_TIME, ref=None) -> QueryContract:
    return QueryContract.model_validate(
        {
            "required_concepts": ["x"],
            "expected_columns": ["x"],
            "result_kind": "records",
            "metric_definition_ref": ref,
            "time_scope_column": time_column,
        }
    )


def _assess(sql, *, time_column=ORDER_TIME, ref=None, scope=None, all_time=False):
    return assess_metric_query(
        sql,
        _contract(time_column, ref),
        catalog=CATALOG,
        evaluation_scope=scope,
        all_time=all_time,
    )


# Details, dimensions and figures nobody registered.
ACCEPTED = [
    ("SELECT c.name, c.region_code FROM customers c", None),
    ("SELECT COUNT(*) AS 客户数 FROM customers", None),
    (f"SELECT o.id, o.total_amount FROM sales_orders o WHERE {AUG}", ORDER_TIME),
    (f"SELECT * FROM sales_orders o WHERE {AUG}", ORDER_TIME),
    (
        f"SELECT MAX(o.total_amount) AS 最大订单金额 FROM sales_orders o WHERE {AUG}",
        ORDER_TIME,
    ),
    (f"SELECT COUNT(o.id) AS 订单数量 FROM sales_orders o WHERE {AUG}", ORDER_TIME),
    (
        (
            "SELECT to_char(o.order_date, 'YYYY-MM') AS month, COUNT(*) AS order_count "
            f"FROM sales_orders o WHERE {AUG} GROUP BY 1"
        ),
        ORDER_TIME,
    ),
    (
        (
            "SELECT SUM(i.quantity * i.unit_cost) AS 成本 FROM sales_order_items i "
            f"JOIN sales_orders o ON o.id = i.order_id WHERE {AUG}"
        ),
        ORDER_TIME,
    ),
    (
        (
            "SELECT ROUND(100.0 * COUNT(o.id) FILTER (WHERE o.status = 'cancelled') "
            f"/ NULLIF(COUNT(*), 0), 2) AS 取消率 FROM sales_orders o WHERE {AUG}"
        ),
        ORDER_TIME,
    ),
    (
        (
            "SELECT SUM(CASE WHEN o.status = 'cancelled' THEN 1 ELSE 0 END)::numeric "
            f"/ COUNT(*) AS 取消率 FROM sales_orders o WHERE {AUG}"
        ),
        ORDER_TIME,
    ),
    (
        (
            "SELECT o.status, COUNT(*) * 100.0 / SUM(COUNT(*)) OVER () AS share "
            f"FROM sales_orders o WHERE {AUG} GROUP BY o.status"
        ),
        ORDER_TIME,
    ),
    (
        (
            "SELECT c.region_code, COUNT(DISTINCT o.customer_id) AS 下单客户数 "
            f"FROM sales_orders o JOIN customers c ON c.id = o.customer_id WHERE {AUG} "
            "GROUP BY c.region_code"
        ),
        ORDER_TIME,
    ),
]


@pytest.mark.parametrize(("sql", "time_column"), ACCEPTED)
def test_unregistered_queries_pass_marked(relaxed, sql, time_column):
    scope = AUGUST if time_column else None
    assessment = _assess(sql, time_column=time_column, scope=scope)
    assert assessment.status == "unregistered", assessment.reason
    assert assessment.usable
    assert assessment.reference is None
    assert assessment.time_column == time_column
    validate_sql(sql, set(CATALOG.tables), catalog=CATALOG)


@pytest.mark.parametrize(("sql", "time_column"), ACCEPTED)
def test_the_switch_is_off_by_default(sql, time_column):
    assert get_settings().metric_gate_relaxed_enabled is False
    assessment = _assess(sql, time_column=time_column)
    assert assessment.status == "insufficient"
    assert assessment.reason == "查询契约未声明指标定义引用。"


def _orders(select: str) -> str:
    return f"SELECT {select} FROM sales_orders o WHERE {AUG}"


@pytest.mark.parametrize(
    ("sql", "hint"),
    [
        # A registered metric's column, however it is reached.
        (_orders("SUM(o.total_amount) AS 合计"), "revenue/v1"),
        (_orders("sum(O.TOTAL_AMOUNT) AS 合计"), "revenue/v1"),
        (_orders("SUM(total_amount) AS 合计"), "revenue/v1"),
        (_orders("AVG(o.total_amount) AS 均值"), "avg_order_amount/v1"),
        (_orders("SUM(o.subtotal - o.discount_amount) AS 合计"), "discount_amount/v1"),
        (_orders("SUM(CASE WHEN o.id > 0 THEN o.total_amount END) AS a"), "revenue/v1"),
        (
            (
                f"SELECT o.customer_id FROM sales_orders o WHERE {AUG} "
                "GROUP BY 1 ORDER BY SUM(o.total_amount) DESC"
            ),
            "revenue/v1",
        ),
        (
            f"SELECT COUNT(*) AS n FROM sales_orders o WHERE o.status = 'delivered' AND {AUG}",
            "delivered_order_count/v1",
        ),
        (
            f"SELECT COUNT(DISTINCT o.id) AS n FROM sales_orders o WHERE o.status = 'delivered' AND {AUG}",
            "delivered_order_count/v1",
        ),
        # A registered name on another figure.
        (_orders("MAX(o.total_amount) AS 销售额"), "登记指标的名字"),
        (_orders("MAX(o.total_amount) AS total_sales"), "登记指标的名字"),
        (_orders("COUNT(o.id) AS 已交付订单数"), "登记指标的名字"),
        (_orders("o.subtotal AS discount_amount"), "登记指标的名字"),
        # Products of totals.
        (
            (
                "SELECT AVG(i.quantity) * COUNT(i.id) AS n FROM sales_order_items i "
                f"JOIN sales_orders o ON o.id = i.order_id WHERE {AUG}"
            ),
            "相乘",
        ),
    ],
)
def test_leaving_out_the_reference_does_not_bypass_a_metric(relaxed, sql, hint):
    assessment = _assess(sql, scope=AUGUST)
    assert not assessment.usable
    assert hint in assessment.reason


@pytest.mark.parametrize(
    "figure",
    [
        "120",
        "'120'",
        "'较上月增长三成'",
        "o.total_amount * 2",
        "MAX(o.total_amount) * 100",
        "MAX(o.total_amount) / 10000",
        "MAX(o.total_amount) + 5",
        "GREATEST(MAX(o.total_amount), 5000000)",
        "COALESCE(MAX(o.total_amount), 0)",
        "ROUND(MAX(o.total_amount), -6)",
        "POWER(MAX(o.total_amount), 2)",
        "MAX(o.total_amount) % 100",
        "-MAX(o.total_amount)",
        "CASE WHEN COUNT(*) > 0 THEN 7 END",
        "CASE WHEN COUNT(*) > 0 THEN '增长' END",
        "COUNT(CASE WHEN o.status = 'x' THEN 1 ELSE 0 END)",
        "SUM(5)",
        "LAG(o.total_amount, 1, 999) OVER (ORDER BY o.id)",
        "to_number('128', '999')",
        "to_char(o.order_date, '\"增长三成\"')",
        "CURRENT_DATE",
        "percentile_cont(0.5) WITHIN GROUP (ORDER BY o.total_amount)",
        # x 100 twice, in the denominator, or on one term.
        "COUNT(*) * 100.0 / COUNT(o.id) * 100",
        "COUNT(*)::numeric / (COUNT(o.id) * 100)",
        "(COUNT(*) * 100.0 - COUNT(o.id)) / COUNT(o.id)",
        # Integer division gives 0.
        "COUNT(o.id) FILTER (WHERE o.status = 'x') / COUNT(*)",
        "(COUNT(o.id) / COUNT(*)) * 100.0",
        "COUNT(o.id) * 100 / COUNT(*)",
        # A window total beside a group, and a running total.
        "SUM(COUNT(*)) OVER ()",
        "COUNT(*) * 100.0 / SUM(COUNT(*)) OVER (ORDER BY o.status)",
    ],
)
def test_invented_or_rewritten_figures_are_refused(relaxed, figure):
    assessment = _assess(_orders(f"{figure} AS x"), scope=AUGUST)
    assert not assessment.usable, assessment.reason


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT t.x FROM (SELECT 120 AS x) t, customers c",
        "SELECT t.x FROM unnest(ARRAY[120]) AS t(x), customers c",
        "SELECT v.x FROM (VALUES (120)) AS v(x), customers c",
        "SELECT c.name FROM customers c UNION ALL SELECT 'x' FROM customers",
        "SELECT c.nope FROM customers c",
        "SELECT c.phone FROM customers c",
        "SELECT c.name FROM customers c; SELECT 1",
        "WITH RECURSIVE t AS (SELECT c.id FROM customers c) SELECT t.id FROM t",
        "SELECT c.name FROM customers c WHERE " + "NOT " * 4000 + "true",
    ],
)
def test_untraceable_queries_are_refused(relaxed, sql):
    assert not _assess(sql, time_column=None).usable


@pytest.mark.parametrize(
    "sql",
    [
        (
            "SELECT SUM(o.subtotal) AS 小计 FROM sales_orders o "
            f"JOIN sales_order_items i ON i.order_id = o.id WHERE {AUG}"
        ),
        (
            "SELECT COUNT(*) AS 客户数 FROM customers c JOIN sales_orders o "
            f"ON o.customer_id = c.id WHERE {AUG}"
        ),
        (
            "SELECT SUM(o.subtotal) AS 小计 FROM sales_orders o JOIN sales_orders p "
            f"ON p.customer_id = o.customer_id WHERE {AUG} "
            "AND p.order_date = DATE '2025-08-02'"
        ),
        # Tables without a time column may still be nested.
        (
            "SELECT SUM(x.n) AS n FROM (SELECT m.product_id, COUNT(DISTINCT m.id) AS n "
            "FROM inventory_movements m GROUP BY 1) x"
        ),
        (
            "SELECT SUM(x.q) AS q FROM (SELECT a.quantity AS q FROM inventory_movements a "
            "JOIN inventory_movements b ON b.product_id = a.product_id) x"
        ),
        (
            "SELECT SUM(a.quantity) AS q FROM (inventory_movements a "
            "JOIN inventory_movements b ON b.product_id = a.product_id)"
        ),
        (
            "SELECT SUM(a.quantity) AS q FROM ((inventory_movements a "
            "JOIN inventory_movements b ON b.product_id = a.product_id))"
        ),
        (
            "SELECT SUM(x.q) AS q FROM (SELECT a.quantity AS q FROM (inventory_movements a "
            "JOIN inventory_movements b ON b.product_id = a.product_id)) x"
        ),
        (
            "SELECT COUNT(x.id) AS n FROM (SELECT a.id FROM (inventory_movements a "
            "JOIN inventory_movements b ON b.product_id = a.product_id)) x"
        ),
        # SQL adds these up in the outer query, after its join.
        (
            "SELECT (SELECT SUM(a.quantity)) AS q FROM inventory_movements a "
            "JOIN inventory_movements b ON b.product_id = a.product_id"
        ),
        (
            "SELECT (SELECT SUM(a.quantity) FROM products p) AS q "
            "FROM inventory_movements a "
            "JOIN inventory_movements b ON b.product_id = a.product_id"
        ),
        (
            "SELECT (SELECT COUNT(*) FILTER (WHERE a.quantity > 0)) AS n "
            "FROM inventory_movements a "
            "JOIN inventory_movements b ON b.product_id = a.product_id"
        ),
        # The product's id comes back once per movement.
        (
            "SELECT p.id, (SELECT SUM(a.quantity + p.id) FROM inventory_movements a "
            "WHERE a.product_id = p.id) AS q FROM products p"
        ),
    ],
)
def test_possibly_repeated_rows_are_not_added_up(relaxed, sql):
    timed = "sales_orders" in sql
    assessment = _assess(
        sql,
        time_column=ORDER_TIME if timed else None,
        scope=AUGUST if timed else None,
    )
    assert not assessment.usable
    assert "重复" in assessment.reason


@pytest.mark.parametrize(
    ("sql", "time_column", "scope"),
    [
        # The action loop passes no scope: rows in time still need a limit.
        ("SELECT MAX(o.total_amount) AS x FROM sales_orders o", ORDER_TIME, None),
        ("SELECT MAX(o.total_amount) AS x FROM sales_orders o", None, None),
        (
            (
                "SELECT MAX(o.total_amount) AS x FROM sales_orders o "
                "WHERE o.order_date >= DATE '2025-08-01'"
            ),
            ORDER_TIME,
            None,
        ),
        # Orders invoiced in August are not the orders of August.
        (
            (
                "SELECT MAX(o.total_amount) AS x FROM sales_orders o JOIN invoices v "
                "ON v.order_id = o.id WHERE v.invoice_date >= DATE '2025-08-01' "
                "AND v.invoice_date < DATE '2025-09-01'"
            ),
            "invoices.invoice_date",
            None,
        ),
        (_orders("MAX(o.total_amount) AS x"), ORDER_TIME, {"period": "2025-07"}),
        ("SELECT c.name FROM customers c", None, AUGUST),
        # The table joined to itself is limited under one name only.
        (
            (
                "SELECT MAX(p.subtotal) AS x FROM sales_orders o JOIN sales_orders p "
                f"ON p.customer_id = o.customer_id WHERE {AUG}"
            ),
            ORDER_TIME,
            None,
        ),
    ],
)
def test_rows_in_time_need_the_right_time_limit(relaxed, sql, time_column, scope):
    assessment = _assess(sql, time_column=time_column, scope=scope)
    assert assessment.status == "incomplete", assessment.reason


def test_all_time_is_allowed_only_when_the_user_asked(relaxed):
    sql = "SELECT MAX(o.total_amount) AS x FROM sales_orders o"
    assessment = _assess(sql, all_time=True)
    assert assessment.status == "unregistered"
    # The report then says "按全部历史数据统计": the time column is not in the lineage.
    assert assessment.time_column not in assessment.lineage_columns


def test_an_unknown_reference_is_unregistered_only_on_its_own(relaxed):
    sql = _orders("COUNT(o.id) AS order_count")
    assert _assess(sql, ref="order_count/v9").status == "unregistered"
    assert _assess(sql, ref="revenue/v1,order_count/v9").status == "irrelevant"


def test_a_long_chain_of_ctes_is_traced_in_steps_not_in_doublings(relaxed):
    chain = ["c0 AS (SELECT m.quantity AS x, m.id AS y FROM inventory_movements m)"]
    chain += [
        f"c{n} AS (SELECT a.x + a.y AS x, a.x - a.y AS y FROM c{n - 1} a)"
        for n in range(1, 40)
    ]
    sql = f"WITH {', '.join(chain)} SELECT SUM(z.x) AS s FROM c39 z"
    assert _assess(sql, time_column=None).usable


ITEMS = "JOIN sales_order_items i ON i.order_id = o.id"
BY_REGION = "FROM sales_orders o JOIN customers c ON c.id = o.customer_id WHERE"


@pytest.mark.parametrize(
    "sql",
    [
        # The subtotal repeats with every item, the cost does not.
        f"SELECT SUM(o.subtotal - i.unit_cost) AS x FROM sales_orders o {ITEMS} WHERE {AUG}",
        (
            "SELECT SUM(CASE WHEN i.quantity > 1 THEN o.subtotal END) AS x "
            f"FROM sales_orders o {ITEMS} WHERE {AUG}"
        ),
        # One customer in two groups is counted twice.
        (
            "SELECT o.status, COUNT(DISTINCT o.customer_id) * 100.0 / "
            "SUM(COUNT(DISTINCT o.customer_id)) OVER () AS 占比 "
            f"FROM sales_orders o WHERE {AUG} GROUP BY 1"
        ),
        # Text and numbers cut short.
        _orders("MAX(o.subtotal)::varchar(2) AS x"),
        _orders("MAX(o.subtotal)::numeric(10, 0) AS x"),
        _orders("(COUNT(*) * 1.0 / COUNT(o.customer_id))::int AS x"),
        _orders("ROUND(COUNT(o.customer_id)::numeric / COUNT(*)) AS x"),
        _orders("ROUND(COUNT(o.customer_id)::numeric / COUNT(*), 1) AS x"),
        _orders("COUNT(o.customer_id::numeric) / COUNT(*) AS x"),
        _orders("ROUND(MAX(o.subtotal), 2.0) * 100 AS x"),
        # HAVING drops groups before the window adds them up.
        (
            "SELECT o.status, COUNT(*) * 100.0 / SUM(COUNT(*)) OVER () AS 占比 "
            f"FROM sales_orders o WHERE {AUG} GROUP BY 1 HAVING COUNT(*) > 5"
        ),
        # A registered name with something around it.
        _orders("MAX(o.subtotal) AS 总销售额"),
        _orders('MAX(o.subtotal) AS "销售额（元）"'),
        _orders("MAX(o.subtotal) AS 销售额合计"),
        # The same amount twice.
        _orders("SUM(o.subtotal + o.subtotal) AS x"),
        _orders("MAX(o.subtotal) + MAX(o.subtotal) AS x"),
    ],
)
def test_wrong_figures_found_in_review_stay_refused(relaxed, sql):
    assert not _assess(sql, scope=AUGUST).usable


@pytest.mark.parametrize(
    "sql",
    [
        f"SELECT c.region_code, SUM(o.subtotal) AS 小计 {BY_REGION} {AUG} GROUP BY 1",
        _orders("ROUND(MAX(o.subtotal)) AS x"),
        _orders("ROUND(COUNT(o.customer_id) * 100.0 / COUNT(*), 1) AS 占比"),
    ],
)
def test_right_figures_near_them_still_pass(relaxed, sql):
    assessment = _assess(sql, scope=AUGUST)
    assert assessment.usable, assessment.reason


@pytest.mark.parametrize(
    "sql",
    [
        (
            "SELECT c.name, t.n FROM customers c CROSS JOIN LATERAL (SELECT COUNT(*) AS n "
            "FROM inventory_movements m WHERE m.product_id = c.id) t"
        ),
        "SELECT c.name, ARRAY(SELECT m.id FROM inventory_movements m) FROM customers c",
        "SELECT c.name FROM customers c ORDER BY (SELECT COUNT(*) FROM inventory_movements m)",
        "SELECT c.name FROM customers c WHERE c.id = ANY(SELECT m.id FROM inventory_movements m)",
        "SELECT c.name FROM customers c, (SELECT m.id FROM inventory_movements m) t (k)",
        # A company-wide figure beside every row.
        (
            "SELECT c.region_code, (SELECT COUNT(*) FROM inventory_movements m) AS n "
            "FROM customers c"
        ),
        (
            "SELECT c.region_code, t.n FROM customers c CROSS JOIN "
            "(SELECT COUNT(*) AS n FROM inventory_movements m) t"
        ),
        # A product of totals from below.
        (
            "SELECT t.a * t.n AS s FROM (SELECT AVG(m.quantity) AS a, COUNT(m.id) AS n "
            "FROM inventory_movements m) t"
        ),
    ],
)
def test_nested_queries_get_an_answer_not_an_exception(relaxed, sql):
    assert _assess(sql, time_column=None).status in ("unregistered", "insufficient")


SINGLE_LAYER = "只能写一层 SELECT"
AUG_ORDERS = f"SELECT o.id, o.customer_id FROM sales_orders o WHERE {AUG}"
BARE_AUG = AUG.replace("o.", "")


@pytest.mark.parametrize(
    "sql",
    [
        # Fourth review: each of these passed as "limited to August" but was not.
        # A mistyped column names the outer table, so nothing is filtered.
        (
            "SELECT COUNT(DISTINCT product_id) AS n FROM sales_order_items WHERE order_id "
            f"IN (SELECT order_id FROM sales_orders WHERE {BARE_AUG})"
        ),
        (
            "SELECT MAX(i.quantity) AS n FROM sales_order_items i WHERE EXISTS (SELECT 1 "
            "FROM sales_orders o JOIN sales_order_items i ON i.order_id = o.id "
            f"WHERE i.order_id = o.id AND {AUG})"
        ),
        (
            "SELECT MAX(i.quantity) AS n FROM sales_order_items i WHERE EXISTS (SELECT 1 "
            f"FROM sales_orders o WHERE o.id = i.order_id AND {AUG} HAVING COUNT(*) = 0)"
        ),
        # One output is limited, the one beside it is not.
        (
            "SELECT COUNT(DISTINCT t.id) AS a, SUM(t.n) AS b FROM (SELECT c.id, "
            "COUNT(o.id) AS n FROM customers c LEFT JOIN sales_orders o "
            f"ON o.customer_id = c.id AND {AUG} GROUP BY 1) t"
        ),
        (
            "SELECT a.q, b.n FROM (SELECT SUM(m.quantity) AS q FROM inventory_movements m) a "
            f"CROSS JOIN (SELECT COUNT(*) AS n FROM sales_orders o WHERE {AUG}) b"
        ),
        # Every other way to write a second layer or an outer join, right or wrong.
        (
            "SELECT AVG(p.n) AS 平均每客户订单 FROM (SELECT o.customer_id, COUNT(*) AS n "
            f"FROM sales_orders o WHERE {AUG} GROUP BY 1) p"
        ),
        f"WITH aug AS ({AUG_ORDERS}) SELECT COUNT(*) AS n FROM aug",
        f"WITH aug AS ({AUG_ORDERS}) SELECT COUNT(*) AS n FROM customers",
        f"WITH sales_orders AS ({AUG_ORDERS}) SELECT COUNT(*) AS n FROM sales_orders",
        f"SELECT c.name FROM customers c WHERE c.id IN (SELECT o.customer_id FROM sales_orders o WHERE {AUG})",
        f"SELECT c.name FROM customers c WHERE c.id = ANY(SELECT o.id FROM sales_orders o WHERE {AUG})",
        f"SELECT c.name, (SELECT COUNT(*) FROM sales_orders o WHERE o.customer_id = c.id AND {AUG}) AS n FROM customers c",
        f"SELECT c.name, ARRAY(SELECT o.id FROM sales_orders o WHERE {AUG}) AS n FROM customers c",
        (
            "SELECT c.name, t.n FROM customers c CROSS JOIN LATERAL (SELECT COUNT(*) AS n "
            f"FROM sales_orders o WHERE o.customer_id = c.id AND {AUG}) t"
        ),
        (
            "SELECT c.name FROM customers c ORDER BY (SELECT COUNT(*) FROM sales_orders o "
            f"WHERE o.customer_id = c.id AND {AUG})"
        ),
        f"SELECT MAX(o.subtotal) AS x FROM (sales_orders o JOIN customers c ON c.id = o.customer_id) WHERE {AUG}",
        f"SELECT o.id FROM sales_orders o, generate_series(1, 2) g WHERE {AUG}",
        f"SELECT o.id FROM sales_orders o NATURAL JOIN customers c WHERE {AUG}",
        f"SELECT MAX(o.subtotal) AS x FROM sales_orders o TABLESAMPLE BERNOULLI(5) WHERE {AUG}",
        f"SELECT MAX(o.subtotal) AS x FROM sales_orders AS o(a, b, c, d) WHERE {AUG}",
        *(
            f"SELECT COUNT(o.id) AS n FROM customers c {side} JOIN sales_orders o "
            f"ON o.customer_id = c.id WHERE {AUG}"
            for side in ("LEFT", "RIGHT", "FULL")
        ),
    ],
)
@pytest.mark.parametrize(
    "context",
    [{"scope": AUGUST}, {}, {"time_column": None}, {"all_time": True}],
    ids=["planned", "loop", "undeclared", "all_time"],
)
def test_rows_in_time_are_read_in_one_layer_only(relaxed, sql, context):
    assessment = _assess(sql, **context)
    assert assessment.status == "insufficient"
    assert SINGLE_LAYER in assessment.reason


def test_a_declared_time_column_also_means_one_layer(relaxed):
    # Movements have no registered time column; the claim comes from the contract.
    sql = (
        "SELECT t.q, MAX(m.quantity) AS x FROM inventory_movements m CROSS JOIN "
        "(SELECT MAX(n.quantity) AS q FROM inventory_movements n WHERE n.moved_at >= "
        "DATE '2025-08-01' AND n.moved_at < DATE '2025-09-01') t GROUP BY 1"
    )
    assessment = _assess(sql, time_column="inventory_movements.moved_at")
    assert SINGLE_LAYER in assessment.reason


@pytest.mark.parametrize(
    "sql",
    [
        (
            "SELECT AVG(t.n) AS 平均每区客户数 FROM (SELECT c.region_code, COUNT(*) AS n "
            "FROM customers c GROUP BY 1) t"
        ),
        (
            "SELECT m.product_id, m.quantity FROM inventory_movements m WHERE m.quantity > "
            "(SELECT AVG(n.quantity) FROM inventory_movements n)"
        ),
        (
            "SELECT p.id, (SELECT SUM(m.quantity) FROM inventory_movements m "
            "WHERE m.product_id = p.id) AS q FROM products p"
        ),
    ],
)
def test_tables_without_a_time_column_may_still_be_nested(relaxed, sql):
    assessment = _assess(sql, time_column=None)
    assert assessment.usable, assessment.reason
    assert assessment.time_column is None  # the report says no limit was used


MOVES = "JOIN inventory_movements m ON m.product_id = i.product_id"


@pytest.mark.parametrize(
    "sql",
    [
        # Beside the orders of August, rows that do not hang on them by a key.
        f"SELECT MAX(i.quantity) AS n FROM sales_order_items i CROSS JOIN sales_orders o WHERE {AUG}",
        f"SELECT MAX(i.quantity) AS n FROM sales_order_items i, sales_orders o WHERE {AUG}",
        f"SELECT MAX(i.quantity) AS n FROM sales_order_items i JOIN sales_orders o ON o.id = i.id WHERE {AUG}",
        f"SELECT MAX(i.quantity) AS n FROM sales_order_items i JOIN sales_orders o ON o.id >= i.order_id WHERE {AUG}",
        (
            "SELECT MAX(i.quantity) AS n FROM sales_order_items i JOIN sales_orders o "
            f"ON o.id = i.order_id OR i.quantity > 1 WHERE {AUG}"
        ),
        (
            "SELECT MAX(i.quantity) AS n FROM sales_order_items i JOIN sales_orders o "
            f"ON NOT (o.id = i.order_id) WHERE {AUG}"
        ),
        # Products sold in August lead to their items and movements of every month.
        f"SELECT COUNT(DISTINCT o.id) AS a, MAX(m.quantity) AS b FROM sales_orders o {ITEMS} {MOVES} WHERE {AUG}",
        (
            f"SELECT MAX(p.quantity) AS n FROM sales_orders o {ITEMS} "
            f"JOIN sales_order_items p ON p.product_id = i.product_id WHERE {AUG}"
        ),
        # The tickets of those customers, of every month.
        (
            "SELECT o.id, t.severity FROM sales_orders o JOIN customers c ON c.id = "
            f"o.customer_id JOIN service_tickets t ON t.customer_id = c.id WHERE {AUG}"
        ),
    ],
)
@pytest.mark.parametrize("scope", [AUGUST, None])
def test_rows_that_do_not_hang_on_the_period_are_refused(relaxed, sql, scope):
    assessment = _assess(sql, scope=scope)
    assert assessment.status == "incomplete", (assessment.status, assessment.reason)


def _where(condition: str) -> str:
    return f"SELECT MAX(o.subtotal) AS n FROM sales_orders o WHERE {condition}"


FROM_AUG = "o.order_date >= DATE '2025-08-01'"


@pytest.mark.parametrize(
    "condition",
    [
        f"{FROM_AUG}",
        "o.order_date < DATE '2025-09-01'",
        # An end that is no written date.
        f"{FROM_AUG} AND o.order_date <= CURRENT_DATE",
        f"{FROM_AUG} AND o.order_date <= DATE '2025-08-31' + INTERVAL '1 year'",
        f"{FROM_AUG} AND o.order_date < o.order_date + 1",
        f"{FROM_AUG} AND o.order_date < '2025-13-01'",
        f"{FROM_AUG} AND o.id < 9",
        # Negated or optional.
        f"NOT ({AUG})",
        f"{AUG} OR o.id > 0",
        f"({AUG}) OR ({FROM_AUG})",
        "o.order_date NOT BETWEEN DATE '2025-08-01' AND DATE '2025-08-31'",
        "o.order_date <> DATE '2025-08-01'",
        f"({AUG}) IS NOT NULL",
        # Every year's August.
        "EXTRACT(MONTH FROM o.order_date) = 8",
        "to_char(o.order_date, 'MM') = '08'",
        "o.order_date = o.order_date",
    ],
)
@pytest.mark.parametrize("scope", [AUGUST, None])
def test_only_two_written_dates_make_a_time_limit(relaxed, condition, scope):
    assessment = _assess(_where(condition), scope=scope)
    assert assessment.status == "incomplete", (assessment.status, assessment.reason)


@pytest.mark.parametrize(
    ("condition", "period"),
    [
        ("o.order_date BETWEEN '2025-08-01' AND '2025-08-31'", "2025-08"),
        (
            "o.order_date::date >= '2025-08-01'::date AND DATE '2025-08-31' >= o.order_date",
            "2025-08",
        ),
        ("o.order_date = DATE '2025-08-01'", "2025-08"),
        (
            f"o.id > 3 AND ({FROM_AUG} AND (o.order_date < DATE '2025-09-01'))",
            "2025-08",
        ),
        (
            "o.order_date >= '2025-08-01' AND o.order_date <= TIMESTAMP '2025-08-31 23:59:59'",
            "2025-08",
        ),
        ("o.order_date BETWEEN '2025-07-01' AND '2025-09-30'", "2025-Q3"),
        (
            "o.order_date BETWEEN '2025-07-01' AND '2025-08-31'",
            "2025-08 compared_to 2025-07",
        ),
        (
            f"({AUG}) OR (o.order_date BETWEEN '2024-08-01' AND '2024-08-31')",
            "2025-08 compared_to 2024-08",
        ),
        ("o.order_date BETWEEN '2025-01-01' AND '2025-03-31'", "最近的一个季度"),
    ],
)
def test_written_periods_pass(relaxed, condition, period):
    assessment = _assess(_where(condition), scope={"period": period})
    assert assessment.usable, assessment.reason
    assert assessment.time_column == ORDER_TIME


@pytest.mark.parametrize(
    ("condition", "period"),
    [
        # All of 2025 around August: the figure beside the August one is another period's.
        ("o.order_date BETWEEN '2025-01-01' AND '2025-12-31'", "2025-08"),
        ("o.order_date BETWEEN '2025-08-01' AND '2025-09-01'", "2025-08"),
        ("o.order_date > '2025-07-31' AND o.order_date < '2025-09-01'", "2025-08"),
        (AUG, "2025-Q3"),
        (AUG, "2025-08 compared_to 2025-07"),
        # The eleven months between them are neither.
        (
            "o.order_date BETWEEN '2024-08-01' AND '2025-08-31'",
            "2025-08 compared_to 2024-08",
        ),
        (f"({AUG}) OR (o.order_date = '2025-10-01')", "2025-08"),
    ],
)
def test_another_period_than_the_planned_one_is_refused(relaxed, condition, period):
    sql = _where(condition).replace(
        "SELECT", f"SELECT COUNT(o.id) FILTER (WHERE {AUG}) AS a,"
    )
    assessment = _assess(sql, scope={"period": period})
    assert assessment.status == "incomplete"
    assert "计划的期间" in assessment.reason


@pytest.mark.parametrize(
    "sql",
    [
        f"SELECT MAX(i.quantity) AS n FROM sales_order_items i, sales_orders o WHERE o.id = i.order_id AND {AUG}",
        f"SELECT COUNT(DISTINCT c.id) AS n FROM sales_orders o JOIN customers c ON o.customer_id = c.id WHERE {AUG}",
        f"SELECT c.name FROM customers c JOIN sales_orders o ON o.customer_id = c.id WHERE {AUG}",
        (
            f"SELECT c.name, MAX(i.quantity) AS n FROM sales_order_items i "
            "JOIN sales_orders o ON o.id = i.order_id JOIN customers c "
            f"ON c.id = o.customer_id WHERE {AUG} GROUP BY 1 HAVING COUNT(DISTINCT o.id) > 1"
        ),
    ],
)
def test_rows_that_hang_on_the_period_pass(relaxed, sql):
    assessment = _assess(sql, scope=AUGUST)
    assert assessment.usable, assessment.reason
    assert assessment.time_column == ORDER_TIME


def test_movements_without_a_registered_time_column_report_no_limit(relaxed):
    sql = "SELECT MAX(m.quantity) AS x FROM inventory_movements m"
    assessment = _assess(sql, time_column=None)
    assert assessment.usable, assessment.reason
    assert assessment.time_column is None


@pytest.mark.parametrize("inner", ["COUNT(DISTINCT o.customer_id)", "MAX(o.subtotal)"])
def test_a_window_total_beside_a_registered_metric_repeats_no_row(monkeypatch, inner):
    # A customer who bought three products would be counted three times.
    sql = (
        "SELECT i.product_id, SUM(i.line_amount) AS order_item_amount, "
        f"SUM({inner}) OVER () AS total "
        "FROM sales_order_items i JOIN sales_orders o ON o.id = i.order_id "
        f"WHERE o.status = 'delivered' AND {AUG} GROUP BY i.product_id"
    )
    without = sql.replace(f", SUM({inner}) OVER () AS total", "")
    for on in (False, True):
        monkeypatch.setattr(get_settings(), "metric_gate_relaxed_enabled", on)
        assert _assess(without, ref="order_item_amount/v1").status == "supported"
        assert not _assess(sql, ref="order_item_amount/v1").usable


def test_without_a_snapshot_nothing_is_unregistered(relaxed):
    assert not assess_metric_query("SELECT c.id FROM customers c", _contract()).usable


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT c.phone FROM customers c",
        "SELECT * FROM customers c",
        "SELECT o.id FROM payroll o",
        "DELETE FROM customers",
        "SELECT pg_sleep(9) FROM customers",
    ],
)
def test_the_sql_tool_still_refuses_what_it_refused(relaxed, sql):
    # The gate looks at definitions only; closed columns stay the validator's job.
    with pytest.raises(ValueError, match=r"."):
        validate_sql(sql, set(CATALOG.tables), catalog=CATALOG)


# Registered metrics: the arithmetic the plan names.
S = "SUM(o.total_amount)"
N = "COUNT(o.id)"


def _registered(select: str, alias: str = "x"):
    return _assess(
        f'SELECT o.customer_id, {select} AS "{alias}" FROM sales_orders o '
        f"WHERE o.status = 'delivered' AND {AUG} GROUP BY o.customer_id",
        ref="revenue/v1",
    )


@pytest.mark.parametrize(
    "select",
    [
        f"{S} / {N} * 100",
        f"{S} / {N} * 100.0",
        f"{S} * 100 / {N}",
        f"{S} * 100.0 / {N}",
        f"100 * {S} / {N}",
        f"100.0 * {S} / {N}",
        f"100.0 * ({S} / {N})",
        f"100::numeric * {S} / {N}",
        f"ROUND({S} * 100.0 / NULLIF({N}, 0), 2)",
        f"ROUND({S} / NULLIF({N}, 0), 4) * 100",
        f"{S} * 100.0 / SUM({S}) OVER ()",
        f"ROUND(100.0 * {S} / NULLIF(SUM({S}) OVER (), 0), 2)",
        f"{S} / SUM({S}) OVER (PARTITION BY o.customer_id)",
    ],
)
def test_percentages_and_shares_pass_in_any_order(relaxed, select):
    assessment = _registered(select)
    assert assessment.status == "supported", assessment.reason


@pytest.mark.parametrize(
    "select",
    [
        f"{S} * 100",
        f"{S} * 100.0",
        f"{S} * 2",
        f"{S} / 7",
        f"{S} * 100 / 2",
        f"{S} * 100.0 / {N} * 100",
        f"{S} / ({N} * 100)",
        f"({S} * 100.0 - {S}) / {S}",
        f"ROUND({S} / {N}) * 100",
        "SUM(o.total_amount * 2)",
        # The company's total beside one customer is not that customer's revenue.
        f"SUM({S}) OVER ()",
        f"{S} * 100.0 / SUM({S}) OVER (ORDER BY o.customer_id)",
        f"{S} / 10000",
    ],
)
def test_other_rewrites_stay_refused(relaxed, select):
    assert _registered(select).status == "insufficient"


@pytest.mark.parametrize(
    ("select", "alias", "accepted"),
    [
        (f"{S} / 10000", "销售额（万元）", True),
        (f"ROUND({S} / 10000.0, 2)", "销售额（万元）", True),
        (f"{S} / 100000000", "销售额（亿元）", True),
        (f"{S} / 10000", "销售额", False),
        (f"{S} / 10000", "销售额（百万元）", False),
        (f"{S} / 100000000", "销售额（万元）", False),
        (f"{S} / 1000", "销售额（千元）", False),
        (f"{S} * 0.0001", "销售额（万元）", False),
        (S, "销售额（万元）", False),
    ],
)
def test_only_a_declared_and_named_unit_conversion_passes(
    relaxed, select, alias, accepted
):
    assessment = _registered(select, alias)
    assert (assessment.status == "supported") is accepted, assessment.reason
    if accepted:
        assert assessment.unit is None  # the column no longer holds yuan


def test_a_count_ratio_must_not_divide_integers(relaxed):
    contract = {"ref": "ticket_count/v1", "time_column": "service_tickets.opened_date"}
    sql = "SELECT {} AS share FROM service_tickets t WHERE " + TICKETS
    high = "COUNT(t.id) FILTER (WHERE t.opened_date < DATE '2025-08-15')"
    whole = _assess(sql.format(f"{high} / COUNT(t.id) * 100"), **contract)
    exact = _assess(sql.format(f"{high} * 100.0 / COUNT(t.id)"), **contract)
    assert not whole.usable
    assert "整数" in whole.reason
    assert exact.status == "supported", exact.reason


def test_a_figure_beside_the_metric_is_reported_as_undeclared(relaxed):
    assert not _registered(S).undeclared
    assert not _registered(f"{S} * 100.0 / SUM({S}) OVER ()").undeclared
    assert _registered(f"{S} AS revenue, MAX(o.total_amount)").undeclared
