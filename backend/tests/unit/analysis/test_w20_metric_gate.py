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
            "SELECT AVG(p.orders) AS 平均每客户订单 FROM (SELECT o.customer_id, "
            f"COUNT(*) AS orders FROM sales_orders o WHERE {AUG} GROUP BY 1) p"
        ),
        ORDER_TIME,
    ),
    (
        (
            "SELECT c.name FROM customers c WHERE EXISTS (SELECT 1 FROM sales_orders o "
            f"WHERE o.customer_id = c.id AND {AUG})"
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
                f"WITH t AS (SELECT o.total_amount AS x FROM sales_orders o WHERE {AUG}) "
                "SELECT SUM(t.x) AS 合计 FROM t"
            ),
            "revenue/v1",
        ),
        (
            (
                "SELECT SUM(t.m) AS 合计 FROM (SELECT o.id, MAX(o.total_amount) AS m "
                f"FROM sales_orders o WHERE {AUG} GROUP BY o.id) t"
            ),
            "revenue/v1",
        ),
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
        (
            (
                "SELECT t.a * t.n AS s FROM (SELECT AVG(i.quantity) AS a, COUNT(i.id) AS n "
                "FROM sales_order_items i JOIN sales_orders o ON o.id = i.order_id "
                f"WHERE {AUG}) t"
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
        # The join sits below, beside or inside what is added up.
        (
            "WITH x AS (SELECT o.customer_id, i.quantity * i.unit_cost AS cost "
            "FROM sales_order_items i JOIN sales_orders o ON o.id = i.order_id "
            f"WHERE {AUG}) SELECT SUM(x.cost) AS 成本 FROM x "
            "JOIN customers c ON c.id = x.customer_id"
        ),
        (
            "WITH x AS (SELECT o.subtotal AS s FROM sales_orders o JOIN sales_order_items i "
            f"ON i.order_id = o.id WHERE {AUG}) SELECT SUM(x.s) AS 小计 FROM x"
        ),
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
        (
            "SELECT SUM(o.subtotal) AS 小计 FROM sales_orders o JOIN "
            "(SELECT i.order_id FROM sales_order_items i) i ON i.order_id = o.id "
            f"WHERE {AUG}"
        ),
    ],
)
def test_possibly_repeated_rows_are_not_added_up(relaxed, sql):
    assessment = _assess(sql, scope=AUGUST)
    assert not assessment.usable
    assert "重复" in assessment.reason or "关联" in assessment.reason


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
        # One layer is limited, the other is not.
        (
            (
                "SELECT a.n, b.m FROM (SELECT COUNT(*) AS n FROM sales_orders o "
                f"WHERE {AUG}) a CROSS JOIN (SELECT MAX(o.total_amount) AS m "
                "FROM sales_orders o) b"
            ),
            ORDER_TIME,
            None,
        ),
        (
            (
                "SELECT MAX(i.quantity)::numeric / (SELECT MAX(t.id) FROM "
                f"service_tickets t WHERE {TICKETS}) AS n FROM sales_order_items i "
                f"JOIN sales_orders o ON o.id = i.order_id WHERE {AUG}"
            ),
            ORDER_TIME,
            None,
        ),
        # A LEFT JOIN keeps the items and tickets of every month.
        (
            (
                "SELECT MAX(i.quantity) AS q FROM sales_order_items i "
                f"LEFT JOIN sales_orders o ON o.id = i.order_id AND {AUG}"
            ),
            ORDER_TIME,
            None,
        ),
        (
            (
                "SELECT o.id, c.name FROM sales_orders o "
                f"LEFT JOIN customers c ON c.id = o.customer_id AND {AUG}"
            ),
            ORDER_TIME,
            None,
        ),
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
    def assess(column):
        chain = [
            f"c0 AS (SELECT o.{column} AS x, o.id AS y FROM sales_orders o WHERE {AUG})"
        ]
        chain += [
            f"c{n} AS (SELECT a.x + a.y AS x, a.x - a.y AS y FROM c{n - 1} a)"
            for n in range(1, 40)
        ]
        sql = f"WITH {', '.join(chain)} SELECT SUM(z.x) AS s FROM c39 z"
        return _assess(sql, scope=AUGUST)

    assert "revenue/v1" in assess("total_amount").reason
    assert assess("subtotal").usable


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
        # One customer in two months is counted twice.
        (
            "SELECT SUM(t.n) AS 客户数 FROM (SELECT o.status, COUNT(DISTINCT "
            f"o.customer_id) AS n FROM sales_orders o WHERE {AUG} GROUP BY 1) t"
        ),
        (
            "SELECT o.status, COUNT(DISTINCT o.customer_id) * 100.0 / "
            "SUM(COUNT(DISTINCT o.customer_id)) OVER () AS 占比 "
            f"FROM sales_orders o WHERE {AUG} GROUP BY 1"
        ),
        # MAX around a repeated value, then added up.
        (
            "SELECT SUM(t.m) AS x FROM (SELECT i.product_id, MAX(o.subtotal) AS m "
            f"FROM sales_orders o {ITEMS} WHERE {AUG} GROUP BY 1) t"
        ),
        (
            "SELECT COUNT(t.id) AS 订单数 FROM (SELECT o.id, i.product_id "
            f"FROM sales_orders o {ITEMS} WHERE {AUG} GROUP BY 1, 2) t"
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
        # The company's figure beside every region.
        (
            f"SELECT c.region_code, (SELECT COUNT(*) FROM sales_orders o WHERE {AUG}) "
            "AS 订单数 FROM customers c"
        ),
        (
            "SELECT c.region_code, t.n AS 订单数 FROM customers c CROSS JOIN "
            f"(SELECT COUNT(*) AS n FROM sales_orders o WHERE {AUG}) t"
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
        (
            "SELECT c.region_code, COUNT(o.id) AS 订单数 FROM customers c LEFT JOIN "
            f"sales_orders o ON o.customer_id = c.id AND {AUG} GROUP BY 1"
        ),
        (
            "SELECT c.name, (SELECT COUNT(*) FROM sales_orders o "
            f"WHERE o.customer_id = c.id AND {AUG}) AS 订单数 FROM customers c"
        ),
        (
            "SELECT a.n, b.m FROM (SELECT COUNT(*) AS n FROM sales_orders o "
            f"WHERE {AUG}) a CROSS JOIN (SELECT MAX(o.subtotal) AS m "
            f"FROM sales_orders o WHERE {AUG}) b"
        ),
        (
            "SELECT o.status, COUNT(*) * 100.0 / (SELECT COUNT(*) FROM sales_orders o "
            f"WHERE {AUG}) AS 占比 FROM sales_orders o WHERE {AUG} GROUP BY 1"
        ),
        (
            "SELECT COUNT(*) AS 组合数 FROM (SELECT o.id, i.product_id "
            f"FROM sales_orders o {ITEMS} WHERE {AUG} GROUP BY 1, 2) t"
        ),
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
            f"FROM sales_orders o WHERE o.customer_id = c.id AND {AUG}) t"
        ),
        f"SELECT c.name, ARRAY(SELECT o.id FROM sales_orders o WHERE {AUG}) FROM customers c",
        (
            "SELECT c.name FROM customers c ORDER BY (SELECT COUNT(*) FROM sales_orders o "
            f"WHERE o.customer_id = c.id AND {AUG})"
        ),
        f"SELECT c.name FROM customers c WHERE c.id = ANY(SELECT o.id FROM sales_orders o WHERE {AUG})",
        f"SELECT c.name FROM customers c, (SELECT o.id FROM sales_orders o WHERE {AUG}) t (k)",
    ],
)
def test_unusual_subqueries_get_an_answer_not_an_exception(relaxed, sql):
    assert _assess(sql, scope=AUGUST).status in (
        "unregistered",
        "insufficient",
        "incomplete",
    )


