"""#287: a number needs a source with the same digits and the same kind of unit."""

import pytest
from app.modules.reporting.numeric_validation import numbers_backed_by, validate_numbers


def _cell(column, value, answer):
    data = {"evidence": [{"columns": [column], "rows": [[value]]}]}
    return validate_numbers(answer, data)[0]


@pytest.mark.parametrize(
    "answer, source",
    [
        ("约占 5 成", "2025年5月"),
        ("增长 3 倍", "共 3 笔订单"),
        ("按 8 折结算", "8 天内付款"),
        ("提高5个百分点", "5月上线"),
        ("提高5个百分点", "提高5%"),
        ("占比 5‰", "5 笔"),
        ("占比 50％", "50 笔"),
        ("约占百分之50", "50 笔"),
        ("占十分之3", "3 笔"),
        # the other way round
        ("5月上线", "约占5成"),
        ("共 3 笔订单", "增长 3 倍"),
        ("客户数为5", "约占5成"),
        ("客户数为35", "占比35%"),
        ("客户数为5", "占比5-8%"),
        # a count or a length of time is no share
        ("占比 100%", "1月"),
        ("占比 50%", "用时0.5小时"),
        ("下降 60%", "下降 0.6 个百分点"),
        ("占比 50%", "占比 0.5％"),
        ("占比 50%", "占比 0.5-0.8%"),
        # units that are no ratios
        ("补贴5千元", "规模5千人"),
        ("5天内付款", "5月上线"),
        ("质保5个月", "5月上线"),
        ("5天内退货", "5个工作日内退货"),
        # digits without a unit do not become a share
        ("约占5成", "编号 5"),
    ],
)
def test_another_unit_does_not_vouch_for_the_number(answer, source):
    assert not numbers_backed_by(answer, [source])
    evidence = [{"chunk_id": 1, "content": source}]
    assert not validate_numbers(answer, None, knowledge_evidences=evidence)[0]


@pytest.mark.parametrize(
    "answer, source",
    [
        ("约占 5 成", "约占5成"),
        ("提高 1.2 个百分点", "上升1.2百分点"),
        ("增长约 1.5 倍", "增长 1.52 倍"),
        ("8折", "按 8 折优惠"),
        ("占比5-8%", "占比5%至8%"),
        ("占比5-8%", "占比5-8%"),
        ("增长3至5倍", "增长3倍至5倍"),
        ("约占百分之50", "占50%"),
        ("30天内付款", "30日内付款"),
        ("30天内付款", "30个自然日内付款"),
        ("5名供应商", "5家供应商"),
        ("5月", "2025-05"),
        ("5月份", "5月"),
        ("成本 5 万元", "成本 5 万"),
        ("占比 50%", "占比为0.5，"),
        ("占比 100%", "完成率为1"),
        ("连续 3 季度", "3 个季度"),
        ("运输 5 公里", "运输 5 千米"),
        ("满 3 年", "3 周年"),
        ("提高 2 个百分点", "提高 2 个点"),
        # words that only look like a unit
        ("项目 5 成本偏高", "项目 5"),
        ("共 5\n成都仓", "共 5"),
    ],
)
def test_the_same_unit_in_other_words_still_passes(answer, source):
    assert numbers_backed_by(answer, [source])


@pytest.mark.parametrize(
    "column, answer",
    [
        ("月份", "约占5成"),
        ("订单数", "增长5倍"),
        ("变化额", "提高5个百分点"),
        ("对比组订单数", "约占5成"),
        ("对比组订单数", "增长5倍"),
        ("折扣订单数", "按5折"),
        ("增长客户数", "提高5个百分点"),
        ("变化（笔）", "提高5个百分点"),
        ("增长百分点订单数", "提高5个百分点"),
        ("历史千分订单数", "约为5‰"),
        ("倍增计划客户数", "增长5倍"),
        ("占比", "约占5成"),  # 5%
        ("毛利率", "增长5倍"),
        ("订单数", "占比5％"),
    ],
)
def test_a_month_a_count_or_an_amount_backs_no_ratio(column, answer):
    assert not _cell(column, 5, answer)
    assert not _cell(column, "5", answer)


@pytest.mark.parametrize(
    "column, answer",
    [
        ("增长倍数", "增长5倍"),
        ("提升（倍）", "增长5倍"),
        ("current_ratio", "为5倍"),
        ("毛利率变化", "提高5个百分点"),
        ("提升（百分点）", "提高5个百分点"),
        ("占比", "占百分之5"),
        ("不良率（‰）", "约为5‰"),
        ("折扣", "按5折"),
        # a cell carries no unit, so any amount may be read from it
        ("账期", "5天"),
        ("月份", "5月"),
        ("订单数", "5笔"),
    ],
)
def test_a_cell_is_read_with_the_name_of_its_column(column, answer):
    assert _cell(column, 5, answer)


def test_the_words_sent_back_to_the_model_do_not_change():
    evidence = [{"chunk_id": 1, "content": "5月上线"}]
    assert validate_numbers("约占5成", None, knowledge_evidences=evidence)[1] == [
        "答案提及 5，但数据源中未找到精确或同精度舍入匹配值"
    ]
