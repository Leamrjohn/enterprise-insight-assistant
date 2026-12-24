"""W2-4: figures filled in by code, every other number copied with its unit."""

import json

import pytest
from app.modules.reporting.composer import compose_report
from app.modules.reporting.inference import InferenceDraft, attach_inferences
from app.modules.reporting.numeric_validation import numbers_backed_by
from app.modules.reporting.placeholders import (
    LIST_MARK,
    PLACEHOLDER,
    check_text,
    fact_figures,
    quoted,
    read_quantities,
)

VALUES = {"fact-1.1": "500000", "fact-1.2": "35%"}
DATA = {
    "status": "ready",
    "evidence": [
        {
            "purpose": "x",
            "sql": "SELECT 1",
            "columns": ["2024年销售额", "growth_rate", "占比（%）", "month", "客户"],
            "rows": [
                [1280000, "1.2", 35, "2025-03", "CUST-0280"],
                [5, "0.8", None, "2025-04", "甲"],
            ],
            "metric_assessment": None,
        }
    ],
}


def _backed(answer, content, quote=None):
    return not check_text(answer, {}, quoted(content, [quote or content]))[1]


@pytest.mark.parametrize(
    "answer, content, quote",
    [
        # S1: a quote may not cut a number out of a longer one.
        ("合同额28万元", "合同额128万元", "28万元"),
        ("增长3.2%", "同比-3.2%", "3.2%"),
        ("补贴5千元", "规模5千人", "5千"),
        # units
        ("补贴5千元", "规模5千人", None),
        ("五千元", "上限5000人", None),
        ("约占5成", "5月上线", None),
        ("质保期5个月", "5月上线", None),
        ("订单在5月", "订单 5", None),
        ("30小时内退货", "30天内退货", None),
        ("一个月内退货", "三个月内退货", None),
        ("共3项", "第3项", None),
        ("提高5个百分点", "提高5%", None),
        ("送5束花", "送5枝花", None),
        ("满5三个月内退", "满5三天内退", None),
        ("须提前一个月通知", "须提前三个月通知", None),
        ("收货后一周内", "收货后两周内", None),
        ("签收后一年内", "签收后三年内", None),
        ("降价后一折", "降价后五折", None),
        ("签订合同一周内付款", "签订合同两周内付款", None),
        ("合同一年有效", "合同三年有效", None),
        ("保修责任一年", "保修责任两年", None),
        ("担任一年以上", "担任三年以上", None),
        ("每一年审一次", "每三年审一次", None),
        ("共3条", "见第 3 条", None),
        ("亏损5个亿元", "亏损5亿人", None),
        ("下降−5%", "变动5%", None),
        # amounts without an exact value
        ("损失千万元", "损失百万元", None),
        ("近百万元", "近十万元", None),
        ("占比三成五", "占比三成", None),
        ("几十家客户", "很多客户", None),
        ("100多家", "100家", None),
        ("两年半", "2年", None),
        ("3个多月", "3个月", None),
        ("三分之一", "三分之二", None),
        ("约三成", "约四成", None),
        ("翻番", "增长", None),
        ("100,000,00", "100,000", None),
        ("第3.2条", "第3.2.1条", None),
        ("CUST-0281", "CUST-0280", None),
        ("2024/25", "2024年", None),
    ],
)
def test_a_number_the_quote_does_not_state_is_refused(answer, content, quote):
    assert not _backed(answer, content, quote)


@pytest.mark.parametrize(
    "answer, content",
    [
        ("约三成客户", "占30%"),
        ("第3条", "见第 3 条"),
        ("同一天办理", "须在同一天办理"),
        ("亏损5个亿", "亏损5亿"),
        ("损失千万元", "损失千万元"),
        ("一点五亿元", "1.5亿元"),
        ("①提交申请；②主管审批，占地100m²", "①提交申请；②主管审批，占地100m²"),
        ("五千元", "上限5000元"),
        ("一亿二千万元", "1.2亿元"),
        ("二〇二五年", "2025年"),
        ("2025年3月", "2025-03"),
        ("百分之五", "5%"),
        ("共3家", "3个客户"),
        ("三个工作日内", "3 个工作日"),
        ("500万元", "预算500万元，"),
        ("2025年", "年份 | 2025 |"),
        ("上限5千", "上限5千元"),
        ("见第3.2.1条", "依据第3.2.1条"),
        ("三分之一", "约三分之一"),
        ("CUST-0280下单", "客户CUST-0280"),
    ],
)
def test_a_copied_number_stands(answer, content):
    assert _backed(answer, content)


@pytest.mark.parametrize(
    "text",
    [
        "十分重要，千万不要，万一延期",
        "一次性付款，三方协议，一线城市，一个客户，一种办法",
        "统一成标准，一成不变，两成本口径",
        "分为以下几种情况，百货和千克数",
        # The recorded gap: an order without a unit is left to the reader.
        "第三条和第十五条",
    ],
)
def test_words_that_are_no_amounts_are_left_alone(text):
    assert read_quantities(text) == ()


