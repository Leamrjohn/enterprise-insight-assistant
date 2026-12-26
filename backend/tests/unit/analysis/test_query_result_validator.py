import pytest
from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
from app.modules.analysis.data.query_contract import QueryContract
from app.modules.analysis.data.query_validation import assess_query_result

SUM_SQL = 'SELECT SUM(o.total_amount) AS "销售额" FROM sales_orders o'


@pytest.mark.parametrize("row", [None, 1, "bad", {"销售额": 1}, [], [1, 2]])
def test_malformed_row_is_rejected_before_aggregate_check(row) -> None:
    assessment = assess_query_result(
        sql=SUM_SQL,
        columns=["销售额"],
        rows=[row],
        contract=QueryContract(
            required_concepts=["销售额"],
            expected_columns=["销售额"],
            result_kind="aggregate",
        ),
    )

    assert assessment.status == "invalid_result_shape"


def test_empty_rows_are_not_promoted_to_supported_evidence() -> None:
    assessment = assess_query_result(
        sql=SUM_SQL,
        columns=["销售额"],
        rows=[],
        contract=QueryContract(
            required_concepts=["销售额", "2026年6月"],
            expected_columns=["销售额"],
            result_kind="aggregate",
        ),
    )

    assert assessment.status == "no_matching_records"


def test_aggregate_zero_is_a_supported_observation_not_an_empty_result() -> None:
    assessment = assess_query_result(
        sql=SUM_SQL,
        columns=["销售额"],
        rows=[(0,)],
        contract=QueryContract(
            required_concepts=["销售额"],
            expected_columns=["销售额"],
            result_kind="aggregate",
        ),
    )

    assert assessment.status == "supported"


def test_null_total_of_a_not_null_column_is_no_records() -> None:
    assert _status(SUM_SQL, [(None,)], columns=["销售额"]) == "no_matching_records"


@pytest.mark.parametrize(
    "sql",
    [
        # Tickets exist, only their days are blank; an old snapshot recorded nothing.
        'SELECT AVG(t.resolution_days) AS "销售额" FROM service_tickets t',
        'SELECT SUM(o.discount_amount) AS "销售额" FROM sales_orders o',
        # A growth rate without a previous period.
        (
            'SELECT SUM(o.total_amount) / NULLIF(SUM(o.total_amount), 0) AS "销售额" '
            "FROM sales_orders o"
        ),
        # No measure in the SQL, whatever the contract claims.
        'SELECT o.total_amount AS "销售额" FROM sales_orders o',
        "not SQL (",
    ],
)
def test_a_blank_aggregate_that_proves_nothing_is_not_called_no_records(sql) -> None:
    """#270: one all-NULL row used to be "confirmed none" without reading the SQL."""
    assert _status(sql, [(None,)], columns=["销售额"]) == "invalid_result_shape"


def test_without_a_catalog_a_blank_aggregate_is_not_called_no_records() -> None:
    status = _status(SUM_SQL, [(None,)], columns=["销售额"], catalog=None)
    assert status == "invalid_result_shape"


@pytest.mark.parametrize(
    ("sql", "row", "columns"),
    [
        (SUM_SQL, (None,), ("销售额",)),
        (
            "SELECT '华东' AS 区域, SUM(o.total_amount) AS 销售额 FROM sales_orders o",
            ("华东", None),
            ("区域", "销售额"),
        ),
    ],
)
def test_a_stored_nan_shown_as_blank_is_not_called_no_records(sql, row, columns):
    status = _status(sql, [row], columns=columns, non_finite=True)
    assert status == "invalid_result_shape"


def test_null_record_field_is_not_treated_as_an_empty_aggregate() -> None:
    assessment = assess_query_result(
        sql='SELECT c.contract_end_date AS "合同到期日" FROM customers c',
        columns=["合同到期日"],
        rows=[(None,)],
        contract=QueryContract(
            required_concepts=["合同到期日"],
            expected_columns=["合同到期日"],
            result_kind="records",
        ),
    )

    assert assessment.status == "supported"


def test_result_columns_must_match_the_query_contract() -> None:
    assessment = assess_query_result(
        sql=SUM_SQL,
        columns=["订单数量"],
        rows=[(3,)],
        contract=QueryContract(
            required_concepts=["销售额"],
            expected_columns=["销售额"],
            result_kind="aggregate",
        ),
    )

    assert assessment.status == "invalid_result_shape"
    assert "销售额" in assessment.reason