AUG_ORDERS = f"SELECT o.id, o.customer_id FROM sales_orders o WHERE {AUG}"
LEFT_ORDERS = (
    f"FROM customers c LEFT JOIN sales_orders o ON o.customer_id = c.id AND {AUG}"
)


@pytest.mark.parametrize(
    "sql",
    [
        # LEFT JOIN keeps every customer and every item.
        f"SELECT COUNT(DISTINCT c.id) AS 下单客户数 {LEFT_ORDERS}",
        f"SELECT c.region_code, COUNT(o.id) AS a, COUNT(DISTINCT c.id) AS b {LEFT_ORDERS} GROUP BY 1",
        f"SELECT c.region_code, COUNT(o.id) AS a {LEFT_ORDERS} GROUP BY 1 HAVING COUNT(DISTINCT c.id) > 5",
        f"SELECT c.name {LEFT_ORDERS}",
        f"SELECT t.n AS 客户数 FROM (SELECT COUNT(DISTINCT c.id) AS n {LEFT_ORDERS}) t",
        f"SELECT COUNT(DISTINCT t.id) AS 客户数 FROM (SELECT c.id, COUNT(o.id) AS n {LEFT_ORDERS} GROUP BY 1) t",
        (
            f"WITH aug AS ({AUG_ORDERS}) SELECT COUNT(DISTINCT i.product_id) AS 动销产品数 "
            "FROM sales_order_items i LEFT JOIN aug ON aug.id = i.order_id"
        ),
        (
            f"WITH aug AS ({AUG_ORDERS}) SELECT COUNT(DISTINCT c.id) AS 下单客户数 "
            "FROM customers c LEFT JOIN aug ON aug.customer_id = c.id"
        ),
        (
            "SELECT COUNT(DISTINCT c.id) AS n FROM sales_orders o "
            f"RIGHT JOIN customers c ON c.id = o.customer_id AND {AUG}"
        ),
        (
            "SELECT COUNT(DISTINCT c.id) AS n FROM sales_orders o "
            f"FULL JOIN customers c ON c.id = o.customer_id WHERE {AUG} OR o.id IS NULL"
        ),
        # Named but not used, or not joined.
        f"WITH aug AS ({AUG_ORDERS}) SELECT COUNT(*) AS n FROM customers",
        f"WITH aug AS ({AUG_ORDERS}) SELECT COUNT(DISTINCT i.product_id) AS n FROM sales_order_items i",
        f"WITH aug AS ({AUG_ORDERS}) SELECT MAX(i.quantity) AS n FROM sales_order_items i CROSS JOIN aug",
        f"SELECT MAX(i.quantity) AS n FROM sales_order_items i, sales_orders o WHERE {AUG}",
        # Negated, optional, or always true.
        f"SELECT MAX(i.quantity) AS n FROM sales_order_items i WHERE i.order_id NOT IN (SELECT o.id FROM sales_orders o WHERE {AUG})",
        (
            "SELECT MAX(i.quantity) AS n FROM sales_order_items i WHERE NOT EXISTS "
            f"(SELECT 1 FROM sales_orders o WHERE o.id = i.order_id AND {AUG})"
        ),
        (
            "SELECT MAX(i.quantity) AS n FROM sales_order_items i WHERE i.quantity > 1 OR EXISTS "
            f"(SELECT 1 FROM sales_orders o WHERE o.id = i.order_id AND {AUG})"
        ),
        f"SELECT MAX(i.quantity) AS n FROM sales_order_items i WHERE EXISTS (SELECT 1 FROM sales_orders o WHERE {AUG})",
        (
            "SELECT MAX(i.quantity) AS n FROM sales_order_items i WHERE EXISTS "
            f"(SELECT COUNT(*) FROM sales_orders o WHERE o.id = i.order_id AND {AUG})"
        ),
        # Products sold in August lead to their items of every month.
        (
            "SELECT MAX(i.quantity) AS n FROM sales_order_items i JOIN (SELECT p.product_id "
            f"FROM sales_order_items p JOIN sales_orders o ON o.id = p.order_id WHERE {AUG}) t "
            "ON t.product_id = i.product_id"
        ),
        # Not a period: every year's August, or another column.
        "SELECT MAX(o.subtotal) AS n FROM sales_orders o WHERE EXTRACT(MONTH FROM o.order_date) = 8",
        "SELECT MAX(o.subtotal) AS n FROM sales_orders o WHERE to_char(o.order_date, 'MM') = '08'",
        (
            "SELECT MAX(o.subtotal) AS n FROM sales_orders o JOIN customers c "
            "ON c.id = o.customer_id WHERE o.order_date = c.signup_date"
        ),
    ],
)
@pytest.mark.parametrize("scope", [AUGUST, None])
def test_a_time_limit_that_does_not_reach_the_figure_is_refused(relaxed, sql, scope):
    assessment = _assess(sql, scope=scope)
    assert assessment.status == "incomplete", (assessment.status, assessment.reason)


