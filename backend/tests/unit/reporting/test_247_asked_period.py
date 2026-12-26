"""#247: the period a user asked about may be repeated in the answer.

Only as a whole, only in the user's own words, and only when a query covered exactly
that period or a cited passage names that month.  It vouches for no other number.
"""

import pytest
from app.modules.analysis.agent_protocol import AgentInput, AgentOutput
from app.modules.reporting.asked_period import queried_period
from app.modules.reporting.numeric_validation import numbers_backed_by, validate_numbers
from app.modules.reporting.reviewer_agent import ReviewerAgent
from app.modules.workflow.orchestration.nodes import reviewer as reviewer_module

COLUMN = "sales_orders.order_date"


def _between(start: str, end: str) -> str:
    return f"order_date >= DATE '{start}' AND order_date < DATE '{end}'"


MARCH = _between("2025-03-01", "2025-04-01")
JULY = _between("2025-07-01", "2025-08-01")
YEAR = _between("2025-01-01", "2026-01-01")


def _sql(where: str, select: str = "SUM(total_amount)", tail: str = "") -> str:
    return f"SELECT {select} FROM sales_orders WHERE {where} {tail}"


def _data(sql: str, value: object = 1200, column: str = "销售额") -> dict:
    return {
        "status": "ready",
        "evidence": [
            {
                "sql": sql,
                "purpose": "查询销售额",
                "columns": [column],
                "rows": [[value]],
                "metric_assessment": {
                    "status": "supported",
                    "reason": "口径一致",
                    "time_column": COLUMN,
                },
            }
        ],
    }


def _cited(*contents: str) -> list[dict]:
    return [{"content": content} for content in contents]


@pytest.mark.parametrize(
    ("asked", "answer", "where"),
    [
        ("华北区2025年3月销售额是多少？", "2025年3月销售额为1200元", MARCH),
        ("华北区 2025 年 3 月销售额", "华北区2025年03月的销售额为1200元", MARCH),
        (
            "2025年3月销售额",
            "关于2025年3月，销售额为1200元",
            f"status = 'a' AND ({MARCH})",
        ),
        (
            "2025年3月销售额",
            "2025年3月销售额为1200元",
            "order_date BETWEEN '2025-03-01' AND '2025-03-31'",
        ),
        (
            "2025年3月1日销售额",
            "2025年3月1日销售额为1200元",
            "order_date = '2025-03-01'",
        ),
        ("2025年销售额是多少？", "2025年全年销售额为1200元", YEAR),
        ("2025年销售额是多少？", "2025年，销售额为1200元", YEAR),
        (
            "2025年第三季度销售额",
            "2025年第三季度销售额为1200元",
            _between("2025-07-01", "2025-10-01"),
        ),
        (
            "2025年上半年销售额",
            "2025年上半年销售额为1200元",
            _between("2025-01-01", "2025-07-01"),
        ),
    ],
)
def test_the_period_asked_and_queried_is_no_business_figure(
    asked: str, answer: str, where: str
) -> None:
    data = _data(_sql(where))
    assert validate_numbers(answer, data)[0] is False  # what #247 reports
    assert validate_numbers(answer, data, asked=asked) == (True, [])


def test_the_month_a_cited_title_names_is_no_business_figure() -> None:
    """The hyphen before the year reads as a minus sign, so 2025 was not found."""
    documents = _cited("库存物流简报-2025-07｜R77 型减速机在8月10日前补货")
    answer = "2025年7月库存简报提到，R77型减速机需在8月10日前补货。"
    asked = "2025年7月库存简报提到哪些型号会缺货？"
    assert validate_numbers(answer, None, knowledge_evidences=documents)[0] is False
    assert validate_numbers(
        answer, None, knowledge_evidences=documents, asked=asked
    ) == (True, [])


