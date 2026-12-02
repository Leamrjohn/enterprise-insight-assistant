from unittest.mock import MagicMock

import pytest
from app.modules.reporting import citation_validation
from app.modules.reporting.numeric_validation import validate_numbers


@pytest.mark.parametrize(
    "label", ["chunk_id 139", "chunk_id:139", "chunk_id：139", "[来源:139]"]
)
def test_citation_label_is_not_a_business_number(label):
    source = [{"chunk_id": 139, "content": "工单 48 件。"}]
    assert validate_numbers(
        f"{label} 记录工单 48 件。", None, knowledge_evidences=source
    ) == (True, [])
    assert (
        validate_numbers(
            f"{label} 记录工单 999 件。", None, knowledge_evidences=source
        )[0]
        is False
    )


@pytest.mark.parametrize(
    "label", ["chunk_id 999", "chunk_id:999", "chunk_id：999", "[来源:999]"]
)
def test_unretrieved_citation_is_rejected_without_database(monkeypatch, label):
    session = MagicMock(
        side_effect=AssertionError("must reject before database access")
    )
    monkeypatch.setattr(citation_validation, "SessionLocal", session)
    assert citation_validation.validate_citations(
        label, 7, allowed_chunk_ids={139}
    ) == (False, [999])
    session.assert_not_called()


@pytest.mark.parametrize(
    "chunk_exists,document_visible", [(False, False), (True, False), (True, True)]
)
def test_plain_citation_requires_a_chunk_whose_document_is_visible(
    monkeypatch, chunk_exists, document_visible
):
    db = MagicMock()
    rows = [(139, 5)] if chunk_exists else []
    db.query.return_value.filter.return_value.all.return_value = rows
    monkeypatch.setattr(citation_validation, "SessionLocal", lambda: db)
    tenant_scope = MagicMock()
    monkeypatch.setattr(citation_validation, "set_tenant_scope", tenant_scope)
    seen = {}

    def visible(_db, *, company_id, user_id, document_ids):
        seen.update(company_id=company_id, user_id=user_id, ids=document_ids)
        return {5} if document_visible else set()

    monkeypatch.setattr(citation_validation, "visible_document_ids", visible)
    expected = (True, []) if chunk_exists and document_visible else (False, [139])
    assert (
        citation_validation.validate_citations(
            "chunk_id 139", 7, company_id=112, allowed_chunk_ids={139}
        )
        == expected
    )
    tenant_scope.assert_called_once_with(db, 112)
    # The task's company and the shared visibility rule decide (audit 4).
    assert seen == {
        "company_id": 112,
        "user_id": 7,
        "ids": {5} if chunk_exists else set(),
    }
    db.close.assert_called_once()


def test_citation_without_the_task_company_is_rejected_without_database(
    monkeypatch,
):
    session = MagicMock(side_effect=AssertionError("must not guess a company"))
    monkeypatch.setattr(citation_validation, "SessionLocal", session)
    assert citation_validation.validate_citations(
        "chunk_id 139", 7, allowed_chunk_ids={139}
    ) == (False, [139])
    session.assert_not_called()


@pytest.mark.parametrize(
    "text", ["chunk_id 139.5", "chunk_id 139%", "other_chunk_id 139", "chunk_id 139abc"]
)
def test_non_integer_or_embedded_labels_are_not_exempt_from_number_validation(text):
    assert (
        validate_numbers(text, None, knowledge_evidences=[{"content": "48"}])[0]
        is False
    )
