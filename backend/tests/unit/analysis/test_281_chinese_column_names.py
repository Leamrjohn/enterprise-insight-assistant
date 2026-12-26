"""#281: a Chinese column name is the model's wording; its numbers and verdicts are no fact."""

import pytest
from app.modules.analysis.metrics.facts import (
    _METRIC_SYNONYMS,
    GENERAL_COLUMN_NAMES,
    build_confirmed_facts,
    build_data_evidence,
    column_labels,
)
from app.modules.analysis.metrics.metric_catalog import METRIC_DEFINITIONS
from app.modules.reporting.composer import compose_report
from app.modules.reporting.numeric_validation import validate_numbers
from app.modules.reporting.placeholders import PLACEHOLDER, fact_figures

FIRST = "第一列（列名未登记）"
# Names models wrote in the recorded runs, and common ones beside them.
KEPT = [
    "销售额",
    "区域",
    "月份",
    "客诉数量",
    "客户名称",
    "毛利",
    "已交付订单数",
    "销售代表",
    "订单笔数",
    "逾期未回款金额",
    "品类",
    "费用金额",
    "成本中心",
    "有销售额月份数",
    "环比下降月份数",
    "起始月份",
    "结束月份",
    "客户",
    "严重度",
    "收入目标",
    "供应商",
    "客户等级",
    "退款金额",
    "明细销售额",
    "费用类别",
    "差旅费用",
    "变化额",
    "所属区域",
    "环比变化率(%)",
    "产品名称",
    "收入目标合计",
    "无已交付订单的华北区客户数",
    "应收未收余额",
    "大区",
    "已开票销售额",
    "仓库",
    "含明细已交付订单数",
    "高严重度客诉",
    "毛利率",
    "战略客户销售额",
    "行业",
    "下半年目标",
    "大单数",
    "平均解决天数",
    "最早回款日期",
    "退款占销售额比例(%)",
    "客户状态",
    "合同到期日",
    "最近下单日期",
    "记录编号",
    "公司标识",
    "销售代表姓名",
    "费用合计",
    "负责人",
    "差额",
    "环比变动百分比",
    "客户ID",
    "环比变化",
    "订单号",
    "排名",
    "均值",
    "小计",
    "占比（%）",
    "销售额（万元）",
    "变化（百分点）",
    "平均每客户订单",
    "是否逾期",
    "半成品数量",
    "退货原因",
    "年/月",
]
REPLACED = [
    "2024年7月销售额",
    "10月销售额",
    "西部Q1销售额",
    "７月销售额",
    "②销售额",
    "价格上涨导致销量下滑",
    "因促销增长的销售额",
    "华东销售额下降",
    "经营状况恶化",
    "销售额最高",
    "客诉集中在华东地区",
    "华东是最大区域",
    "占比超三成",
    "大客户流失严重",
    "亏损来自华东客户",
    "销量下滑，原因",
    "涨价影响了销售额",
]


def _data(columns, row, *, where=None, time_column="sales_orders.order_date") -> dict:
    evidence: dict = {"columns": columns, "rows": [row]}
    if where:
        start, end = where
        evidence["sql"] = (
            "SELECT SUM(total_amount) FROM sales_orders "
            f"WHERE order_date >= DATE '{start}' AND order_date < DATE '{end}'"
        )
        evidence["metric_assessment"] = {
            "status": "supported",
            "reason": "ok",
            "time_column": time_column,
        }
    return {"status": "ready", "evidence": [evidence]}


def _facts(data_result: dict) -> list[str]:
    facts = build_confirmed_facts(build_data_evidence(data_result))
    return [fact.statement for fact in facts]


@pytest.mark.parametrize(
    "name",
    [
        *KEPT,
        *GENERAL_COLUMN_NAMES.values(),
        *_METRIC_SYNONYMS.values(),
        *(metric.display_name for metric in METRIC_DEFINITIONS.values()),
    ],
)
def test_a_name_that_only_says_what_the_column_holds_is_kept(name) -> None:
    assert column_labels([name], None) == [name]


@pytest.mark.parametrize("name", REPLACED)
def test_a_name_with_a_number_or_a_verdict_is_replaced_in_facts_only(name) -> None:
    assert column_labels([name], None) == [FIRST]
    assert column_labels([name], None, in_fact=False) == [name]


def test_months_in_column_names_no_longer_refuse_the_answer() -> None:
    columns = ["区域", "2024年7月销售额", "2024年8月销售额（万元）"]
    data_result = _data(columns, ["华东", 100, 120], where=("2024-07-01", "2024-09-01"))

    report = compose_report(
        data_result=data_result, knowledge_result={}, route="data_only"
    )

    [fact] = report.confirmed_facts
    assert fact.statement == (
        "已授权经营数据：区域为华东，第二列（列名未登记）为100，"
        "第三列（万元）（列名未登记）为120。"
    )
    assert validate_numbers(fact.statement, data_result) == (True, [])
    # The number check itself is as strict as before, and the table keeps the names.
    assert not validate_numbers("2024年7月销售额为100", data_result)[0]
    assert report.data_evidence[0].columns == columns


@pytest.mark.parametrize(
    ("where", "label"),
    [
        (("2025-01-01", "2026-01-01"), "期间退款金额"),
        (("2024-01-01", "2025-01-01"), FIRST),  # another year than the name says
        (("2025-01-01", "2025-07-01"), FIRST),
        (None, FIRST),  # no metric assessment at all
    ],
)
def test_a_period_is_reworded_only_when_this_query_covers_it(where, label) -> None:
    data_result = _data(["2025年退款金额"], [1000], where=where)
    # A second result covers 2025; it says nothing about the first.
    other = _data(["销售额"], [5], where=("2025-01-01", "2026-01-01"))
    data_result["evidence"] += other["evidence"]

    fact = _facts(data_result)[0]

    assert fact == f"已授权经营数据：{label}为1000。"
    assert validate_numbers(fact, data_result) == (True, [])


def test_computed_sentences_and_placeholders_use_the_same_labels() -> None:
    data_result = {
        "status": "ready",
        "evidence": [
            {
                "sql": "SELECT region, SUM(amount) FROM t GROUP BY region",
                "columns": ["区域", "7月销售额（万元）"],
                "rows": [["华东", 30], ["华北", 10]],
            }
        ],
    }
    statements = _facts(data_result)
    figures = fact_figures(data_result)

    assert "所列各项中，第二列（万元）（列名未登记）最高的是华东（30）" in statements[2]
    assert not any("7月" in statement for statement in statements)
    assert [
        PLACEHOLDER.sub("", figures.shown[f"fact-{number}"]) for number in (1, 2)
    ] == statements[:2]
    assert "第二列" not in "".join(figures.texts["derived-1"])