_MADE_UP = [
    # figures, counts and shares
    "2025年7月数量为31台",
    "2025年7月数量为2025台",
    "2025年7月共2025笔，数量30台",
    "2025年7月数量30台，库存7台",
    "2025年7月数量30台，下降9%",
    "2025年7月数量30台，占2025%",
    "2025年7月数量30台，目标200万元",
    "2025年7月30万元",
    # another period, or a finer one
    "2024年7月数量30台",
    "2025年8月数量30台",
    "2025年数量30台",
    "2025年第三季度数量30台",
    "2025年7月10日数量30台",
    "合同2025年7月三十日到期，数量30台",
    "合同2025年7月廿日到期，数量30台",
    "合同2025年7月30到期",
    "2025年7月，30日到期",
    "2025年7月、30日到期",
    "2025年7月的30日到期",
    "2025年7月，合同30日到期",
    "2025年7月，合同三十日到期，数量30台",
    # a deadline or a start
    "合同2025年7月到期，数量30台",
    "合同2025年7月期满，数量30台",
    "2025年7月底前完成，数量30台",
    "2025年7月内完成，数量30台",
    "2025年7月起执行，数量30台",
    "2025年7月之前完成，数量30台",
    "2025年7月两周后完成，数量30台",
    "合同有效期至2025年7月，数量30台",
    "整改最迟2025年7月完成，数量30台",
    "到期日期：2025年7月，数量30台",
    "合同于2025年7月签订，数量30台",
    "数量30台，到期：2025年7月。",
    "质保期限：2025年7月，数量30台",
    "到期月份：2025年7月，数量30台",
    "2025年7月合同到期，数量30台",
]


@pytest.mark.parametrize("answer", _MADE_UP)
@pytest.mark.parametrize("source", ["query", "title"])
def test_what_nobody_said_is_still_refused(answer: str, source: str) -> None:
    data = _data(_sql(JULY), 30) if source == "query" else None
    documents = [] if source == "query" else _cited("库存物流简报-2025-07｜数量30台")
    valid, errors = validate_numbers(
        answer,
        data,
        knowledge_evidences=documents,
        asked="2025年7月数量比目标200万元下降了9%，为什么？",
    )
    assert valid is False
    assert errors


@pytest.mark.parametrize(
    "answer",
    [
        "2025年1月销售额为1200",
        "2025年Q三销售额为1200",
        "2025年头三季为1200",
        "2025年元月销售额为1200",
        "2025年春季销售额为1200",
        "2025年国庆销售额为1200",
        "2025年的第一季度销售额为1200",
        "2025年的一月销售额为1200",
        "2025年，一月份销售额为1200",
        "2025年、上半年销售额为1200",
        "2025年的前三个月销售额为1200",
        "2025年，第一个月销售额为1200",
    ],
)
def test_a_whole_year_does_not_vouch_for_a_part_of_it(answer: str) -> None:
    data = _data(_sql(YEAR))
    assert validate_numbers(answer, data, asked="2025年销售额？")[0] is False


_JOINED = (
    "SELECT SUM(o.total_amount) FROM sales_orders o "
    "JOIN customers c ON o.customer_id = c.id{on} WHERE "
    "o.order_date >= DATE '2025-01-01' AND o.order_date < DATE '2026-01-01'{where}"
)

_TICKETS = (
    "SELECT {} FROM sales_orders o JOIN service_tickets t ON t.order_id = o.id WHERE "
    "o.order_date >= DATE '2025-01-01' AND o.order_date < DATE '2026-01-01'"
)
_BRACKETED = (
    "SELECT {} FROM (sales_orders JOIN service_tickets "
    "ON service_tickets.order_id = sales_orders.id) WHERE "
    "sales_orders.order_date >= DATE '2025-01-01' "
    "AND sales_orders.order_date < DATE '2026-01-01'"
)


