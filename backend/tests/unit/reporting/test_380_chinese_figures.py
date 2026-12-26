"""#380: an amount in Chinese numerals needs a source, as one in digits does."""

import pytest
from app.modules.knowledge.rag.support import _overrule_uncited
from app.modules.reporting.numeric_validation import numbers_backed_by, validate_numbers


def _cell(column, value, answer):
    data = {"evidence": [{"columns": [column], "rows": [[value]]}]}
    return validate_numbers(answer, data)[0]


@pytest.mark.parametrize(
    "answer, source",
    [
        ("约三成客户", "没有数字"),
        ("约三成客户", "占比 50%"),
        ("约三成客户", "3月有 30 笔"),
        ("超过三成", "占比 20%"),
        ("不到三成", "占比 35%"),
        ("五六成客户", "占比 20%"),
        ("一半客户流失", "50 家"),
        ("三分之一客户", "3 家"),
        ("百分之三十", "30 家"),
        ("千分之二", "占比 2%"),
        ("增长两倍", "2 笔"),
        ("销量翻倍", "增长 20%"),
        ("按八折结算", "8 天"),
        ("提高两个百分点", "提高 2%"),
        ("三十天内付款", "60 天内付款"),
        ("三十天内付款", "29 天内付款"),
        ("约两百万元", "300 万元"),
        ("几十万元", "3 万元"),
        # read whole: not cut out of a larger number
        ("两百家客户", "一千两百家客户"),
        ("三百五十家", "358 家"),
    ],
)
def test_a_figure_without_a_source_is_refused(answer, source):
    assert not numbers_backed_by(answer, [source])
    evidence = [{"chunk_id": 1, "content": source}]
    assert not validate_numbers(answer, None, knowledge_evidences=evidence)[0]


@pytest.mark.parametrize(
    "answer, source",
    [
        ("约三成客户", "占比 31.2%"),
        ("约三成客户", "约三成客户"),
        ("约三成客户", "3 成"),
        ("近三成", "占比 28.1%"),
        ("超过三成", "占比 34%"),
        ("不到三成", "占比 27.4%"),
        ("三成多", "占比 33%"),
        ("三成五", "占比 35%"),
        ("超过一半", "占比 62%"),
        ("约三分之一", "占比 33.3%"),
        ("百分之三十五", "占比 35%"),
        ("千分之五", "5‰"),
        ("增长两倍", "增长 200%"),
        ("销量翻倍", "增长 100%"),
        ("下降三成", "环比 -31.2%"),
        ("八五折", "8.5 折"),
        ("近两百万元", "1,986,543.20 元"),
        ("一万五千元", "1.5 万元"),
        ("几十万元", "几十万元"),
        ("三百多家客户", "312 家"),
        ("三十天内付款", "30 日内付款"),
        ("二〇二五年", "2025年"),
    ],
)
def test_the_same_figure_in_other_words_passes(answer, source):
    assert numbers_backed_by(answer, [source])


@pytest.mark.parametrize(
    "answer",
    [
        "两个区域均下滑",
        "三家客户逾期",
        "两三家供应商",
        "连续三个月下滑",
        "近两周",
        "三月和三季度",
        "上半年",
        "一家客户",
        "一天内",
        "二次确认",
        "三元材料",
        "保留两位小数",
        "几家客户",
        "一方面成本上升",
        "统一成本口径",
        "百分之几",
        "占百分之...",
    ],
)
def test_words_that_state_no_figure_pass(answer):
    assert numbers_backed_by(answer, ["没有数字"])


@pytest.mark.parametrize(
    "column, value, answer, backed",
    [
        ("占比", 0.314, "约三成", True),
        ("占比", "31.4", "约三成", True),
        ("增长倍数", 2.03, "增长约两倍", True),
        ("销售额", 1986543.2, "近两百万元", True),
        ("订单数", 30, "约三成", False),
        ("月份", 2, "增长两倍", False),
    ],
)
def test_a_cell_backs_it_by_the_name_of_its_column(column, value, answer, backed):
    assert _cell(column, value, answer) is backed


def test_figures_are_refused_when_the_query_gave_nothing():
    assert validate_numbers("约三成客户", None) == (
        False,
        ["答案提及 三成，但数据源中未找到相符的数值"],
    )


def test_a_malformed_fraction_is_refused_not_a_crash():
    assert not numbers_backed_by("九零亿分之五", ["没有数字"])
    assert not numbers_backed_by("占百分之３.", ["没有数字"])


def test_a_chinese_source_backs_no_digits():
    # This check may only refuse more: what digits may match stays as it was.
    assert not numbers_backed_by("占比 30%", ["约三成客户"])


def test_an_uncited_share_is_still_no_confirmed_figure():
    # Without a citation, such a sentence was removed before and still is.
    assert _overrule_uncited(
        "data_fact", "约三成客户。", "哪些客户流失？", [], ["流失占比为30%。"]
    )
