"""Decision 55 item 8: an answer whose support check could not finish is kept,
marked unverified, and the report says so (user #2121/#2126)."""

import pytest
from app.modules.analysis.agent_protocol import AgentInput
from app.modules.reporting.reviewer_agent import ReviewerAgent
from app.modules.reporting.schemas import FinalAnalysisReport, has_gaps


@pytest.mark.parametrize("error_code", ["knowledge_support_unverified", None])
def test_unverified_answer_is_published_partial_with_its_limitation(error_code) -> None:
    knowledge = {
        "status": "ready",
        "answer": "差旅报销标准为每天 300 元。",
        "evidences": [
            {"chunk_id": 42, "document_id": 1, "content": "差旅报销标准为每天 300 元。"}
        ],
    }
    if error_code:
        knowledge["error_code"] = error_code
    result = ReviewerAgent(
        citation_validator=lambda *args, **kwargs: (True, []),
    ).run(
        AgentInput(
            question="差旅报销标准是多少？",
            user_id=7,
            context={
                "semantic_review_enabled": False,
                "plan": {"route": "knowledge_only"},
                "data_result": {"status": "not_run", "evidence": []},
                "knowledge_result": knowledge,
            },
        )
    )

    report = result.evidence[0]["report"]
    FinalAnalysisReport.model_validate(report)
    codes = [item["code"] for item in report["limitations"]]
    assert report["document_findings"]  # the answer is kept either way
    if error_code:
        assert has_gaps(report["limitations"])
        assert "knowledge_support_unverified" in codes
    else:
        assert "knowledge_support_unverified" not in codes
