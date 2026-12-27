"""#340: a figure one row holds is not told of the object another row names."""

import pytest
from app.modules.analysis.agent_protocol import AgentInput
from app.modules.reporting.composer import compose_report
from app.modules.reporting.inference import InferenceDraft, attach_inferences
from app.modules.reporting.numeric_validation import validate_numbers
from app.modules.reporting.object_check import misplaced_figures
from app.modules.reporting.reviewer_agent import ReviewerAgent
from app.modules.reporting.schemas import DataEvidence

COLUMNS = ["区域", "销售额", "环比%"]
ROWS = [
    ["华东", 1847604.72, -8.3],
    ["华北", 1992766.92, 5.1],
    ["华南", 2122947.84, 12.6],
    ["合计", 5963319.48, 3.2],
]


def _misplaced(text, *results, backing=()):
    return misplaced_figures(
        text,
        [
            DataEvidence(evidence_id="data-1", purpose="p", columns=columns, rows=rows)
            for columns, rows in results or [(COLUMNS, ROWS)]
        ],
        list(backing),
    )


@pytest.mark.parametrize(
    "text",
    [
        "华东销售额为 1,992,766.92 元。",
        "华东：1992766.92",
        "**华东**区销售额约 199.28 万元，资料提到交付延期。",
        "本期华东（199.28 万元）表现突出",
        "华东环比增长 5.1%",
    ],
)
def test_a_figure_of_another_object_is_refused(text):
    assert _misplaced(text)
    # the check before it cannot see this
    assert validate_numbers(text, {"evidence": [{"columns": COLUMNS, "rows": ROWS}]})[0]


@pytest.mark.parametrize(
    "text",
    [
        "华东销售额为 1,847,604.72 元。",
        "华东销售额约 184.76 万元，环比 -8.3%",
        "华东环比下降 8.3%",
        "华东、华北分别为 184.76 万元和 199.28 万元",
        "华东以 184.76 万元低于第二名的 199.28 万元",
        "除华东外还有 199.28 万元",
        "华东拖累销售额降至 596.33 万元",  # the total
        "销售额为 1,992,766.92 元",  # names nobody
        "华东精密制造有限公司的销售额为 199.28 万元",  # a customer, not the region
        "西北销售额为 199.28 万元",  # no row names it
        "华东华新科技创新与供应链管理服务有限公司销售额为 199.28 万元",
        "华东有 3 个原因",
        "华东 184.76 万元中有 199.28 万元待核实",  # one is its own: no clear conflict
        "\U000f0001华东\U0010fffd 😀 销售额为 184.76 万元",
        "华东2025年8月发生变化",
    ],
)
def test_what_may_be_right_stands(text):
    assert not _misplaced(text)


def test_a_result_that_names_no_object_or_a_passage_vouches():
    text = "华东退款 199.28 万元"
    assert _misplaced(text)
    assert not _misplaced(text, (COLUMNS, ROWS), (["退款"], [[1992766.92]]))
    assert not _misplaced(
        text, (COLUMNS, ROWS), (["客户", "退款"], [["甲", 1992766.92]])
    )
    assert not _misplaced(text, backing=["华东退款 199.28 万元。"])
    assert not _misplaced(
        text, (["区域", "销售额", "备注"], [["华东", 1, "退 199.28 万元"]])
    )


def test_objects_of_two_queries_are_told_apart():
    east, north = (
        (["区域", "数量"], [["华东", 80]]),
        (["区域", "数量"], [["华北", 120]]),
    )
    assert _misplaced("华东为 120", east, north)
    assert not _misplaced("华东为 80", east, north)
    # EAST may be 华东: no clear conflict
    assert not _misplaced("华东为 120", east, (["区域", "数量"], [["EAST", 120]]))


def test_names_are_read_whole():
    rows = [["客户1", 80], ["客户12", 120], ["退货", 30], ["换货", 45]]
    result = (["类别", "退货数量"], rows)
    assert not _misplaced("客户12为 120", result)
    assert not _misplaced("退货数量为 45", result)  # the column, not the object


@pytest.mark.parametrize(
    "column, rows, text",
    [
        ("季度", [["一季度", 100], ["二季度", 80]], "一季度之后降到 80"),
        ("阶段", [["线索", 1000], ["成交", 80]], "线索最终带来 80 笔订单"),
        ("状态", [["已发货", 120], ["已签收", 80]], "已发货的订单里有 80 单到货"),
        ("指标", [["销售额", 1000], ["订单数", 132]], "132 笔订单带来全部销售额"),
        ("客户等级", [["重点客户", 40], ["普通客户", 90]], "重点客户之外有 90 家"),
    ],
)
def test_a_stage_a_period_or_a_metric_is_no_object(column, rows, text):
    assert not _misplaced(text, ([column, "数量"], rows))


@pytest.mark.parametrize(
    "column", ["区域", "客户名称", "产品类别", "region", "region_name", "supplier_code"]
)
def test_the_columns_that_name_objects(column):
    result = ([column, "数量"], [["甲乙", 80], ["丙丁", 120]])
    assert _misplaced("甲乙为 120", result)


def _review(answer, rows=ROWS, columns=COLUMNS):
    data = {
        "status": "ready",
        "evidence": [{"purpose": "销售额", "columns": columns, "rows": rows}],
    }
    knowledge = {
        "status": "ready",
        "answer": answer,
        "evidences": [{"chunk_id": 42, "document_id": 9, "content": "合同未续约。"}],
    }
    return ReviewerAgent(citation_validator=lambda *_, **__: (True, [])).run(
        AgentInput(
            question="各区域销售额为什么变化？",
            user_id=7,
            context={"data_result": data, "knowledge_result": knowledge},
        )
    )


def test_the_answer_drops_the_text_and_keeps_the_data():
    right = _review("华东销售额为 184.76 万元，合同未续约。[引用:42]")
    assert right.evidence[0]["answer_validation"]["numbers_valid"]
    assert "184.76 万元" in right.answer

    wrong = _review("华东销售额为 199.28 万元，合同未续约。[引用:42]")
    checks = wrong.evidence[0]["answer_validation"]
    assert not checks["numbers_valid"]
    assert "199.28" in checks["number_errors"][0]
    assert "199.28 万元" not in wrong.answer
    assert "1847604.72" in wrong.answer


def test_rows_written_by_code_are_never_refused():
    # A remark or a column name may read as another row's object.
    columns = ["类别", "华东销售额", "备注"]
    rows = [["华东", 80, "华北 120"], ["华北", 120, "华东 45，华东 60"]]
    output = _review("合同未续约。[引用:42]", rows, columns)
    assert output.evidence[0]["answer_validation"]["numbers_valid"]


def test_an_inference_with_a_misplaced_figure_is_dropped():
    data = {"status": "ready", "evidence": [{"columns": COLUMNS, "rows": ROWS}]}
    knowledge = {
        "status": "ready",
        "answer": "部分客户流失。",
        "evidences": [{"chunk_id": 7, "document_id": 1, "content": "部分客户流失。"}],
    }
    report = compose_report(
        data_result=data, knowledge_result=knowledge, route="hybrid"
    )

    def kept(reasoning):
        cause = {
            "statement": "可能与客户流失有关",
            "reasoning": reasoning,
            "fact_ids": ["fact-1", "fact-2"],
            "citation_chunk_ids": [7],
        }
        draft = InferenceDraft(hypotheses=[cause])
        return attach_inferences(report, draft).hypotheses

    assert kept("华东销售额为 1847604.72")
    assert not kept("华东销售额为 1992766.92")
