"""W0-5: a support check the model service could not finish keeps the answer and
its citations, on the fixed route and on the tool route; a task stop still stops."""

import json

import pytest
from app.core.exceptions import PermanentModelError, RetryableModelError
from app.modules.analysis.agent_protocol import AgentInput
from app.modules.knowledge.agent import KnowledgeAgent
from app.modules.knowledge.tool_agent import ToolCallingKnowledgeAgent
from app.modules.runtime.model_governance import ModelBudgetExceeded, ModelCallCancelled
from app.modules.runtime.tool_loop import LoopLimits
from tests.unit.knowledge.test_tool_calling_knowledge_agent import (
    _Rag,
    _ready,
    _Scripted,
    _submit,
)

ANSWER = "退货需要主管审批。"
WRITTEN = json.dumps(
    {"answer": ANSWER, "citations": [{"chunk_id": 7}]}, ensure_ascii=False
)


class _CheckFails(_Scripted):
    """Writes the answer, then every later plain call (the check) raises."""

    def __init__(self, error, *, answers):
        super().__init__([_submit()])
        self.error = error
        self.answers = list(answers)

    def chat(self, prompt, system_prompt=None, *, json_mode=False):
        if self.answers:
            return self.answers.pop(0)
        raise self.error


def _run(route, error):
    rag = _Rag(_ready())
    if route == "fixed":
        agent = KnowledgeAgent(
            rag_tool=rag,
            gateway=_CheckFails(error, answers=[WRITTEN]),
            support_check=True,
        )
    else:
        agent = ToolCallingKnowledgeAgent(
            rag_tool=rag,
            gateway=_CheckFails(error, answers=[]),
            support_check=True,
            limits=LoopLimits(backoff_seconds=0),
        )
    return agent.run(
        AgentInput(question="退货流程？", user_id=1, context={"company_id": 3})
    )


@pytest.mark.parametrize("route", ["fixed", "tools"])
@pytest.mark.parametrize(
    "error",
    [
        RetryableModelError("down"),
        PermanentModelError("bad request"),
        ModelBudgetExceeded("the gateway's retry was refused"),
    ],
)
def test_the_answer_and_its_citations_stay_unverified(route, error):
    output = _run(route, error)
    assert output.success
    assert output.answer == ANSWER
    assert [item["chunk_id"] for item in output.evidence] == [7]
    assert output.error_code == "knowledge_support_unverified"


@pytest.mark.parametrize("route", ["fixed", "tools"])
def test_a_cancelled_task_still_stops(route):
    with pytest.raises(ModelCallCancelled):
        _run(route, ModelCallCancelled("task cancelled"))
