"""#247, second part: month ranges and codes the user asked about.

As for a single month, the user's word alone backs nothing: a query must have covered
exactly that range or that code, or the answer only says that the material lacks it.
"""

import pytest
from app.modules.analysis.metrics.facts import fact_labels
from app.modules.reporting.numeric_validation import validate_numbers
from app.modules.reporting.schemas import DataEvidence

_SPRING = "o.order_date >= DATE '2025-03-01' AND o.order_date < DATE '2025-06-01'"
_QUARTER = "o.order_date >= DATE '2025-01-01' AND o.order_date < DATE '2025-04-01'"


def _data(*wheres: str, value: object = 1200, tail: str = "") -> dict:
    return {
        "status": "ready",
        "evidence": [
            {
                "sql": "SELECT SUM(o.total_amount) FROM sales_orders o "
                f"JOIN customers c ON o.customer_id = c.id WHERE {where} {tail}",
                "purpose": "查询销售额",
                "columns": ["销售额"],
                "rows": [[value]],
                "metric_assessment": {"time_column": "sales_orders.order_date"},
            }
            for where in wheres
        ],
    }


def _cited(content: str) -> list[dict]:
    return [{"chunk_id": 1, "content": content}]


@pytest.mark.parametrize(
    ("asked", "answer", "where"),
    [
        ("2025年3月至5月销售额？", "2025年3月至5月销售额为1200元", _SPRING),
        ("2025年3月到5月销售额？", "2025年 3 月至 5 月销售额为1200元", _SPRING),
        ("2025年3-5月销售额？", "2025年3月到5月销售额为1200元", _SPRING),
        (
            "2025年第一季度（1至3月）销售额？",
            "2025年第一季度（1至3月）销售额为1200元",
            _QUARTER,
        ),
        ("2025年1月至3月销售额？", "2025年第一季度销售额为1200元", _QUARTER),
    ],
)
def test_a_month_range_asked_and_queried_passes(
    asked: str, answer: str, where: str
) -> None:
    data = _data(where)
    assert validate_numbers(answer, data)[0] is False
    assert validate_numbers(answer, data, asked=asked) == (True, [])


@pytest.mark.parametrize(
    "answer",
    [
        "2025年3月销售额为1200元",
        "2025年5月销售额为1200元",
        "2025年3月至4月销售额为1200元",
        "2025年3月至6月销售额为1200元",
        "2024年3月至5月销售额为1200元",
        "2025年5月至3月销售额为1200元",
        "2025年3月至5月10日销售额为1200元",
        "2025年3月至5日销售额为1200元",
        "2025年3月至5月到期的合同为1200元",
        "截至2025年3月至5月销售额为1200元",
        "2025年3月至5月（4至6月）销售额为1200元",
        # what the question says beside the period backs nothing
        "2025年3月至5月销售额为1200元，下降9%",
        "2025年3月至5月销售额为1200元，目标200万元",
        "2025年3月至5月销售额为1200元，共35笔",
        "2025年3月至5月销售额为1200元，共5笔",
        "2025年3月至5月销售额为2025元",
    ],
)
def test_a_month_range_backs_nothing_else(answer: str) -> None:
    asked = "2025年3月至5月的35笔订单比目标200万元下降了9%，为什么？"
    assert validate_numbers(answer, _data(_SPRING), asked=asked)[0] is False


@pytest.mark.parametrize(
    "data",
    [
        _data("o.order_date >= '2025-03-01' AND o.order_date < '2025-05-01'"),
        _data("o.order_date >= '2025-03-01' AND o.order_date < '2025-07-01'"),
        _data("o.order_date >= '2024-03-01' AND o.order_date < '2024-06-01'"),
        _data(_SPRING, tail="GROUP BY date_trunc('month', o.order_date) LIMIT 1"),
        _data("c.region_code = 'EAST'"),
    ],
)
def test_a_query_of_other_months_does_not_back_the_range(data: dict) -> None:
    asked = "2025年3月至5月销售额？"
    answer = "2025年3月至5月销售额为1200元"
    assert validate_numbers(answer, data, asked=asked)[0] is False


_CODE_QUERY = "c.customer_code = 'CUST-0013' AND c.region_code = 'EAST'"


def test_a_code_asked_and_queried_passes() -> None:
    asked = "cust-0013的销售额？"
    answer = "CUST-0013的销售额为1200元"
    assert validate_numbers(answer, _data(_CODE_QUERY))[0] is False
    assert validate_numbers(answer, _data(_CODE_QUERY), asked=asked) == (True, [])


@pytest.mark.parametrize(
    ("answer", "data"),
    [
        ("CUST-0014的销售额为1200元", _data(_CODE_QUERY)),
        ("CUST-0013的销售额为13元", _data(_CODE_QUERY)),
        ("CUST-0013有13笔，共1200元", _data(_CODE_QUERY)),
        ("CUST-0013-2的销售额为1200元", _data(_CODE_QUERY)),
        ("CUST-0013,9999元", _data(_CODE_QUERY)),
        ("CUST-0013.9999元", _data(_CODE_QUERY)),
        ("CUST-0013%，共1200元", _data(_CODE_QUERY)),
        ("CUST-0013万元，共1200元", _data(_CODE_QUERY)),
        ("客户0013的销售额为1200元", _data(_CODE_QUERY)),
        ("CUST-0013的销售额为1200元", _data("c.customer_code = 'CUST-0014'")),
        ("CUST-0013的销售额为1200元", _data("c.customer_code <> 'CUST-0013'")),
        ("CUST-0013的销售额为1200元", _data("NOT c.customer_code = 'CUST-0013'")),
        ("CUST-0013的销售额为1200元", _data(f"{_CODE_QUERY} OR c.id = 9")),
        (
            "CUST-0013的销售额为1200元",
            _data("c.customer_code IN ('CUST-0013', 'CUST-0014')"),
        ),
        # the figure may be the other query's
        ("CUST-0013的销售额为1200元", _data(_CODE_QUERY, "c.region_code = 'EAST'")),
        ("CUST-0013的销售额为1200元", _data("'CUST-0013' = 'CUST-0013'")),
        ("CUST-0013的销售额为1200元", _data("not sql (")),
    ],
)
def test_a_code_backs_nothing_else(answer: str, data: dict) -> None:
    asked = "CUST-0013和CUST-0014的销售额？"
    if "0014的" in answer:
        asked = "CUST-0013的销售额？"
    assert validate_numbers(answer, data, asked=asked)[0] is False