# --- W2-1: a label beside an empty measure is no evidence ---

CATALOG = SnapshotCatalog.from_snapshot(
    {
        "tables": {
            "sales_orders": [
                {"name": "total_amount", "nullable": False},
                {"name": "discount_amount"},  # an old snapshot: nothing recorded
            ],
            "service_tickets": [{"name": "resolution_days", "nullable": True}],
        }
    }
)
LABELLED = "SELECT '华东' AS 区域, {} AS 销售额 FROM sales_orders o"
GROUPED = (
    "SELECT c.region_code AS 区域, SUM(o.total_amount) AS 销售额 FROM customers c "
    "LEFT JOIN sales_orders o ON o.customer_id = c.id GROUP BY c.region_code"
)
SALES = "(SELECT region_code, SUM(total_amount) AS s FROM sales_orders GROUP BY 1)"


def _status(
    sql,
    rows,
    *,
    kind="aggregate",
    catalog=CATALOG,
    columns=("区域", "销售额"),
    non_finite=False,
):
    return assess_query_result(
        sql=sql,
        columns=list(columns),
        rows=rows,
        contract=QueryContract(
            required_concepts=["销售额"],
            expected_columns=[columns[-1]],
            result_kind=kind,
        ),
        catalog=catalog,
        non_finite=non_finite,
    ).status


@pytest.mark.parametrize("kind", ["aggregate", "comparison", "records"])
@pytest.mark.parametrize(
    "measure", ["SUM(o.total_amount)", "ROUND(AVG(o.total_amount), 2)"]
)
def test_a_labelled_empty_total_of_a_not_null_column_is_no_records(kind, measure):
    sql = LABELLED.format(measure) + " WHERE EXISTS (SELECT 1 FROM customers c)"
    assert _status(sql, [("华东", None)], kind=kind) == "no_matching_records"


@pytest.mark.parametrize(
    "sql",
    [
        # Rows may exist: nothing proves the column cannot be blank.
        LABELLED.format("SUM(o.discount_amount)"),
        "SELECT '高' AS 区域, AVG(t.resolution_days) AS 销售额 FROM service_tickets t",
        # A ratio, a split period, a window: NULL without meaning "no rows".
        LABELLED.format("SUM(o.total_amount) / NULLIF(SUM(o.total_amount), 0)"),
        LABELLED.format("SUM(o.total_amount) FILTER (WHERE o.id > 1)"),
        LABELLED.format("SUM(CASE WHEN o.id > 1 THEN o.total_amount END)"),
        LABELLED.format("SUM(o.total_amount) OVER ()"),
        LABELLED.format("SUM(o.total_amount) / COUNT(*) OVER ()"),
        LABELLED.format(
            "(SELECT x.s FROM (SELECT SUM(total_amount) AS s, ROW_NUMBER() OVER "
            "(ORDER BY id) AS rn FROM sales_orders GROUP BY id) x WHERE x.rn = 1)"
        ),
        GROUPED,
        # The measure is found through a CTE, a subquery, a star and a scalar subquery.
        (
            f"WITH t AS {SALES} SELECT r.name AS 区域, t.s AS 销售额 FROM regions r "
            "LEFT JOIN t ON t.region_code = r.code"
        ),
        f"SELECT * FROM {SALES} AS t",
        (
            "SELECT '华东' AS 区域, (SELECT SUM(total_amount) FROM sales_orders) AS 销售额 "
            "FROM regions r"
        ),
        f"SELECT '华东' AS 区域, SUM(t.s) AS 销售额 FROM {SALES} AS t",
        (
            f"WITH t AS {SALES} SELECT '华东' AS 区域, (SELECT x.s FROM t x) AS 销售额 "
            "FROM regions r"
        ),
        (
            "SELECT u.a AS 区域, u.b AS 销售额 FROM (SELECT '华东' AS a, NULL AS b "
            "UNION ALL SELECT '华东', SUM(o.total_amount) FROM sales_orders o) u"
        ),
    ],
)
def test_an_empty_measure_that_proves_nothing_is_neither_evidence_nor_no_records(sql):
    assert _status(sql, [("华东", None)]) == "invalid_result_shape"


