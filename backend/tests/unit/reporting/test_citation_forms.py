import pytest
from app.modules.reporting.citation_patterns import citation_ids
from app.modules.reporting.numeric_validation import validate_numbers
from app.modules.reporting.reviewer_agent import _validate_final_answer

DATA = {
    "status": "ready",
    "evidence": [{"purpose": "查询销售额", "columns": ["销售额"], "rows": [[100]]}],
}

# The citation number equals a data value on purpose: the number check then passes,
# so only citation parsing can stop the answer.
DISGUISED = [
    "销售额为 100 【来源：100】",
    "销售额为 100 [来源：100, 100]",
    "销售额为 100 (chunk_id=100)",
    "销售额为 100 [source: 100]",
    "销售额为 100 [来源：#100]",
    "销售额为 100 （引用：100）",
    "销售额为 100 [Source: 100]",
    "销售额为 100 [CHUNK_ID: 100]",
    "销售额为 100 ［来源：100］",
    "销售额为 100 〔来源：100〕",
    "销售额为 100 [ 来源 ： 100 ]",
    "销售额为 100 [来源：\n100]",
    "销售额为 100 [来源：第100段]",
    "销售额为 100 [来源：100-102]",
    "销售额为 100 [来\u200b源：100]",
    "销售额为 100 chunk_id=100",
    "销售额为 100 {来源：100}",
    "销售额为 100 <来源：100>",
    "销售额为 100 「来源：100」",
    "销售额为 100 《来源：100》",
    "销售额为 100 〈来源：100〉",
    "销售额为 100 ｛来源：100｝",
    "销售额为 100 〖来源：100〗",
    "销售额为 100 [来源：文档100]",
    "销售额为 100 [来源：文档 100]",
    "销售额为 100 [来源：资料#100]",
    "销售额为 100 [来源：编号100]",
    "销售额为 100 [来源：no.100]",
    "销售额为 100 [来源：(100)]",
    "销售额为 100 [来源](100)",
    "销售额为 100 [ref: 100]",
    "销售额为 100 [出处：100]",
    "销售额为 100 [文档100]",
    "销售额为 100 [doc 100]",
    "销售额为 100 [來源：100]",
]


@pytest.mark.parametrize("answer", DISGUISED)
def test_disguised_citation_without_documents_blocks_publication(answer):
    valid, details = _validate_final_answer(
        answer=answer,
        question="销售额是多少？",
        asked="",
        user_id=1,
        data_result=DATA,
        knowledge_evidences=[],
        citation_validator=None,
    )
    assert details["citations_valid"] is False
    assert valid is False


@pytest.mark.parametrize(
    ("text", "ids"),
    [
        ("[来源：12]", [12]),
        ("【来源：12】", [12]),
        ("[来源：12, 13]", [12, 13]),
        ("[来源：12，13、14]", [12, 13, 14]),
        ("(chunk_id=7)", [7]),
        ("chunk_id: 8", [8]),
        ("[source: 5]", [5]),
        ("[来源：#9]", [9]),
        ("（引用：3）", [3]),
    ],
)
def test_every_citation_form_yields_all_its_ids(text, ids):
    assert citation_ids(f"结论成立 {text}。") == ids


@pytest.mark.parametrize(
    "answer",
    [
        "数据来源：ERP 系统，销售额为 100",
        "销售额为 100（同比增长 100%）",
        "销售额为 100",
    ],
)
def test_ordinary_answers_have_no_citations(answer):
    assert citation_ids(answer) == []


def test_number_check_ignores_numbers_inside_any_citation_form():
    valid, _ = validate_numbers(
        "销售额为 100 【来源：12】[来源：13, 14]", DATA, knowledge_evidences=[]
    )
    assert valid is True


@pytest.mark.parametrize(
    "answer",
    [
        "销售额为 100（参考：去年同期 100）",
        "销售额为 100（docker 部署 100 台）",
        "销售额为 100（doctor 100）",
        "销售额为 100（reference 100）",
        "销售额为 100（prefer 100）",
        "销售额为 100（references: 100）",
        "销售额为 100(source of growth: 100 products)",
        "销售额为 100（同比增长 100%）",
        "数据来源：ERP 系统，销售额为 100",
    ],
)
def test_ordinary_data_answers_are_not_refused_as_citations(answer):
    _, details = _validate_final_answer(
        answer=answer,
        question="销售额是多少？",
        asked="",
        user_id=1,
        data_result=DATA,
        knowledge_evidences=[],
        citation_validator=None,
    )
    assert details["citations_valid"] is True


# A real citation must not let a disguised one in another bracket through.
@pytest.mark.parametrize(
    "fake",
    [
        "{来源：100}",
        "<来源：100>",
        "「来源：100」",
        "《来源：100》",
        "〈来源：100〉",
        "｛来源：100｝",
        "〖来源：100〗",
        "[来源](100)",
        "{来源：文档100}",
        "[doc100]",
        "[ref: 100]",
        "[来源：资料#100]",
    ],
)
def test_disguised_citation_next_to_a_valid_one_blocks_publication(fake):
    valid, details = _validate_final_answer(
        answer=f"销售额100[来源: 1]，另见{fake}",
        question="销售额是多少？",
        asked="",
        user_id=1,
        data_result=DATA,
        knowledge_evidences=[{"chunk_id": 1, "content": "销售额 100"}],
        citation_validator=lambda *_args, **_kwargs: (True, [1]),
    )
    assert details["citations_valid"] is False
    assert valid is False


@pytest.mark.parametrize(
    "answer",
    [
        "销售额100[来源: 1]（资料来源：公司年报）",
        # Document codes seen in real published answers.
        "销售额100[来源: 1]，《供应商年度评估报告》（DOC-SE-0015，报告日期2025年7月）",
        "销售额100[来源: 1]，《库存物流简报》（operations/DOC-IV-0003，2025年8月5日发布）",
    ],
)
def test_document_titles_and_codes_next_to_a_valid_citation_are_not_refused(answer):
    _, details = _validate_final_answer(
        answer=answer,
        question="销售额是多少？",
        asked="",
        user_id=1,
        data_result=DATA,
        knowledge_evidences=[{"chunk_id": 1, "content": "销售额 100"}],
        citation_validator=lambda *_args, **_kwargs: (True, [1]),
    )
    assert details["citations_valid"] is True
