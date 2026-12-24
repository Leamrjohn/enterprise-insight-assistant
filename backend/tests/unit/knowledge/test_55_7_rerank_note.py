"""Decision 55 item 7 (user #2132): a reranker failure keeps the retrieval
order, and the report says so in a note that does not make it partial."""

import pytest
from app.modules.analysis.agent_protocol import AgentInput
from app.modules.analysis.tool_protocol import ToolInput, ToolOutput
from app.modules.knowledge.agent import KnowledgeAgent
from app.modules.reporting.reviewer_agent import ReviewerAgent
from app.modules.reporting.schemas import FinalAnalysisReport, has_gaps
from app.tool_service import server
from tests.unit.knowledge.test_support_check import ANSWER, _Gateway, _ReadyTool


def test_the_tool_service_search_keeps_working_when_rerank_fails() -> None:
    server._rag_tool.cache_clear()
    try:
        assert server._rag_tool()._degrade_on_rerank_failure is True
    finally:
        server._rag_tool.cache_clear()


class _DegradedTool(_ReadyTool):
    def execute(self, input: ToolInput) -> ToolOutput:
        output = super().execute(input)
        return ToolOutput(success=True, data={**(output.data or {}), "degraded": True})


@pytest.mark.parametrize(
    ("tool", "expected"), [(_DegradedTool, ["rerank"]), (_ReadyTool, None)]
)
def test_the_knowledge_agent_records_a_degraded_search(tool, expected) -> None:
    output = KnowledgeAgent(
        rag_tool=tool(), gateway=_Gateway(ANSWER), support_check=False
    ).run(AgentInput(question="上限是多少？", user_id=1, context={"company_id": 1}))
    assert output.evidence
    assert (output.attempts or {}).get("degraded") == expected


def _report(degraded: bool) -> dict:
    knowledge = {
        "status": "ready",
        "answer": "差旅报销标准为每天 300 元。",
        "evidences": [
            {"chunk_id": 42, "document_id": 1, "content": "差旅报销标准为每天 300 元。"}
        ],
        "attempts": {"degraded": ["rerank"]} if degraded else {},
    }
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
    return report


def test_the_report_notes_the_missing_rerank_without_turning_partial() -> None:
    plain, degraded = _report(False), _report(True)
    codes = [item["code"] for item in degraded["limitations"]]
    assert "documents_not_reranked" in codes
    assert "documents_not_reranked" not in [i["code"] for i in plain["limitations"]]
    note = [i for i in degraded["limitations"] if i not in plain["limitations"]]
    assert len(note) == 1 and not has_gaps(note)  # a note, not a gap
    assert degraded["document_findings"] == plain["document_findings"]