def test_without_a_catalog_an_empty_labelled_total_is_not_called_no_records():
    sql = LABELLED.format("SUM(o.total_amount)")
    assert _status(sql, [("华东", None)], catalog=None) == "invalid_result_shape"


def test_a_descending_top_n_of_nulls_does_not_say_there_is_no_data():
    """PostgreSQL sorts NULL first on DESC, so real totals may sit below the limit."""
    rows = [("华东", None), ("华北", None)]
    sql = GROUPED + " ORDER BY 2 DESC LIMIT 2"
    assert _status(sql, rows) == "invalid_result_shape"


@pytest.mark.parametrize(
    ("sql", "rows"),
    [
        (GROUPED, [("华北", None), ("华东", 100)]),
        (GROUPED, [("华东", 0)]),
        (
            "SELECT c.name AS 区域, c.contract_end_date AS 销售额 FROM customers c",
            [("甲", None)],
        ),
        # A blank label is not a blank measure.
        (GROUPED, [(None, 5)]),
    ],
)
def test_a_measured_value_or_a_plain_blank_field_stays_evidence(sql, rows):
    assert _status(sql, rows) == "supported"


def test_a_null_total_beside_a_zero_count_stays_evidence():
    sql = "SELECT '华东' AS 区域, COUNT(o.id) AS 数量, SUM(o.total_amount) AS 销售额 FROM sales_orders o"
    columns = ("区域", "数量", "销售额")
    assert _status(sql, [("华东", 0, None)], columns=columns) == "supported"


@pytest.mark.parametrize(
    "position",
    [
        "RANK() OVER (ORDER BY t.s DESC)",
        "ROW_NUMBER() OVER (ORDER BY t.s DESC)",
        "COUNT(*) OVER ()",
    ],
)
def test_a_rank_beside_an_empty_measure_is_not_a_measured_value(position):
    """The real first place is hidden below a region without any sales."""
    sql = (
        f"WITH t AS {SALES} SELECT r.name AS 区域, {position} AS 排名, t.s AS 销售额 "
        "FROM regions r LEFT JOIN t ON t.region_code = r.code LIMIT 1"
    )
    columns = ("区域", "排名", "销售额")
    assert _status(sql, [("新区", 1, None)], columns=columns) == "invalid_result_shape"


def test_empty_totals_of_two_joined_tables_do_not_prove_there_are_no_records():
    """Orders without invoices: the inner join is empty, the orders are not."""
    catalog = SnapshotCatalog(
        tables={},
        joins=frozenset(),
        not_null_columns=frozenset({("sales_orders", "a"), ("invoices", "b")}),
    )
    sql = (
        "SELECT '华东' AS 区域, SUM(o.a) AS 订单额, SUM(i.b) AS 开票额 "
        "FROM sales_orders o JOIN invoices i ON i.order_id = o.id"
    )
    columns = ("区域", "订单额", "开票额")
    status = _status(sql, [("华东", None, None)], columns=columns, catalog=catalog)
    assert status == "invalid_result_shape"


# --- #273: a total inside LATERAL is a measure too ---

OF_CUSTOMER = "SELECT {} FROM sales_orders o WHERE o.customer_id = c.id"
BLANK_TOTAL = f"LATERAL ({OF_CUSTOMER.format('SUM(o.total_amount) AS s')}) l"


