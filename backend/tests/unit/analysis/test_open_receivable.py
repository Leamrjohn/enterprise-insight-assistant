"""应收未收余额: one formula, each invoice counted once, no silent missing period."""

import json

import pytest
from app.modules.analysis.catalog.schema_selection import select_tables
from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
from app.modules.analysis.data.query_contract import QueryContract
from app.modules.analysis.data.sql_candidate import SQLCandidate
from app.modules.analysis.data.sql_generation import (
    SQLGenerationService,
    metric_contract_lines,
)
from app.modules.analysis.metrics.metric_catalog import METRIC_DEFINITIONS
from app.modules.analysis.metrics.metric_validation import assess_metric_query
from app.modules.analysis.planner.facts import asks_all_time
from app.modules.reporting.semantic_review_service import SemanticReviewService
from app.modules.workflow.orchestration.nodes.data import _asks_all_time
from app.tool_service.lookups import metric_lookup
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

PAID_BEFORE_2026 = (
    "SELECT 1 FROM payments q "
    "WHERE q.invoice_id = i.id AND q.payment_date < '2026-01-01'"
)
_COLUMNS: dict[str, set[str]] = {}
for _definition in METRIC_DEFINITIONS.values():
    for _column in _definition.source_columns:
        _COLUMNS.setdefault(_column.split(".")[0], set()).add(_column.split(".")[1])
FULL_CATALOG = SnapshotCatalog(
    tables={table: frozenset(names) for table, names in _COLUMNS.items()},
    joins=frozenset(),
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


# A named period still needs both ends; "up to a day" would subtract later payments.
@pytest.mark.parametrize(
    ("condition", "expected"),
    [
        (
            "i.invoice_date >= '2025-07-01' AND i.invoice_date < '2025-08-01'",
            "supported",
        ),
        ("to_char(i.invoice_date, 'YYYY-MM') = '2025-07'", "supported"),
        ("i.invoice_date >= '2025-07-01'", "supported"),
        ("i.invoice_date <= '2025-12-31'", "insufficient"),
        ("'2025-12-31' >= i.invoice_date", "insufficient"),
        ("invoice_date < '2026-01-01'", "insufficient"),
        ("NOT (i.invoice_date > '2025-12-31')", "insufficient"),
        (
            "(i.invoice_date >= '2025-01-01' OR i.invoice_date < '2026-01-01')",
            "insufficient",
        ),
        (
            "i.id IN (SELECT id FROM invoices WHERE invoice_date < '2026-01-01')",
            "insufficient",
        ),
        ("i.due_date < '2026-01-01'", "insufficient"),
        ("due_date < '2026-01-01'", "insufficient"),
        ("\"due_date\" < '2026-01-01'", "insufficient"),
        (f"EXISTS ({PAID_BEFORE_2026})", "insufficient"),
    ],
)
def test_an_overdue_or_past_balance_is_refused(condition, expected):
    assert _status(f"SELECT SUM({BALANCE}) AS b{FROM} AND {condition}") == expected


@pytest.mark.parametrize(
    "sql",
    [
        f"SELECT SUM(CASE WHEN i.invoice_date <= '2025-12-31' THEN {BALANCE} END) AS b{FROM}",
        f"SELECT SUM({BALANCE}) FILTER (WHERE i.invoice_date <= '2025-12-31') AS b{FROM}",
        f"SELECT SUM({BALANCE}) AS b"
        + FROM.replace(
            "i.order_id = o.id", "i.order_id = o.id AND i.invoice_date < '2026-01-01'"
        ),
    ],
)
def test_a_past_balance_is_refused_wherever_the_date_is_written(sql):
    assert _status(sql) == "insufficient"


@pytest.mark.parametrize(
    ("question", "listed"),
    [
        ("客户CUST-0009目前的应收未收余额是多少？", True),
        ("2025年7月开票的未收余额是多少？", True),
        ("逾期未回款金额最高的客户", False),
        ("截至2025年底的应收余额", False),
        ("按账龄看未收余额", False),
        ("回款情况整体怎么样，有没有需要重点关注的？", False),
        ("2025年7月各区域销售额", False),
    ],
)
def test_the_metric_is_listed_only_for_a_current_balance(question, listed):
    for brief in (True, False):
        every = metric_contract_lines(None, brief=brief)
        lines = metric_contract_lines(None, brief=brief, question=question)
        # Last, so every other question keeps the same prompt prefix.
        assert "open_receivable/v1" in every[-1]
        without_listed_for = [
            line for line in every if "purchase_order_item_amount/v1" not in line
        ]
        assert lines == (without_listed_for if listed else without_listed_for[:-1])


class _Stop(Exception):
    pass


class _Capture:
    """Keeps what the first model call was sent, then stops."""

    def chat(self, **kwargs):
        self.sent = json.dumps(kwargs, ensure_ascii=False, default=str)
        raise _Stop

    chat_messages = chat


@pytest.mark.parametrize("question", ["目前的未收余额", "逾期未收余额", "各区域销售额"])
@pytest.mark.parametrize("where", ["sql", "sql_repair", "plan", "followup", "review"])
def test_every_step_that_sees_the_question_lists_it_the_same_way(where, question):
    gateway = _Capture()
    plan = {"action": "analyze", "route": "data_only", "reason": "查数"}
    reviewer = SemanticReviewService(gateway=gateway)
    with pytest.raises(_Stop):
        if where == "sql":
            SQLGenerationService(gateway, catalog=FULL_CATALOG).generate(question)
        elif where == "sql_repair":
            SQLGenerationService(gateway, catalog=FULL_CATALOG).generate(
                question, repair_reason="invalid_json"
            )
        elif where == "plan":
            reviewer.review_plan(question=question, proposed_plan=plan, catalog=None)
        elif where == "followup":
            reviewer.review_plan(
                question="那华南区呢？",
                proposed_plan={**plan, "resolved_question": question},
                catalog=None,
            )
        else:
            reviewer.review_sql(
                question=question,
                plan=plan,
                candidate=SQLCandidate(sql="SELECT 1", purpose="x"),
                catalog=None,
            )
    assert ("open_receivable/v1" in gateway.sent) is (question == "目前的未收余额")


def test_lookup_returns_the_metric_by_name_but_not_in_the_full_list():
    run = metric_lookup(None, FULL_CATALOG)
    listed = [metric["reference"] for metric in run({"name": None})["metrics"]]
    assert "open_receivable/v1" not in listed
    assert len(listed) == len(METRIC_DEFINITIONS) - 1
    (named,) = run({"name": "open_receivable/v1"})["metrics"]
    assert "不能用于逾期余额" in named["status_scope"]
