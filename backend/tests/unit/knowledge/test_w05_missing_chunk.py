"""W0-5: a cited chunk missing from the retrieved set is skipped, not a crash."""

from app.modules.analysis.agent_protocol import AgentInput
from app.modules.knowledge.agent import KnowledgeAgent
from app.modules.knowledge.schemas import RetrievalBrief


def test_a_missing_chunk_is_skipped():
    agent = KnowledgeAgent(support_check=False)
    out = agent._cited_output(
        input=AgentInput(question="条款？", user_id=7, context={}),
        gateway=None,
        answer="续约一年。",
        cited_chunk_ids=[42, 43],
        evidences=[
            {"chunk_id": 42, "document_id": 1, "content": "续约一年。", "score": 1.0}
        ],
        validity_window=[],
        brief=RetrievalBrief(question="条款？"),
        attempts={},
    )
    assert [item["chunk_id"] for item in out.evidence] == [42]