@pytest.mark.parametrize(
    "sql",
    [
        f"SELECT c.name AS 区域, l.s AS 销售额 FROM customers c LEFT JOIN {BLANK_TOTAL} ON true",
        f"SELECT c.name AS 区域, ROUND(l.s, 2) AS 销售额 FROM customers c, {BLANK_TOTAL}",
        f"SELECT c.name AS 区域, s AS 销售额 FROM customers c CROSS JOIN {BLANK_TOTAL}",
        f"SELECT c.name AS 区域, l.* FROM customers c CROSS JOIN {BLANK_TOTAL}",
        f"SELECT c.name AS 区域, l.t AS 销售额 FROM customers c, {BLANK_TOTAL}(t)",
        f"SELECT c.name AS 区域, (SELECT l.s) AS 销售额 FROM customers c, {BLANK_TOTAL}",
        (
            "SELECT q.n AS 区域, q.s AS 销售额 FROM (SELECT c.name AS n, l.s "
            f"FROM (customers c LEFT JOIN {BLANK_TOTAL} ON true)) q"
        ),
        (
            "SELECT c.name AS 区域, l.b AS 销售额 FROM customers c, LATERAL (SELECT 1 AS a, "
            f"NULL AS b UNION ALL {OF_CUSTOMER.format('2, AVG(o.total_amount)')}) l"
        ),
        (
            "SELECT c.name AS 区域, l.s AS 销售额 FROM customers c, LATERAL (WITH w AS "
            f"({OF_CUSTOMER.format('SUM(o.total_amount) AS s')}) SELECT w.s FROM w) l"
        ),
        # One LATERAL reads the total of the one to its left.
        (
            f"SELECT c.name AS 区域, m.r AS 销售额 FROM customers c, {BLANK_TOTAL}, "
            "LATERAL (SELECT ROUND(l.s / 2, 2) AS r) m"
        ),
        (
            f"SELECT c.name AS 区域, m.r AS 销售额 FROM customers c, {BLANK_TOTAL}, "
            "LATERAL (SELECT x.r FROM (SELECT l.s AS r) x) m"
        ),
        # Other sources before, between and around them, and a CTE of the same query.
        (
            "WITH c AS (SELECT * FROM customers) SELECT c.name AS 区域, m.r AS 销售额 "
            f"FROM c JOIN regions g ON g.id = c.id JOIN {BLANK_TOTAL} ON true "
            "JOIN regions z ON true JOIN LATERAL (SELECT l.s AS r) m ON true"
        ),
        (
            f"SELECT c.name AS 区域, m.r AS 销售额 FROM regions g, (customers c JOIN {BLANK_TOTAL} "
            "ON true JOIN LATERAL (SELECT 1 AS r UNION ALL SELECT l.s) m ON true)"
        ),
        (
            "SELECT c.name AS 区域, m.r AS 销售额 FROM customers c, LATERAL (SELECT k.r FROM "
            f"regions g, {BLANK_TOTAL}, LATERAL (WITH w AS (SELECT l.s AS r) SELECT w.r FROM w) k) m"
        ),
    ],
)
def test_a_blank_total_read_through_lateral_is_no_evidence(sql):
    assert _status(sql, [("新区", None)]) == "invalid_result_shape"
    assert _status(sql, [("新区", None), ("华东", 100)]) == "supported"
    assert _status(sql, [("新区", 0)]) == "supported"


@pytest.mark.parametrize(
    "source",
    [
        # A plain field of the latest order, not a total.
        f"LATERAL ({OF_CUSTOMER.format('o.contract_end_date AS s')} LIMIT 1) l",
        "LATERAL unnest(ARRAY[c.contract_end_date]) AS l(s)",
        "LATERAL (VALUES (c.contract_end_date)) AS l(s)",
        # The total is there, but another column is read.
        "LATERAL (SELECT c.contract_end_date AS s, SUM(o.id) AS t FROM sales_orders o) l",
        # The inner l is the plain field; the total to its right shares only the name.
        (
            "LATERAL (SELECT x.s FROM (SELECT c.contract_end_date AS s) x) l, "
            "LATERAL (SELECT SUM(o.id) AS s FROM sales_orders o) x"
        ),
        # Its own table t hides the total named t outside.
        (
            f"{BLANK_TOTAL.removesuffix('l')} t, "
            "LATERAL (SELECT t.contract_end_date AS s FROM customers t) l"
        ),
    ],
)
def test_a_blank_plain_field_read_through_lateral_stays_evidence(source):
    sql = f"SELECT c.name AS 区域, l.s AS 销售额 FROM customers c, {source}"
    assert _status(sql, [("甲", None)]) == "supported"


@pytest.mark.parametrize("read", ["l.n", "l.sum"])
def test_reading_lateral_never_lifts_an_earlier_rejection(read):
    """A blank total found without looking into LATERAL is still rejected."""
    sql = (
        f"SELECT c.name AS 区域, {read} AS 数量, SUM(o.total_amount) AS 销售额 "
        "FROM customers c JOIN sales_orders o ON o.customer_id = c.id, "
        "LATERAL (SELECT COUNT(*) AS n, SUM(t.id) FROM service_tickets t) l GROUP BY 1, 2"
    )
    columns = ("区域", "数量", "销售额")
    assert _status(sql, [("新区", 0, None)], columns=columns) == "invalid_result_shape"


