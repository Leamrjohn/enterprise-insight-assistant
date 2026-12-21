"""N-14 (5% rounding cap) and 提前-3 (5千 from documents, book titles)."""

import pytest
from app.modules.reporting.citation_patterns import (
    has_loose_citation,
    has_unparsed_citation,
)
from app.modules.reporting.numeric_validation import numbers_backed_by, validate_numbers


@pytest.mark.parametrize(
    "answer, source",
    [
        ("销售额约1亿元", "销售额为5000万元"),
        ("平均1次", "平均0.5次"),
        ("销售额1亿", "销售额1.49亿"),
    ],
)
def test_rounding_cannot_hide_a_wrong_number(answer, source):
    assert not numbers_backed_by(answer, [source])


@pytest.mark.parametrize(
    "answer, source", [("销售额1.2亿", "销售额1.23亿"), ("增长12.3%", "0.1234")]
)
def test_ordinary_rounding_still_passes(answer, source):
    assert numbers_backed_by(answer, [source])


def test_a_thousand_copied_from_a_document_passes_and_its_unit_is_checked():
    document = [{"content": "单次报销上限为5千元"}]
    assert validate_numbers("上限为5千元", None, knowledge_evidences=document)[0]
    assert not validate_numbers("上限为5万元", None, knowledge_evidences=document)[0]


@pytest.mark.parametrize(
    "text", ["根据《2025年资料管理办法》第3条", "详见《差旅文档2号》"]
)
def test_a_book_title_is_not_a_citation(text):
    assert not has_unparsed_citation(text) and not has_loose_citation(text)


@pytest.mark.parametrize("text", ["《来源：12》", "《引用12》"])
def test_a_marker_inside_book_marks_is_still_caught(text):
    assert has_unparsed_citation(text)


@pytest.mark.parametrize(
    "answer, source",
    [("增长率为0.0%", "增长率0.04%"), ("差额0.0元", "差额0.04元")],
)
def test_a_zero_with_decimals_rounds_like_any_other_number(answer, source):
    # Review #2058 4A: the relative error of 0.0 against 0.04 is always 100%.
    assert numbers_backed_by(answer, [source])


def test_a_bare_zero_still_needs_the_relative_check():
    assert not numbers_backed_by("差额0元", ["差额0.4元"])


def test_a_marker_anywhere_inside_book_marks_is_caught():
    # Review #2058 4B.
    text = "详见《管理办法（来源：12）》"
    assert has_unparsed_citation(text) or has_loose_citation(text)


def test_an_english_title_containing_source_letters_is_a_title():
    assert not has_loose_citation("参见《Resource Guide 2025》第2版")
