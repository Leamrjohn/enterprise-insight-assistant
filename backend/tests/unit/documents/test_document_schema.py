import pytest
from app.modules.documents.schemas import (
    DocumentCreate,
    DocumentOut,
    DocumentUpdate,
)
from pydantic import ValidationError


def test_document_out_allows_none_content():

    document_out = DocumentOut(
        id=1,
        uploaded_by_user_id=7,
        name="pending.pdf",
        content=None,
        source="upload",
        status="failed",
        error_message="无法解析文档",
    )
    assert document_out.content is None
    assert document_out.error_message == "无法解析文档"


@pytest.mark.parametrize("model", [DocumentCreate, DocumentUpdate])
@pytest.mark.parametrize(
    ("field", "limit"), [("name", 255), ("source", 500), ("content", 500_000)]
)
def test_document_input_has_a_length_limit(model, field, limit):
    values = {"name": "制度", "content": "正文", "source": "upload"}
    model(**{**values, field: "字" * limit})
    model(**{**values, field: "\u200b" + ("字" * limit)})
    with pytest.raises(ValidationError):
        model(**{**values, field: "字" * (limit + 1)})


@pytest.mark.parametrize("model", [DocumentCreate, DocumentUpdate])
def test_document_input_strips_invisible_chars_and_preserves_formatting(model):
    doc = model(
        name="\ufeff2025\u200b年制度\x00\u202e",
        content="第一条\t报销标准，\n第二条\r\n上限１００元（￥100）：\x00\u200b\u2060有效。",
        source="manual\u200b\x00",
    )
    assert doc.name == "2025年制度"
    assert doc.content == "第一条\t报销标准，\n第二条\r\n上限１００元（￥100）：有效。"
    assert doc.source == "manual"


@pytest.mark.parametrize("model", [DocumentCreate, DocumentUpdate])
@pytest.mark.parametrize(
    "blank_content",
    [
        "\u200b",
        "\ufeff\x00\u202e\u2060",
        "\u3164\u2800\uffa0\u115f\u1160\u034f",
        " \u200b\n\t ",
        " \x0b\x0c\x85 ",
    ],
)
def test_document_content_cannot_be_only_invisible_chars(model, blank_content):
    with pytest.raises(ValidationError):
        model(name="制度", content=blank_content, source="upload")
