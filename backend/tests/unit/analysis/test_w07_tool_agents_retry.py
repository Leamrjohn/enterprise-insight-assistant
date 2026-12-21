"""W0-7 follow-up (antigravity #2002): when the tool loop stops on a transient
model error with nothing in hand, the data, planner and knowledge agents hand
it to the task retry instead of calling the same model again on the fixed
route."""

import pytest
from app.core.exceptions import RetryableModelError
from app.modules.analysis.data import tool_agent as data_module
from app.modules.analysis.planner import tool_agent as planner_module
from app.modules.knowledge import tool_agent as knowledge_module
from app.modules.runtime.tool_loop import LoopResult
from tests.unit.analysis import test_planner_tool_agent as planner_tests
from tests.unit.analysis import test_tool_calling_data_agent as data_tests
from tests.unit.knowledge import test_tool_calling_knowledge_agent as knowledge_tests


def _transient(*_a, **_k):
    return LoopResult(stop_reason="model_retryable_error")


class _NoCall:
    """Any model call on the fixed route fails the test."""

    def __getattr__(self, name):
        raise AssertionError(f"the fixed route called the model ({name})")


def test_the_data_agent_hands_it_to_the_task_retry(monkeypatch):
    monkeypatch.setattr(data_module, "run_tool_loop", _transient)
    agent = data_tests._agent(_NoCall(), data_tests._SqlTool([data_tests._ok()]))
    with pytest.raises(RetryableModelError):
        agent.run(data_tests._input())


def test_the_planner_hands_it_to_the_task_retry(monkeypatch):
    monkeypatch.setattr(planner_module, "run_tool_loop", _transient)
    with pytest.raises(RetryableModelError):
        planner_tests._run(planner_tests._agent(_NoCall()))


def test_the_knowledge_agent_hands_it_to_the_task_retry(monkeypatch):
    monkeypatch.setattr(knowledge_module, "run_tool_loop", _transient)
    rag = knowledge_tests._Rag(knowledge_tests._ready(knowledge_tests._evidence()))
    with pytest.raises(RetryableModelError):
        knowledge_tests._agent(rag, _NoCall()).run(knowledge_tests._input())
