"""W0-5: an unverified document answer whose semantic review also hits an outage
goes back to the worker retry only when nothing else could be published."""

import pytest
from app.core.exceptions import PermanentModelError, RetryableModelError
from app.modules.analysis.agent_protocol import AgentInput
from app.modules.reporting.reviewer_agent import ReviewerAgent
from app.modules.reporting.schemas import has_gaps

READY = {
    "status": "ready",
    "evidence": [{"purpose": "查询销售额", "columns": ["销售额"], "rows": [[100]]}],
}


class _ReviewDown:
    def __init__(self, error):
        self.error = error

    def review_evidence(self, **_kwargs):
        raise self.error


def _review(route, data_result, error, code="knowledge_support_unverified"):
    return ReviewerAgent(
        _ReviewDown(error), citation_validator=lambda *_a, **_k: (True, [])
    ).run(
        AgentInput(
            question="差旅标准是多少？",
            user_id=7,
            context={
                "semantic_review_enabled": True,
                "plan": {"route": route},
                "data_result": data_result,
                "knowledge_result": {
                    "status": "ready",
                    "answer": "每天 300 元。",
                    "evidences": [
                        {"chunk_id": 42, "document_id": 1, "content": "每天 300 元。"}
                    ],
                    "error_code": code,
                },
            },
        )
    )


NOT_RUN = {"status": "not_run", "evidence": []}


def test_nothing_else_to_publish_goes_to_the_worker_retry():
    with pytest.raises(RetryableModelError):
        _review("knowledge_only", NOT_RUN, RetryableModelError("down"))


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (PermanentModelError("bad request"), "knowledge_support_unverified"),
        (RetryableModelError("down"), None),
    ],
)
def test_other_failures_still_withhold_the_unreviewed_answer(error, code):
    report = _review("knowledge_only", NOT_RUN, error, code).evidence[0]["report"]
    assert has_gaps(report["limitations"])
    assert report["document_findings"] == []


def test_confirmed_data_is_published_without_waiting():
    output = _review("hybrid", READY, RetryableModelError("down"))
    report = output.evidence[0]["report"]
    assert report["confirmed_facts"]
    assert report["document_findings"] == []
