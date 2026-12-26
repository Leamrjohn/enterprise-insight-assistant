"""#381: the "-" of "5%-8%" joins two ends; the "-" of "3月-5%" is a minus sign."""

import pytest
from app.modules.reporting.numeric_validation import numbers_backed_by, validate_numbers
from app.modules.reporting.placeholders import read_quantities

RANGES = [
    ("占比5%-8%", "占比8%", "占比-8%"),
    ("占比5％-8％", "占比8％", "占比-8％"),
    ("5天-8天内付款", "8天内付款", "-8天"),
    ("5个工作日-8个工作日", "8个工作日", "-8个工作日"),
    ("提高1.5个百分点-2个百分点", "提高2个百分点", "-2个百分点"),
    ("预算10万元-20万元", "预算20万元", "-20万元"),
    ("预算10万-20万元", "预算20万元", "-20万元"),
    ("预算5千-1万元", "预算1万元", "-1万元"),
    ("预算5000元-1.2万元", "预算1.2万元", "-1.2万元"),
    ("3月-5月", "5月", "-5月"),
    ("3月份-5月", "5月", "-5月"),
    ("价格上给予2%-3%的阶梯优惠", "优惠3%", "优惠-3%"),
    ("11月-2月", "2月", "-2月"),
    ("1月30日-2月3日", "2月3日", "-2月3日"),
    ("2025年11月-2026年2月", "2026年2月", "-2026年2月"),
    ("2025年-2024年", "2024年", "-2024年"),
    ("营业时间9点-18点", "18点", "-18点"),
]
SIGNS = [
    # a figure and its change
    ("同比-3.2%", "同比3.2%"),
    ("3月-5%", "增长5%"),
    ("3月-2天", "2天"),
    ("5天-8%", "增长8%"),
    ("预算10万-5%", "增长5%"),
    # 8%-5% may be a range too, but guessing so would back a wrong "占比8%" here
    ("占比35%-8%", "占比8%"),
    ("占比5%-8", "8"),
    ("5天-8", "8"),
    ("余额10万-3", "3"),
    ("客户3家-8人", "8人"),
    ("客户3个-8个月", "8个月"),
    ("用时30天-3天", "3天"),
    ("30日-3日", "3日"),
    ("合作5年-3年", "3年"),
    # something stands between
    ("占比5%，-8%", "占比8%"),
    ("占比5% -8%", "占比8%"),
    ("占比5%|-8%|", "占比8%"),
    ("占比5%（-8%）", "占比8%"),
    ("占比5%，同比-8%", "占比8%"),
    ("销售额10万，-20万", "20万"),
    # -3% to -5%, or to 5%: not for code to say
    ("同比-3%-5%", "增长5%"),
    ("同比负3%-5%", "增长5%"),
]


@pytest.mark.parametrize("source, upper, negative", RANGES)
def test_both_ends_of_a_range_are_positive(source, upper, negative):
    assert numbers_backed_by(upper, [source])
    assert numbers_backed_by(source, [source])
    assert not numbers_backed_by(negative, [source])
    evidence = [{"chunk_id": 1, "content": source}]
    assert validate_numbers(upper, None, knowledge_evidences=evidence) == (True, [])
    assert all(item.value > 0 for item in read_quantities(source))


@pytest.mark.parametrize("source, positive", SIGNS)
def test_a_minus_sign_is_still_one(source, positive):
    assert not numbers_backed_by(positive, [source])
    assert read_quantities(source)[-1].value < 0


def test_an_answer_may_write_a_range_with_a_hyphen():
    assert numbers_backed_by("占比5%-8%", ["占比5%至8%"])
    assert not numbers_backed_by("占比5%-8%", ["占比5%"])
    assert not numbers_backed_by("占比5%-8%", ["占比5%，同比-8%"])