def test_queries_that_reuse_an_outer_name_do_not_loop():
    sql = (
        "SELECT c.name AS 区域, (SELECT a.s FROM (SELECT b.s) a, (SELECT a.s) b) AS 销售额 "
        f"FROM customers c, {BLANK_TOTAL}, LATERAL (SELECT l.s) a, LATERAL (SELECT l.s) b"
    )
    assert _status(sql, [("新区", None)]) == "invalid_result_shape"


# --- #387: totals the SQL leaves PostgreSQL to name or to find ---

BY_CUSTOMER = "SELECT customer_id, {} FROM sales_orders GROUP BY 1"
TOTALS = f"({BY_CUSTOMER.format('SUM(total_amount) AS s')}) l ON l.customer_id = c.id"
CUSTOMER = ("id", "name", "contract_end_date")


@pytest.mark.parametrize(
    "sql",
    [
        # 1. No AS: PostgreSQL calls the column after the function.
        *(
            f"SELECT c.name AS 区域, l.{name} AS 销售额 FROM customers c "
            f"JOIN ({BY_CUSTOMER.format(total)}) l ON l.customer_id = c.id"
            for name, total in [
                ("sum", "SUM(total_amount)"),
                ("sum", "SUM(total_amount)::numeric"),
                ("sum", "SUM(total_amount) FILTER (WHERE id > 1)"),
                ("sum", "(SELECT SUM(t.id) FROM service_tickets t)"),
                ("round", "ROUND(SUM(total_amount), 2)"),
                ("bool_or", "BOOL_OR(id > 1)"),
                ('"case"', "CASE WHEN true THEN MAX(id) END"),
                ('"?column?"', "SUM(total_amount) / 2"),
            ]
        ),
        (
            "SELECT c.name AS 区域, l.sum AS 销售额 FROM customers c, "
            f"LATERAL ({OF_CUSTOMER.format('SUM(o.total_amount)')}) l"
        ),
        # 2. * over a real table: only PostgreSQL knows how many columns that is.
        f"SELECT q.name AS 区域, q.s AS 销售额 FROM (SELECT * FROM customers c JOIN {TOTALS}) q",
        (
            f"WITH q AS (SELECT c.name, l.* FROM customers c JOIN {TOTALS}) "
            "SELECT z.name AS 区域, z.s AS 销售额 FROM (SELECT * FROM q, regions) z"
        ),
        (
            "SELECT q.name AS 区域, q.sum AS 销售额 FROM (SELECT * FROM customers c, "
            f"LATERAL ({OF_CUSTOMER.format('SUM(o.total_amount)')}) l) q"
        ),
        # 3. The total of the LATERAL to the left, without its alias.
        (
            f"SELECT c.name AS 区域, m.r AS 销售额 FROM customers c, {BLANK_TOTAL}, "
            "LATERAL (SELECT ROUND(s, 2) AS r) m"
        ),
        (
            f"SELECT c.name AS 区域, n.k AS 销售额 FROM customers c, {BLANK_TOTAL}, "
            "LATERAL (SELECT 1 AS r UNION ALL SELECT s) m, LATERAL (SELECT r + 1 AS k) n"
        ),
        # 4. A parenthesised JOIN stands before the LATERAL that reads it.
        (
            f"SELECT c.name AS 区域, m.r AS 销售额 FROM (customers c JOIN {BLANK_TOTAL} ON true), "
            "LATERAL (SELECT l.s AS r) m"
        ),
        (
            f"SELECT c.name AS 区域, m.r AS 销售额 FROM ((customers c JOIN {BLANK_TOTAL} ON true) "
            "JOIN regions g ON true) JOIN LATERAL (SELECT s AS r) m ON true"
        ),
    ],
)
def test_a_blank_total_postgres_names_or_finds_is_no_evidence(sql):
    assert _status(sql, [("新区", None)]) == "invalid_result_shape"
    assert _status(sql, [("新区", None), ("华东", 100)]) == "supported"
    assert _status(sql, [("新区", 0)]) == "supported"


