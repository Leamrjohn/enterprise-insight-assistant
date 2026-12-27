"""#436: a rise in a query result is no source for a fall written in digits."""

import pytest
from app.modules.reporting.numeric_validation import numbers_backed_by, validate_numbers


def _cell(column, value, answer, document=""):
    data = {"evidence": [{"columns": [column], "rows": [[value]]}]}
    documents = [{"content": document}]
    return validate_numbers(answer, data, knowledge_evidences=documents)[0]


@pytest.mark.parametrize(
    "column, value, answer",
    [
        ("环比变化率", 31.2, "销售额下降31.2%"),
        ("环比变化率", "31.2%", "销售额下降31.2%"),
        ("环比变化", 0.312, "销售额环比下滑约 31.2%"),
        ("环比变化率", 31.2, "销售额降幅达 **31.2%**"),
        ("growth_rate", 31.2, "跌了31%"),
        ("变化百分点", 2.4, "回落2.4个百分点"),
        ("变化额", 2000000, "减少200万元"),
        ("变化额", 1234567, "减少 1,234,567 元"),
        # the loss, the rise or the denial is about something else
        ("环比%", 31.2, "亏损收窄但收入下降31.2%"),
        ("环比%", 31.2, "收入未增长且利润下降31.2%"),
        ("环比%", 31.2, "成本增加。收入减31.2%"),
    ],
)
def test_a_fall_needs_a_source_that_is_no_rise(column, value, answer):
    assert not _cell(column, value, answer)
    # a document may still tell of the fall
    assert _cell(column, value, answer, document=answer)


def test_another_column_may_still_back_the_fall():
    row = {"columns": ["环比%", "降幅%"], "rows": [[31.2, 31.2]]}
    assert validate_numbers("销售额下降31.2%", {"evidence": [row]})[0]


@pytest.mark.parametrize(
    "column, value, answer",
    [
        # a plus is a fall here, or may be one
        ("降幅%", 31.2, "销售额下降31.2%"),
        ("环比下降百分比", 31.2, "销售额下降31.2%"),
        ("变化幅度%", 31.2, "销售额下降31.2%"),
        ("环比差额", 2000000, "减少200万元"),
        ("销售额下降额", 2000000, "减少200万元"),
        ("yoy_decline_pct", 31.2, "销售额下降31.2%"),
        ("环比说明", "下降31.2%", "销售额下降31.2%"),
        ("销售额", 2000000, "减少200万元"),
        # no fall is stated
        ("环比%", 31.2, "销售额增长31.2%"),
        ("环比%", 31.2, "亏损较上月减少31.2%"),
        ("环比%", 31.2, "销售额并未下降31.2%"),
        ("环比%", 31.2, "增减31.2%"),
        ("增长率%", 31.2, "增长率下降到31.2%"),
        ("增长率%", 31.2, "增长率降至31.2%"),
        # the figure has a sign of its own
        ("环比%", -31.2, "变化为-31.2%"),
        ("环比%", -31.2, "下降-31.2%"),
        ("环比%", 31.2, "下降−31.2%"),
        ("环比%", 31.2, "下降 －31.2%"),
        ("环比%", 31.2, "下降负31.2%"),
    ],
)
def test_what_may_be_no_rise_or_is_no_fall_stays(column, value, answer):
    assert _cell(column, value, answer)


def test_text_is_compared_as_before():
    assert numbers_backed_by("下降31.2%", ["环比 31.2%"])
    assert not numbers_backed_by("下降31.2%", ["环比 -31.2%"])
