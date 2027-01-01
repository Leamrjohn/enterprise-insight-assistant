"""The template answer states unit, grouping and the conditions the SQL really had."""

import pytest
from app.modules.reporting.numeric_validation import validate_numbers
from app.modules.reporting.reviewer_agent import (
    _format_data_result,
    _validate_final_answer,
)

_SQL = (
    "SELECT SUM(o.total_amount) AS total_sales FROM sales_orders o "
    "JOIN customers c ON o.customer_id = c.id WHERE c.region_code = 'EAST' "
    "AND o.status = 'delivered' AND o.order_date >= '2025-08-01' "
    "AND o.order_date < '2025-09-01'"
)


def _data(sql=_SQL, columns=("total_sales",), rows=(("1847604.72",),), **assessment):
    return {
        "status": "ready",
        "evidence": [
            {
                "sql": sql,
                "columns": list(columns),
                "rows": [list(row) for row in rows],
                "metric_assessment": {
                    "status": "supported",
                    "reason": "ok",
                    "metric_definition_ref": "revenue/v1",
                    "unit": "CNY",
                    "time_column": "sales_orders.order_date",
                    **assessment,
                },
            }
        ],
    }


def _valid(answer, data):
    valid, checks = _validate_final_answer(
        answer=answer,
        question="2025 年 8 月华东区已交付订单的收入是多少？",
        asked="",
        user_id=7,
        data_result=data,
        knowledge_evidences=[],
        citation_validator=None,
    )
    return valid, checks["number_errors"]


def test_amount_has_unit_grouping_conditions_and_caliber():
    data = _data()
    answer = _format_data_result(data)
    assert answer == (
        "数据查询（已授权经营数据）：销售额为1,847,604.72元\n"
        "查询条件：时间 2025年8月1日至2025年8月31日；地区 华东；订单状态 已交付。\n"
        "口径说明：“收入”和“销售额”在系统里是同一指标；月份按下单日期算。"
    )
    assert _valid(answer, data) == (True, [])


def test_a_wrong_amount_with_commas_is_still_refused():
    data = _data()
    answer = _format_data_result(data).replace("1,847,604.72", "1,847,605.72")
    assert not _valid(answer, data)[0]
    assert not validate_numbers("销售额为1,947,604.72元。", data)[0]


@pytest.mark.parametrize(
    ("value", "shown"),
    [("12345678901234567.89", "12,345,678,901,234,567.89"), ("-1500.50", "-1,500.50")],
)
def test_no_digit_changes(value, shown):
    data = _data(rows=((value,),))
    answer = _format_data_result(data)
    assert f"销售额为{shown}元" in answer
    assert _valid(answer, data) == (True, [])


def test_a_count_gets_no_money_unit():
    data = _data(
        sql="SELECT COUNT(id) AS n FROM sales_orders WHERE status = 'delivered'",
        columns=("n",),
        rows=((1234,),),
        metric_definition_ref="delivered_order_count/v1",
        unit="count",
    )
    answer = _format_data_result(data)
    assert "为1,234\n" in answer
    assert "元" not in answer
    assert "收入" not in answer


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT SUM(total_amount) / 10000 AS x FROM sales_orders",
        "SELECT SUM(total_amount) / SUM(subtotal) AS x FROM sales_orders",
        "SELECT COUNT(total_amount) AS x FROM sales_orders",
        "SELECT MAX(total_amount) AS x FROM sales_orders",
    ],
)
def test_anything_but_the_metric_itself_gets_no_unit(sql):
    assert "元" not in _format_data_result(_data(sql=sql, columns=("x",)))


def test_an_unregistered_result_gets_no_unit_or_caliber():
    answer = _format_data_result(
        _data(status="unregistered", metric_definition_ref=None, unit=None)
    )
    assert "元" not in answer
    assert "口径说明" not in answer