@pytest.mark.parametrize(
    ("sql", "columns"),
    [
        (f"SELECT c.*, l.s FROM customers c JOIN {TOTALS}", (*CUSTOMER, "s")),
        (
            f"SELECT * FROM customers c JOIN {TOTALS}",
            (*CUSTOMER, "customer_id", "s"),
        ),
        # sqlglot lists the table first; the result does not.
        (
            f"SELECT * FROM {TOTALS.partition(' ON ')[0]} JOIN customers c ON true",
            ("customer_id", "s", *CUSTOMER),
        ),
        (
            "SELECT * FROM customers c JOIN (SELECT id, SUM(x) FROM t GROUP BY 1) l USING (id)",
            (*CUSTOMER, "sum"),
        ),
    ],
)
def test_a_blank_total_under_a_top_level_star_is_found_by_its_name(sql, columns):
    def status(total, other=None):
        row = tuple(
            total if name in ("s", "sum") else other if name == CUSTOMER[-1] else "甲"
            for name in columns
        )
        return _status(sql, [row], columns=columns)

    assert status(None) == "invalid_result_shape"
    assert status(None, other="2026-01-01") == "invalid_result_shape"
    assert status(0) == "supported"


@pytest.mark.parametrize(
    "source",
    [
        # Another column beside the unnamed total.
        "LATERAL (SELECT lower(o.note) AS v, SUM(o.id) FROM sales_orders o GROUP BY 1) q",
        # Only the customer's own columns, though a total named v stands beside them.
        "(SELECT c.* FROM customers c, (SELECT SUM(id) AS v FROM sales_orders) l) q",
        # Its own table comes before the total outside, for * and for a bare name.
        "(SELECT SUM(id) AS v FROM sales_orders) l, LATERAL (SELECT * FROM regions) q",
        (
            "(SELECT SUM(id) AS s FROM sales_orders) l, "
            "LATERAL (SELECT (SELECT s) AS v FROM regions g, service_tickets t) q"
        ),
        # The nearest s is a plain field.
        (
            "(SELECT SUM(id) AS s FROM sales_orders) l, LATERAL (SELECT (SELECT s) AS v "
            "FROM (SELECT r.name AS s FROM regions r) n) q"
        ),
        # In a UNION, * hides which column stands where.
        (
            "(SELECT * FROM regions UNION ALL SELECT r.name, l.v FROM regions r, "
            "(SELECT SUM(id) AS v FROM sales_orders) l) q"
        ),
    ],
)
def test_a_blank_field_beside_an_unnamed_or_starred_total_stays_evidence(source):
    sql = f"SELECT c.name AS 区域, q.v AS 销售额 FROM customers c, {source}"
    assert _status(sql, [("甲", None)]) == "supported"


@pytest.mark.parametrize(
    ("outputs", "columns", "row"),
    [
        ("c.sum, g.*, l.*", ("sum", "id", "sum"), (7, 3, None)),
        ("g.*, l.*, c.sum", ("id", "sum", "sum"), (3, None, 7)),
        ("l.*, g.*", ("sum", "id", "sum"), (None, 3, 7)),
        ("g.*, l.*", ("id", "sum", "sum"), (3, 7, None)),
    ],
)
def test_a_column_beside_a_star_keeps_its_place(outputs, columns, row):
    """Two columns called sum: only the one from l.* is the blank total."""
    sql = f"SELECT {outputs} FROM customers c, regions g, (SELECT SUM(id) FROM t) l"
    assert _status(sql, [row], columns=columns) == "invalid_result_shape"


def test_a_top_level_star_whose_total_cannot_be_located_stays_evidence():
    """PostgreSQL returns "ceiling", sqlglot prints CEIL: which column is it?"""
    sql = (
        "SELECT * FROM customers c, "
        "(SELECT CEILING(SUM(id)), SUM(total_amount) AS s FROM sales_orders) l"
    )
    row = ("甲", "甲", None, 5, None)
    assert _status(sql, [row], columns=(*CUSTOMER, "ceiling", "s")) == "supported"


