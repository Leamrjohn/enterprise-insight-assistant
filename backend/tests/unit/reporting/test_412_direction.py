"""#412: a fall is no source for a rise in Chinese numerals, nor a rise for a fall."""

import pytest
from app.modules.reporting.numeric_validation import numbers_backed_by, validate_numbers


def _cell(column, value, answer):
    data = {"evidence": [{"columns": [column], "rows": [[value]]}]}
    return validate_numbers(answer, data)[0]


@pytest.mark.parametrize(
    "column, value, answer",
    [
        ("环比%", "-31.2", "销售额增长三成"),
        ("环比", -0.312, "销售额环比上升约三成"),
        ("环比%", -31.2, "增幅达三成"),
        ("环比%", -31.2, "增长率超过三成"),
        ("环比%", -31.2, "销售额环比上升 **三成**"),
        ("环比%", -51, "提高了一半"),
        ("增长倍数", -2, "增长两倍"),
        ("环比百分点", -2, "提高两个百分点"),
        ("变化额", -2000000, "增加近两百万元"),
        # the fall or the denial is about something else
        ("环比%", -31.2, "利润未下降但收入增长三成"),
        ("环比%", -31.2, "成本下降但收入增长三成"),
        ("环比%", -31.2, "亏损收窄且收入增长三成"),
        ("环比%", -31.2, "收入不断增长三成"),
    ],
)
def test_a_rise_needs_a_rise_in_the_source(column, value, answer):
    assert not _cell(column, value, answer)
    assert _cell(column, abs(float(value)), answer)


@pytest.mark.parametrize(
    "answer",
    [
        "销售额下降三成",
        "变化约三成",
        "增长率为负三成",
        "增长率为-三成",
        "交付率提升至三成",
        # a loss that grows is a fall in profit
        "亏损增加三成",
        "亏损较上月增加三成",
        "**亏损**增加三成",
        "降幅提高三成",
        "销售额并未增长三成",
        "销售额没有实现增长三成",
    ],
)
def test_a_fall_still_backs_what_is_no_rise(answer):
    assert _cell("环比%", -31.2, answer)


def test_document_text_keeps_its_sign_too():
    assert not numbers_backed_by("增长三成", ["环比 -31.2%"])
    assert numbers_backed_by("增长三成", ["环比 -31.2%，同比 30.5%"])


@pytest.mark.parametrize(
    "column, value, answer",
    [
        ("环比变化率", "31.2", "销售额下降三成"),
        ("环比变化率", "31.2%", "销售额下降三成"),
        ("环比变化", 0.312, "销售额环比下滑约三成"),
        ("环比变化率", 31.2, "销售额降幅达三成"),
        ("环比变化率", 31.2, "销售额跌幅约三成"),
        ("growth_rate", 31.2, "跌了 **三成**"),
        ("环比%", 51, "减少了一半"),
        ("变化百分点", 2, "回落两个百分点"),
        ("变化额", 2000000, "减少近两百万元"),
        ("增长倍数", 2, "下降两倍"),
        # the loss, the rise or the denial is about something else
        ("环比%", 31.2, "亏损收窄但收入下降三成"),
        ("环比%", 31.2, "收入未增长且利润下降三成"),
        ("环比%", 31.2, "成本增加，收入减三成"),
    ],
)
def test_a_fall_needs_a_fall_in_the_source(column, value, answer):
    assert not _cell(column, value, answer)
    assert _cell(column, f"-{value}", answer)
    # the same row may hold a fall as well
    row = {"columns": [column, column], "rows": [[value, f"-{value}"]]}
    assert validate_numbers(answer, {"evidence": [row]})[0]


@pytest.mark.parametrize(
    "column, value, answer",
    [
        # a plus is a fall here, or may be one
        ("降幅%", 31.2, "销售额下降三成"),
        ("环比降幅%", 31.2, "销售额下降三成"),
        ("环比下降百分比", 31.2, "销售额下降三成"),
        ("变化幅度%", 31.2, "销售额下降三成"),
        ("差额", 2000000, "减少近两百万元"),
        ("环比差额", 2000000, "减少近两百万元"),
        ("销售额下降额", 2000000, "减少近两百万元"),
        ("yoy_decline_pct", 31.2, "销售额下降三成"),
        ("exchange_pct", 31.2, "销售额下降三成"),
        ("亏损额同比%", 31.2, "利润下降三成"),
        ("环比说明", "下降31.2%", "销售额下降三成"),
        # no fall is stated
        ("环比%", 31.2, "销售额增长三成"),
        ("环比%", 31.2, "亏损较上月减少三成"),
        ("环比%", 31.2, "销售额并未下降三成"),
        ("环比%", 31.2, "增减三成"),
        ("环比%", 31.2, "涨跌三成"),
        ("环比%", 31.2, "升降三成"),
        ("增长率%", 31.2, "增长率下降到三成"),
        ("增长率%", 31.2, "增长率降至三成"),
    ],
)
def test_a_plus_still_backs_what_may_be_no_rise(column, value, answer):
    assert _cell(column, value, answer)


def test_a_fall_told_in_a_document_backs_a_fall():
    assert numbers_backed_by("下降三成", ["销售额下降 31.2%"])