def test_several_rows_and_an_empty_value():
    data = _data(
        sql=(
            "SELECT c.region_code AS region, SUM(o.total_amount) AS revenue "
            "FROM sales_orders o JOIN customers c ON o.customer_id = c.id "
            "WHERE o.status = 'delivered' GROUP BY 1"
        ),
        columns=("region", "revenue"),
        rows=(("EAST", "2000.00"), ("NORTH", None)),
    )
    answer = _format_data_result(data)
    assert "区域为EAST，销售额为2,000.00元；区域为NORTH，销售额未返回" in answer
    assert "地区 " not in answer
    assert "月份按下单日期算" not in answer
    assert _valid(answer, data) == (True, [])
    assert "未返回可展示的记录" in _format_data_result(_data(rows=()))


@pytest.mark.parametrize(
    "where",
    [
        "c.region_code = 'EAST' OR c.region_code = 'NORTH'",
        "c.region_code <> 'EAST'",
        "c.region_code IN ('EAST', 'NORTH')",
    ],
)
def test_a_condition_that_cannot_be_read_is_not_named(where):
    sql = (
        "SELECT SUM(o.total_amount) AS revenue FROM sales_orders o "
        "JOIN customers c ON o.customer_id = c.id "
        f"WHERE o.status = 'delivered' AND ({where})"
    )
    answer = _format_data_result(_data(sql=sql, columns=("revenue",)))
    assert "地区" not in answer and "时间" not in answer
    assert "订单状态 已交付；另有其他筛选条件" in answer


def test_a_left_join_condition_is_not_claimed():
    sql = (
        "SELECT SUM(o.total_amount) AS revenue FROM sales_orders o "
        "LEFT JOIN customers c ON o.customer_id = c.id AND c.region_code = 'EAST' "
        "WHERE o.status = 'delivered'"
    )
    answer = _format_data_result(_data(sql=sql, columns=("revenue",)))
    assert "查询条件：有其他筛选条件，见数据证据。" in answer
    assert "地区" not in answer


_AUGUST = (
    "o.status = 'delivered' AND o.order_date >= '2025-08-01' "
    "AND o.order_date < '2025-09-01'"
)
# A CASE column also hides the period, so only what follows it is asserted.
_NAMED = "订单状态 已交付；另有其他筛选条件"


@pytest.mark.parametrize(
    ("column", "where", "tail"),
    [
        ("SUM(o.total_amount) FILTER (WHERE c.region_code = 'EAST')", "", ""),
        ("SUM(CASE WHEN c.region_code = 'EAST' THEN o.total_amount END)", "", ""),
        ("SUM(o.total_amount)", " AND o.total_amount = o.subtotal", ""),
        ("SUM(o.total_amount)", " AND o.total_amount = c.id", ""),
        ("SUM(o.total_amount)", "", " GROUP BY c.id ORDER BY 1 OFFSET 3"),
        (
            "SUM(o.total_amount)",
            " AND c.region_code = 'EAST' AND c.region_code = 'NORTH'",
            "",
        ),
    ],
)
def test_a_filter_that_cannot_be_named_is_flagged(column, where, tail):
    sql = (
        f"SELECT {column} AS revenue FROM sales_orders o "
        f"JOIN customers c ON o.customer_id = c.id WHERE {_AUGUST}{where}{tail}"
    )
    answer = _format_data_result(_data(sql=sql, columns=("revenue",)))
    assert _NAMED in answer
    assert "地区" not in answer
    assert _valid(answer, _data(sql=sql, columns=("revenue",))) == (True, [])


def test_a_query_with_nothing_readable_still_says_it_was_filtered():
    sql = (
        "SELECT SUM(total_amount) AS revenue FROM sales_orders "
        "WHERE customer_id IN (SELECT id FROM customers)"
    )
    answer = _format_data_result(_data(sql=sql, columns=("revenue",)))
    assert "查询条件：有其他筛选条件，见数据证据。" in answer