@pytest.mark.parametrize(
    "sql",
    [
        f"SELECT c.region_code, COUNT(o.id) AS 订单数 {LEFT_ORDERS} GROUP BY 1",
        f"SELECT c.name, o.id {LEFT_ORDERS}",
        (
            "SELECT c.name, t.n AS 订单数 FROM customers c LEFT JOIN (SELECT o.customer_id, "
            f"COUNT(*) AS n FROM sales_orders o WHERE {AUG} GROUP BY 1) t ON t.customer_id = c.id"
        ),
        f"WITH t AS (SELECT c.name, COUNT(o.id) AS n {LEFT_ORDERS} GROUP BY 1) SELECT t.name, t.n FROM t",
        # WHERE drops the customers without an order.
        (
            "SELECT COUNT(DISTINCT c.id) AS 下单客户数 FROM customers c LEFT JOIN "
            f"sales_orders o ON o.customer_id = c.id WHERE {AUG}"
        ),
        (
            f"WITH aug AS ({AUG_ORDERS}) SELECT COUNT(DISTINCT i.product_id) AS 动销产品数 "
            "FROM sales_order_items i JOIN aug ON aug.id = i.order_id"
        ),
        f"WITH aug AS ({AUG_ORDERS}) SELECT COUNT(DISTINCT c.id) AS n FROM customers c JOIN aug ON aug.customer_id = c.id",
        f"SELECT COUNT(DISTINCT c.id) AS n FROM customers c WHERE c.id IN (SELECT o.customer_id FROM sales_orders o WHERE {AUG})",
        f"SELECT MAX(i.quantity) AS n FROM sales_order_items i WHERE i.order_id IN (SELECT o.id FROM sales_orders o WHERE {AUG})",
        (
            "SELECT MAX(i.quantity) AS n FROM sales_order_items i WHERE EXISTS "
            f"(SELECT 1 FROM sales_orders o WHERE o.id = i.order_id AND {AUG})"
        ),
        (
            "SELECT MAX(i.quantity) AS n FROM sales_orders o "
            f"LEFT JOIN sales_order_items i ON i.order_id = o.id WHERE {AUG}"
        ),
        f"SELECT MAX(i.quantity) AS n FROM sales_order_items i, sales_orders o WHERE o.id = i.order_id AND {AUG}",
        (
            "SELECT MAX(o.subtotal) AS n FROM sales_orders o WHERE o.order_date >= "
            "DATE '2025-08-01' AND (o.order_date < DATE '2025-09-01')"
        ),
    ],
)
def test_a_time_limit_that_reaches_the_figure_passes(relaxed, sql):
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