@pytest.mark.parametrize(
    ("asked", "answer"),
    [
        (
            "CUST-0013的未收余额是多少？",
            "所提供资料中未包含CUST-0013应收风险提示记录，无法给出其未收余额。",
        ),
        (
            "SUP-002、SUP-012和SKU-3-0028登记的质量评级是多少？",
            "资料中未提供 SUP-002、SUP-012、SKU-3-0028 在系统中登记的质量评级。",
        ),
        (
            "2024年4月华南区实际回款多少？",
            "提供的资料中未包含2024年4月华南区实际回款金额的信息，无法查询。",
        ),
        (
            "华东医疗器械客户009在2025年的销售额是多少？",
            "资料中未提供该客户2025年全年的销售额数据；",
        ),
    ],
)
def test_an_answer_may_name_what_the_material_lacks(asked: str, answer: str) -> None:
    cited = _cited("低压电气元件本月出库量环比增长15%，质量评分4.1")
    assert validate_numbers(answer, None, knowledge_evidences=cited)[0] is False
    assert validate_numbers(answer, None, knowledge_evidences=cited, asked=asked) == (
        True,
        [],
    )


@pytest.mark.parametrize(
    "answer",
    [
        # a figure told of it still needs evidence that names it
        "CUST-0013的质量评分为4.1",
        "2024年4月的质量评分为4.1",
        "资料中未提供原因，CUST-0013的质量评分为4.1",
        "资料中未提供原因，CUST-0013是战略级客户",
        "资料中未提供原因：CUST-0013的质量评分为4.1",
        "资料中未提供原因 CUST-0013的质量评分为4.1",
        "资料中未提供说明。2024年4月的质量评分为4.1",
        # nobody asked about these
        "资料中未提供CUST-0014的记录",
        "资料中未提供2024年5月的记录",
        # the other numbers of the question
        "资料中未提供下降9%的原因",
        "资料中未提供YoY-150%的原因",
        "资料中未提供目标200万元的依据",
        "资料中未提供35笔订单的明细",
        "资料中未提供组件028的记录",
        # not about the material
        "该客户未提供CUST-0013的记录",
    ],
)
def test_saying_it_is_missing_backs_nothing_else(answer: str) -> None:
    valid, errors = validate_numbers(
        answer,
        None,
        knowledge_evidences=_cited("本月质量评分4.1"),
        asked=(
            "CUST-0013和组件028在2024年4月的35笔订单比目标200万元下降了9%，"
            "YoY-150%，为什么？"
        ),
    )
    assert valid is False
    assert errors


@pytest.mark.parametrize("amount", ["GMV-500元", "DAU-3000人", "SKU-300个", "ROI-150"])
@pytest.mark.parametrize(
    "sentence",
    [
        "资料中未提供{}的原因",
        "资料中未提供{}的数据",
        "资料中未提供原因但{}",
        "资料中未提供{}",
    ],
)
def test_an_amount_after_a_hyphen_is_no_code(amount: str, sentence: str) -> None:
    valid, _ = validate_numbers(
        sentence.format(amount),
        None,
        knowledge_evidences=_cited("本月质量评分4.1"),
        asked=f"{amount}，为什么？",
    )
    assert valid is False


@pytest.mark.parametrize("named", ["CUST-0013", "2024年4月"])
@pytest.mark.parametrize(
    "sentence",
    [
        # another's figure, told of it in Chinese numerals
        "资料中未提供原因但{}的合格率为九成",
        "资料中未提供{}的记录但合格率为九成",
        "资料中未提供{}合格率为九成的数据",
        # a claim without any figure
        "资料中未提供原因 {}是战略级客户",
        "资料中未提供原因而{}有坏账记录",
        "资料中未提供{}的记录（该客户是战略级）",
        "资料中未提供{}的记录 该客户有坏账记录",
        "资料中未提供{}的记录-该客户有坏账记录",
        "资料中未提供{}的记录但该客户有坏账记录",
        "资料中未提供{}的记录该客户是战略级",
        "资料中未提供{}\n该客户有坏账记录",
        "资料中未提供{}和2024年5月的记录",
        "资料中未提供{}和CUST-0014的记录",
    ],
)
def test_what_is_missing_ends_the_clause(named: str, sentence: str) -> None:
    valid, _ = validate_numbers(
        sentence.format(named),
        None,
        knowledge_evidences=_cited("SUP-002合格率九成，质量评分4.1"),
        asked="CUST-0013在2024年4月的合格率？",
    )
    assert valid is False


def test_a_code_in_a_column_name_still_leaves_only_its_position() -> None:
    """#281: the name is the model's wording, nobody asked about that code."""
    evidence = _data(_CODE_QUERY)["evidence"][0]
    table = DataEvidence(
        evidence_id="data-1",
        purpose="查询销售额",
        sql=evidence["sql"],
        columns=["CUST-0013销售额"],
        rows=[[1200]],
    )
    assert fact_labels(table) == ["第一列（列名未登记）"]