def test_a_total_found_last_never_confirms_there_are_no_records():
    sql = (
        "SELECT '华东' AS 区域, SUM(o.total_amount) AS 销售额 FROM sales_orders o WHERE "
        "o.total_amount > (SELECT l.avg FROM (SELECT AVG(total_amount) FROM sales_orders) l)"
    )
    assert _status(sql, [("华东", None)]) == "invalid_result_shape"


# --- #398: PostgreSQL expands * in the order of the text ---

TOTAL = "(SELECT SUM(x) AS s FROM t) l"
TOTAL_BY_G = "(SELECT SUM(x) AS s, g FROM t GROUP BY 2) l"
CTES = (
    "WITH t AS (SELECT 5 AS x, 2 AS g), w AS (SELECT 1 AS id, 'x' AS d), "
    "h AS (SELECT 'x' AS d, 2 AS g), k AS (SELECT 3 AS g) "
)


# The integration suite checks these orders against PostgreSQL itself.
STAR_ORDERS = [
    (f"SELECT * FROM {TOTAL}, w", "s id d"),
    (f"SELECT * FROM w, {TOTAL}", "id d s"),
    (
        f"SELECT * FROM {TOTAL} CROSS JOIN w JOIN {TOTAL_BY_G}2 ON true",
        "s id d s g",
    ),
    ("SELECT * FROM (SELECT SUM(x) AS s FROM t), w", "s id d"),
    ('SELECT * FROM (SELECT SUM(x) FROM t) "L"(s), w', "s id d"),
    (f"SELECT * FROM LATERAL {TOTAL}, w", "s id d"),
    (f"SELECT * FROM ({TOTAL} JOIN w ON true), k", "s id d g"),
    (f"SELECT q.* FROM (SELECT * FROM {TOTAL}, w) q", "s id d"),
    (f"SELECT w.d, *, 1 AS n FROM {TOTAL}, w", "d s id d n"),
    # USING moves the merged columns to the front, the last JOIN's first.
    (f"SELECT * FROM {TOTAL_BY_G} JOIN h USING (g)", "g s d"),
    (f"SELECT * FROM h JOIN {TOTAL_BY_G} USING (g)", "g d s"),
    (f"SELECT * FROM {TOTAL_BY_G} JOIN h USING (g) JOIN w USING (d)", "d g s id"),
]


@pytest.mark.parametrize(("sql", "columns"), STAR_ORDERS)
def test_a_star_over_subqueries_and_ctes_keeps_the_order_of_the_text(sql, columns):
    names = columns.split()

    def status(total, other):
        row = tuple(total if name == "s" else other for name in names)
        return _status(CTES + sql, [row], columns=names)

    assert status(None, "x") == "invalid_result_shape"
    assert status(5, None) == "supported"
    assert status(0, None) == "supported"


@pytest.mark.parametrize(
    ("sql", "columns", "row"),
    [
        # The other s is a plain field: only the place tells them apart.
        (f"{TOTAL}, (VALUES (7)) v(s), w", "s s id d", (None, 7, 1, "x")),
        # USING beside a comma: read as before, by name.
        (f"k k2, {TOTAL_BY_G} JOIN h USING (g)", "g g s d", (1, 2, None, "x")),
        # A real table's columns are unknown here: found by name.
        (f"{TOTAL}, regions r, w", "s code id d", (None, "a", 1, "x")),
        # Even when it has a column of the same name, on either side.
        (f"{TOTAL}, regions r", "s s", (None, 7)),
        (f"regions r, {TOTAL}, w", "s s id d", (7, None, 1, "x")),
    ],
)
def test_a_blank_total_under_a_star_is_still_rejected(sql, columns, row):
    sql = f"{CTES} SELECT * FROM {sql}"
    assert _status(sql, [row], columns=columns.split()) == "invalid_result_shape"


def test_a_star_over_lateral_sees_the_total_inside():
    sql = (
        f"{CTES} SELECT * FROM LATERAL (SELECT SUM(x) FROM t) l(p), "
        "(SELECT SUM(x) AS m FROM t) q, w"
    )
    columns = ("p", "m", "id", "d")
    assert _status(sql, [(5, None, 1, "x")], columns=columns) == "supported"
    assert _status(sql, [(None, None, 1, "x")], columns=columns) != "supported"
