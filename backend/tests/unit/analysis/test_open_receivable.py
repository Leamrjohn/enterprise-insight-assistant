"""应收未收余额: one formula, each invoice counted once, no silent missing period."""

import pytest
from app.modules.analysis.catalog.schema_selection import select_tables
from app.modules.analysis.data.query_contract import QueryContract
from app.modules.analysis.metrics.metric_validation import assess_metric_query
from app.modules.analysis.planner.facts import asks_all_time
from app.modules.workflow.orchestration.nodes.data import _asks_all_time
from tests.unit.analysis.test_metric_validation import DEMO_CATALOG

BALANCE = (
    "i.invoice_amount - COALESCE((SELECT SUM(p.amount) FROM payments p "
    "WHERE p.invoice_id = i.id), 0)"
)
UNALIASED = (
    "invoices.invoice_amount - COALESCE((SELECT SUM(payments.amount) "
    "FROM payments WHERE payments.invoice_id = invoices.id), 0)"
)
FROM = (
    " FROM invoices i JOIN sales_orders o ON i.order_id = o.id"
    " JOIN customers c ON o.customer_id = c.id WHERE c.customer_code = 'CUST-0009'"
)


def _status(sql: str, *, all_time: bool = True, ref: str = "open_receivable/v1") -> str:
    contract = QueryContract(
        required_concepts=["余额"],
        expected_columns=["余额"],
        result_kind="aggregate",
        metric_definition_ref=ref,
        time_scope_column="invoices.invoice_date",
    )
    return assess_metric_query(
        sql, contract, catalog=DEMO_CATALOG, all_time=all_time
    ).status


@pytest.mark.parametrize(
    "sql",
    [
        f"SELECT SUM({BALANCE}) AS b{FROM}",
        f"SELECT SUM({BALANCE.replace('p.invoice_id = i.id', 'i.id = p.invoice_id')}) AS b{FROM}",
        f"SELECT c.name, ROUND(SUM({BALANCE}), 2) AS b{FROM} GROUP BY c.name",
        f"SELECT COUNT(i.id) AS n, SUM(i.invoice_amount) AS a, SUM({BALANCE}) AS b{FROM}",
        f"SELECT SUM({UNALIASED}) AS b FROM invoices",
    ],
)
def test_the_registered_formula_is_supported_in_its_equivalent_spellings(sql):
    assert _status(sql) == "supported"


@pytest.mark.parametrize(
    ("written", "instead"),
    [
        (" WHERE p.invoice_id = i.id", ""),  # every payment, off every invoice
        ("p.invoice_id = i.id", "p.id = i.id"),
        ("p.invoice_id = i.id", "p.invoice_id = p.id"),
        ("= i.id", "= i.id AND p.amount > 100"),
        ("payments p", "payments p JOIN invoices z ON z.id = p.invoice_id"),
        ("SUM(p.amount)", "MAX(p.amount)"),
        (" - ", " + "),
    ],
)
def test_a_changed_formula_is_refused(written, instead):
    assert written in BALANCE
    formula = BALANCE.replace(written, instead, 1)
    assert _status(f"SELECT SUM({formula}) AS b{FROM}") == "insufficient"


@pytest.mark.parametrize(
    "sql",
    [
        f"SELECT SUM({BALANCE}) * 2 AS b{FROM}",
        f"SELECT SUM(i.invoice_amount) AS b{FROM}",
        # The same payments joined again repeat an invoice paid twice.
        f"SELECT SUM({BALANCE}) AS b FROM invoices i JOIN payments q ON q.invoice_id = i.id",
        # Only the formula's own payment total is exempt, not another one beside it.
        f"SELECT SUM({BALANCE}) AS b, (SELECT SUM(p.amount) * 2 FROM payments p) AS x{FROM}",
    ],
)
def test_the_formula_does_not_cover_a_wrong_number_around_it(sql):
    assert _status(sql) == "insufficient"


def test_two_metrics_on_the_same_invoices_pass_together():
    sql = f"SELECT SUM(i.invoice_amount) AS a, SUM({BALANCE}) AS b{FROM}"
    assert _status(sql, ref="invoice_amount/v1,open_receivable/v1") == "supported"


def test_a_missing_date_passes_only_when_the_question_names_no_period():
    sql = f"SELECT SUM({BALANCE}) AS b{FROM}"
    assert _status(sql, all_time=False) == "insufficient"


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("客户CUST-0009目前的应收未收余额是多少？", True),
        ("所有发票的未回款余额合计是多少？", True),
        ("现在还有多少欠款？", True),
        ("2025年7月开票的未收余额是多少？", False),
        ("上个月的未收余额", False),
        ("截至目前的欠款", False),
        ("目前的销售额是多少？", False),
        ("应收风险提示有哪些？", False),
        ("未收货的采购订单有多少？", False),
    ],
)
def test_a_balance_covers_all_invoices_unless_a_period_is_named(question, expected):
    assert asks_all_time(question) is expected
    plan = {"resolved_question": question, "evaluation_scope": {"period": None}}
    assert _asks_all_time({"question": question, "plan": plan}) is expected


def test_questions_about_what_is_owed_show_both_tables():
    for question in ("客户的应收未收余额", "谁还有欠款", "未结清的有多少"):
        assert {"invoices", "payments"} <= select_tables(DEMO_CATALOG, [question])
