from app.modules.reporting.reviewer_agent import _validate_final_answer

DATA = {
    "status": "ready",
    "evidence": [{"purpose": "查询销售额", "columns": ["销售额"], "rows": [[100]]}],
}


def _validate(answer: str):
    return _validate_final_answer(
        answer=answer,
        question="销售额是多少？",
        asked="",
        user_id=1,
        data_result=DATA,
        knowledge_evidences=[],
        citation_validator=lambda *a, **k: (True, []),
    )


def test_citation_without_any_document_evidence_blocks_publication():
    valid, details = _validate("销售额为 100 [来源：999999]")

    assert valid is False
    assert details["citations_valid"] is False
    assert details["invalid_citation_ids"] == [999999]


def test_chunk_id_form_is_caught_too():
    _, details = _validate("销售额为 100（chunk_id: 42）")

    assert details["invalid_citation_ids"] == [42]


def test_answer_without_citations_still_passes_the_citation_check():
    _, details = _validate("销售额为 100")

    assert details["citations_valid"] is True