@pytest.mark.parametrize(
    "sql",
    [
        # a part of the year, more than it, or another one
        _sql(_between("2025-01-01", "2025-02-01")),
        _sql(_between("2025-01-01", "2027-01-01")),
        _sql(_between("2024-01-01", "2025-01-01")),
        _sql("order_date = '2025-01-01'"),
        _sql("order_date >= '2025-01-01'"),
        _sql("order_date <= DATE '2025-01-01'"),
        # negated, alternatives, not a condition on the time column
        _sql(f"NOT ({YEAR})"),
        _sql("order_date NOT BETWEEN '2025-01-01' AND '2025-12-31'"),
        _sql(f"{YEAR} OR status = 'x'"),
        _sql(f"(order_date >= '2024-01-01' OR order_date >= '2025-01-01') AND {YEAR}"),
        _sql(YEAR.replace("order_date", "signed_at")),
        _sql(f"status = 'x' /* {YEAR} */"),
        _sql("status = 'x'", 'SUM(total_amount) AS "2025年"'),
        _sql(f"id NOT IN (SELECT id FROM sales_orders WHERE {YEAR})"),
        _sql(YEAR, tail="UNION SELECT 1 FROM sales_orders"),
        # the whole year, narrowed in another place or another spelling
        _sql(f"{YEAR} AND EXTRACT(MONTH FROM order_date) = 1"),
        _sql(f"{YEAR} AND order_date <> '2025-02-01'"),
        _sql(f"{YEAR} AND ORDER_DATE < '2025-02-01'"),
        _sql(f"{YEAR} AND starts_with(order_date::text, '2025-01')"),
        _sql(YEAR, "SUM(CASE WHEN order_date < '2025-02-01' THEN total_amount END)"),
        _sql(YEAR, "SUM(total_amount) FILTER (WHERE order_date < '2025-02-01')"),
        _sql(YEAR, tail="GROUP BY id HAVING MIN(order_date) < '2025-02-01'"),
        _JOINED.format(on="", where=" AND order_date < '2025-02-01'"),
        _JOINED.format(on="", where=" AND O.order_date < '2025-02-01'"),
        _JOINED.format(on="", where=" AND regexp_like(o.order_date::text, '-01-')"),
        _JOINED.format(on=" AND order_date < '2025-02-01'", where=""),
        (
            "SELECT SUM(a.total_amount) FROM sales_orders a JOIN sales_orders b "
            "ON a.id = b.id WHERE a.order_date >= '2025-01-01' "
            "AND b.order_date < '2026-01-01'"
        ),
        # one month's row of the year, shown with or without its month
        _sql(
            YEAR,
            "EXTRACT(MONTH FROM order_date) AS m, SUM(total_amount)",
            "GROUP BY 1 ORDER BY 2 DESC LIMIT 1",
        ),
        _sql(YEAR, tail="GROUP BY date_trunc('month', order_date) LIMIT 1"),
        _sql(YEAR, tail="GROUP BY id ORDER BY MAX(order_date) LIMIT 1"),
        _sql(YEAR, "*", "LIMIT 1"),
        # the column is there without its name
        _sql(f"{YEAR} AND sales_orders::text LIKE '%2025-01-%'"),
        _JOINED.format(on="", where=" AND o::text LIKE '%2025-01-%'"),
        _JOINED.replace("c ON o.customer_id = c.id{on}", "c USING (order_date)").format(
            where=""
        ),
        _JOINED.replace("JOIN customers c ON o.customer_id = c.id{on}", "{on}")
        .replace("sales_orders o", "sales_orders o NATURAL JOIN purchase_orders p")
        .format(on="", where=""),
        # figures of a table whose own dates are not limited
        _TICKETS.format("COUNT(DISTINCT o.id), COUNT(DISTINCT t.id)"),
        _TICKETS.format("COUNT(DISTINCT o.id), COUNT(DISTINCT T.id)"),
        _TICKETS.format("COUNT(DISTINCT o.id), SUM(hours)"),
        _TICKETS.format("COUNT(DISTINCT o.id), COUNT(*)"),
        _TICKETS.format("COUNT(DISTINCT o.id), COUNT(1)"),
        _TICKETS.format("o.id, t.hours"),
        _TICKETS.format("o.id, t.*"),
        _BRACKETED.format("COUNT(DISTINCT service_tickets.id)"),
        _BRACKETED.format("SUM(sales_orders.total_amount), COUNT(*)"),
        _sql(YEAR, "SUM(g)").replace(
            "sales_orders", "sales_orders, generate_series(1, 3) g"
        ),
        "not sql (",
    ],
)
def test_a_query_of_another_period_does_not_vouch(sql: str) -> None:
    assert (
        validate_numbers(
            "2025年销售额为1200元", _data(sql), asked="2025年销售额是多少？"
        )[0]
        is False
    )


