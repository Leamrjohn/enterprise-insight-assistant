"""#408: a small count needs a source, or as many things to count."""

import pytest
from app.modules.reporting.numeric_validation import numbers_backed_by, validate_numbers


def _passes(answer, columns, *results):
    data = {"evidence": [{"columns": columns, "rows": rows} for rows in results]}
    return validate_numbers(answer, data)[0]


@pytest.mark.parametrize(
    "answer, source",
    [
        ("三家客户逾期", "没有数字"),
        ("两个区域均下滑", "没有数字"),
        ("两三家供应商", "没有数字"),
        ("连续三个月下滑", "没有数字"),
        ("连续三月下滑", "没有数字"),
        ("连续三周缺货", "没有数字"),
        ("目前三家客户逾期", "没有数字"),
        ("三家客户逾期", "两家客户逾期"),
        ("三家客户逾期", "3 天内付款"),
        ("三个部门", "三天内付款"),
        # marks, dates and names count nothing
        ("三家客户逾期", "1. 交期\n2. 价格\n3. 质量"),
        ("三家客户逾期", "2025-03-03 沟通"),
        ("三家客户逾期", "供应商 SUP-003"),
        # what stands nearby is no list of as many
        ("华东、华北和华南两个区域", "没有数字"),
        ("华东、华北三个区域", "没有数字"),
        ("与去年相比两家客户流失", "没有数字"),
        ("华东和去年相比两家客户逾期", "没有数字"),
        ("华东与去年同期相比两个区域下滑", "没有数字"),
        ("三家客户流失的原因是价格、质量和交期", "没有数字"),
        ("3月至5月有两家客户流失", "没有数字"),
        ("三家客户逾期：\n- 甲\n- 乙", "没有数字"),
        ("华东、华北两个区域，两个客户", "没有数字"),
    ],
)
def test_a_count_of_nothing_is_refused(answer, source):
    assert not numbers_backed_by(answer, [source])
    evidence = [{"chunk_id": 1, "content": source}]
    assert not validate_numbers(answer, None, knowledge_evidences=evidence)[0]


@pytest.mark.parametrize(
    "answer, source",
    [
        ("三家客户逾期", "三家客户逾期"),
        ("三家客户逾期", "逾期客户 3 家"),
        ("三家客户逾期", "| 逾期客户数 | 3 |"),
        ("五种产品", "5类产品"),
        ("超过三年", "合作四年"),
        ("退货金额与销售收入两项经营数据", ""),
        ("企业和客户华东、华北两个区域", ""),
        ("华东（下降明显）、华北（持平）两个区域", ""),
        ("华东、华北和华南三个区域", ""),
        ("2024-12 与 2025-01 两个比较期", "2024-12 与 2025-01"),
        ("三个区域（华东、华北、华南）", ""),
        ("两个区域均下滑，分别是华东和华北", ""),
        ("华东和华北都下滑，这两个区域需关注", ""),
        ("三个原因：\n- 价格\n  - 涨价\n- 质量\n\n- 交期", ""),
        ("- 价格\n- 质量\n以上两项需关注", ""),
        ("两个原因：一是价格，二是质量", ""),
        ("两个区域下滑。这两个区域是华东和华北", ""),
    ],
)
def test_a_count_that_is_stated_or_listed_passes(answer, source):
    assert numbers_backed_by(answer, [source])


def test_months_may_be_counted_from_a_range():
    assert numbers_backed_by("3月至5月连续三个月下滑", ["3月 5月"])
    assert numbers_backed_by("11月至2月四个完整月份", ["11月 2月"])
    assert not numbers_backed_by("3月至5月连续四个月下滑", ["3月 5月"])


@pytest.mark.parametrize(
    "answer, passes",
    [
        ("五个区域有数据", True),  # rows
        ("四个区域有数据", False),
        ("两个区域下滑", True),  # changes below zero
        ("华东、华北持平，华南最好，三个区域合计", True),  # names in this paragraph
        ("前四家客户", True),  # a selection, not a count
    ],
)
def test_a_count_may_come_from_the_rows(answer, passes):
    rows = [["华东", -50], ["华北", -40], ["华南", 90], ["西南", 70], ["西北", 80]]
    assert _passes(answer, ["区域", "变化"], rows) is passes
    keyed = [dict(zip(["区域", "变化"], row, strict=True)) for row in rows]
    assert _passes(answer, [], keyed) is passes


def test_a_count_may_come_from_names_that_repeat_or_span_queries():
    rows = [["华东", "A"], ["华东", "B"], ["华东", "C"], ["华北", "A"]]
    assert _passes("华东有三个产品", ["区域", "产品"], rows)
    assert _passes("两个区域都有", ["区域"], [["华东"]], [["华北"]])


def test_a_rate_or_a_code_is_no_count():
    assert not _passes("三家客户逾期", ["占比"], [[3]])
    assert not _passes("三家客户逾期", ["编号"], [["SUP-003"]])
    assert _passes("三家客户逾期", ["客户数"], [[3]])


def test_a_small_count_in_a_source_backs_nothing_else():
    # As before: 五个部门 said nothing about days.
    assert not numbers_backed_by("五天内付款", ["五个部门"])