@pytest.mark.parametrize(
    "text, left",
    [
        ("1. 30天内退货", "30天内退货"),
        ("（2）审批", "审批"),
        ("3、供应商", "供应商"),
        ("流程包括：1. 提交申请", "流程包括：提交申请"),
        ("流程包括：（1）提交申请", "流程包括：提交申请"),
        ("（上限：30）", "（上限：30）"),
        ("比例：1.5", "比例：1.5"),
        ("30、60、90天三档", "30、60、90天三档"),
        ("30、六十天两档", "30、六十天两档"),
        ("1.5万元", "1.5万元"),
    ],
)
def test_a_list_number_is_no_figure(text, left):
    assert LIST_MARK.sub("", text) == left


@pytest.mark.parametrize(
    "text",
    [
        "-{{fact-1.1}}",
        "负{{fact-1.1}}",
        "负 {{fact-1.1}}",
        "−{{fact-1.1}}",
        "–{{fact-1.1}}",
        "三{{fact-1.1}}",
        "{{fact-1.1}}个亿",
        "0.{{fact-1.1}}",
        "1{{fact-1.1}}",
        "{{fact-1.1}}{{fact-1.1}}",
        "{{fact-1.1}}.5",
        "{{fact-1.1}},000",
        "{{fact-1.1}} 万",
        "{{fact-1.1}}多万",
        "{{fact-1.1}}余",
        "{{fact-1.1}}K",
        "{{fact-1.1}}%",
        "{{fact-1.1}}‰",
        "{{fact-1.1}}个百分点",
        "{{fact-1.1}}倍",
        "{{fact-1.1}}成",
        "{{fact-1.1}}月",
        "百分之{{fact-1.1}}",
        "{{fact-9.1}}",
        "{{fact-1}}",
        "{{fact-1.1}}（来源：5）",
    ],
)
def test_nothing_may_change_what_a_placeholder_says(text):
    assert check_text(f"销售额为{text}", VALUES, [])[1]


def test_a_placeholder_becomes_the_value_and_may_carry_a_unit():
    text = "占{{fact-1.2}}，合计{{ fact-1.1 }}元，涉及{{fact-1.1}}人。"
    assert check_text(text, VALUES, []) == (
        "占35%，合计500000元，涉及500000人。",
        [],
    )


def test_figures_are_cells_under_the_ids_of_the_facts():
    figures = fact_figures(DATA)
    report = compose_report(data_result=DATA, knowledge_result={}, route="data_only")
    # A rate is never converted: x / y and x * 100 / y both make such a column.
    assert figures.values == {
        "fact-1.1": "1280000",
        "fact-1.2": "1.2",
        "fact-1.3": "35%",
        "fact-2.1": "5",
        "fact-2.2": "0.8",
    }
    assert figures.texts["fact-1"] == ["2025-03", "CUST-0280"]
    # Without the placeholders, word for word what the confirmed fact says.
    for fact in report.confirmed_facts:
        if fact.fact_id in figures.shown:
            plain = PLACEHOLDER.sub("", figures.shown[fact.fact_id])
            assert plain.replace("35%", "35") == fact.statement
    ids = {fact.fact_id for fact in report.confirmed_facts}
    assert set(figures.texts) == ids
    # The model named the column, so "2024" backs nothing, in rows or in sums.
    for texts in figures.texts.values():
        assert not any("2024" in text for text in texts)


def test_percentage_points_are_no_percentage():
    data = {"evidence": [{"columns": ["变化（百分点）"], "rows": [[3]]}]}
    assert fact_figures(data).values == {"fact-1.1": "3"}


def _attach(**cause):
    report = compose_report(
        data_result=DATA,
        knowledge_result={
            "status": "ready",
            "answer": "渠道费用上调。",
            "evidences": [
                {"chunk_id": 7, "document_id": 1, "content": "费用上调三成。"}
            ],
        },
        route="hybrid",
    )
    item = {
        "ref": "H1",
        "statement": "渠道费用上调",
        "reasoning": "两者同期",
        "fact_ids": ["fact-1"],
        **cause,
    }
    draft = InferenceDraft.model_validate_json(json.dumps({"hypotheses": [item]}))
    return attach_inferences(report, draft, fact_figures(DATA)).hypotheses


def test_a_cause_points_only_at_the_facts_it_cites():
    [cause] = _attach(statement="占比为{{fact-1.3}}，或与渠道有关")
    assert cause.statement == "占比为35%，或与渠道有关"
    assert _attach(statement="销售额为{{fact-2.1}}") == []
    assert _attach(statement="销售额为1280000") == []  # written, not pointed at
    assert _attach(statement="2025年3月偏高", reasoning="同期")


def test_a_cause_copies_the_passage_it_cites():
    assert _attach(statement="费用上调三成", citation_chunk_ids=[7])
    assert not _attach(statement="费用上调三成")
    assert not _attach(statement="费用上调四成", citation_chunk_ids=[7])


def test_the_new_check_is_needed():
    # What the check before publication lets through on its own (#287).
    assert numbers_backed_by("约占5成", ["5月上线"])
    assert numbers_backed_by("补贴5千元", ["规模5千人"])
    assert numbers_backed_by("约三成客户", ["没有数字"])