@pytest.mark.parametrize(
    "sql",
    [
        _JOINED.format(on="", where=" AND c.id < 9"),
        # a table on the way, whose figures are not shown
        _TICKETS.format("SUM(o.total_amount)"),
        # a customer's name has no date; an item's date is its order's
        _JOINED.format(on="", where=" GROUP BY c.name").replace(
            "SELECT ", "SELECT c.name, "
        ),
        _JOINED.format(on="", where="")
        .replace(
            "JOIN customers c ON o.customer_id = c.id",
            "JOIN sales_order_items i ON i.order_id = o.id",
        )
        .replace("o.total_amount", "i.line_amount"),
        _sql(YEAR, "COUNT(*)"),
    ],
)
def test_a_plain_query_is_read(sql: str) -> None:
    period = queried_period(sql, COLUMN)
    assert period is not None
    assert [day.isoformat() for day in period] == ["2025-01-01", "2025-12-31"]


def test_no_time_column_no_period() -> None:
    assert queried_period(_sql(YEAR), None) is None


@pytest.mark.parametrize(
    ("answer", "content"),
    [
        ("华东区2025年销售额为1200万元", "华东区2024年销售额为1200万元"),
        ("华东区2025年销售额为1200万元", "华东区销售额为1200万元"),
        ("2025年7月共受理工单2025张", "客服月度分析-2025-07｜工单处理"),
        ("2025年7月共受理7张", "客服月度分析-2025-07｜工单处理"),
        ("2025年7月利润为2050元", "利润-2050-30元"),
        ("2025年7月共30台", "盘点-2025-07-31｜30台"),
    ],
)
def test_a_document_vouches_only_for_the_month_it_names(
    answer: str, content: str
) -> None:
    asked = "华东区2025年或2025年7月的情况？"
    assert not validate_numbers(
        answer, None, knowledge_evidences=_cited(content), asked=asked
    )[0]


def test_known_limit_a_number_found_anywhere_still_counts() -> None:
    """Not new: the check asks whether a number has a source, not what it is about."""
    documents = _cited("库存物流简报-2025-07｜数量30台")
    for asked, answer in (
        ("", "库存30件"),
        ("2025年7月库存？", "2025年7月库存30件"),
    ):
        assert validate_numbers(
            answer, None, knowledge_evidences=documents, asked=asked
        )[0]


def test_the_other_number_checks_do_not_change() -> None:
    assert not numbers_backed_by("工单2025张", ["客服月度分析-2025-05"])
    assert not numbers_backed_by("利润2050元", ["利润-2050-30元"])


def _review(**context: object) -> AgentOutput:
    return ReviewerAgent().run(
        AgentInput(
            question="华北区2025年3月的销售额是多少？",
            user_id=1,
            context={
                "plan": {"route": "hybrid"},
                "data_result": _data(_sql(MARCH)),
                # #281: a column name no longer brings a period into the answer.
                "knowledge_result": {
                    "status": "ready",
                    "answer": "2025年3月销售额受促销影响 [引用:7]",
                    "evidences": [
                        {"chunk_id": 7, "document_id": 1, "content": "销售额受促销影响"}
                    ],
                },
                **context,
            },
        )
    )


def test_only_the_users_own_words_count_not_the_planners() -> None:
    """The question the reviewer works with was rewritten by a model."""
    published = _review(asked_question="华北区2025年3月销售额是多少？")
    assert published.evidence[0]["answer_validation"]["numbers_valid"] is True
    assert "2025年3月" in (published.answer or "")
    for context in ({}, {"asked_question": "华北区上月销售额是多少？"}):
        refused = _review(**context)
        assert refused.evidence[0]["answer_validation"]["numbers_valid"] is False
        assert "2025年3月" not in (refused.answer or "")


def test_the_node_hands_over_what_the_user_typed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[AgentInput] = []

    class Recorder:
        def run(self, input: AgentInput) -> AgentOutput:
            seen.append(input)
            return AgentOutput(success=False, error_code="stop")

    monkeypatch.setattr(reviewer_module, "ReviewerAgent", Recorder)
    reviewer_module._reviewer_node(
        {
            "question": "上月销售额是多少？",
            "user_id": 1,
            "plan": {"resolved_question": "2025年3月销售额是多少？"},
        }
    )
    assert seen[0].question == "2025年3月销售额是多少？"
    assert seen[0].context["asked_question"] == "上月销售额是多少？"
