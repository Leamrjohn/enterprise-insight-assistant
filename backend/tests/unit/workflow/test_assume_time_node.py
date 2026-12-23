"""T9c: the Planner node assumes a low-impact missing time instead of asking back."""

from __future__ import annotations

import pytest
from app.modules.analysis.agent_protocol import AgentOutput
from app.modules.analysis.tool_protocol import ToolOutput
from app.modules.workflow.orchestration import nodes as workflow_nodes

CLARIFY = {
    "action": "needs_clarification",
    "route": None,
    "reason": "缺少时间范围",
    "clarification_question": "请补充时间范围。",
    "clarification": {"missing_slots": ["time_range"], "examples": ["2025年"]},
    "response_message": None,
    "resolved_question": None,
    "intent": None,
    "evaluation_scope": None,
}
ANALYZE = {
    **CLARIFY,
    "action": "analyze",
    "route": "data_only",
    "clarification_question": None,
    "clarification": None,
    "resolved_question": "2025年10月至12月哪类产品的利润最低？",
    "evaluation_scope": {"entities": [], "period": "2025-10 to 2025-12"},
}
FRESH = ToolOutput(success=True, data={"metrics": [{"latest": "2025-12-31"}]})


def _run(monkeypatch, question, second=ANALYZE, freshness=FRESH, **state):
    contexts: list[dict] = []
    replies = iter([CLARIFY, second])

    class FakePlanner:
        def run(self, input):
            contexts.append(input.context)
            plan = next(replies)
            return AgentOutput(success=plan is not None, plan=plan, attempts={})

    class FakeTools:
        def call(self, name, _params):
            assert name == "data_freshness"
            return freshness

    monkeypatch.setattr(workflow_nodes.planner, "PlannerAgent", FakePlanner)
    monkeypatch.setattr(
        workflow_nodes.planner, "build_toolset", lambda node, _s: FakeTools()
    )
    result = workflow_nodes.planner_node(
        {"question": question, "user_id": 1, "tool_runtime": object(), **state}
    )
    return result, contexts


def test_low_impact_missing_time_is_assumed_and_planned_again(monkeypatch):
    result, contexts = _run(monkeypatch, "哪类产品的利润最拖后腿？")
    assert result["plan"]["action"] == "analyze"
    [assumption] = result["assumptions"]
    assert assumption["period"] == "2025-10 to 2025-12"
    assert contexts[1]["feedback"]["time_assumption"]["period"] == "2025-10 to 2025-12"


@pytest.mark.parametrize(
    ("question", "kwargs"),
    [
        ("华东区销售额是多少？", {}),  # R4: one number keeps asking
        ("哪类产品的利润最拖后腿？", {"freshness": ToolOutput(success=False)}),
        ("哪类产品的利润最拖后腿？", {"second": CLARIFY}),  # replan asked again
        ("哪类产品的利润最拖后腿？", {"second": None}),  # replan did not fit (W1-1)
    ],
)
def test_otherwise_the_question_goes_back_to_the_user(monkeypatch, question, kwargs):
    result, _ = _run(monkeypatch, question, **kwargs)
    assert result["plan"]["action"] == "needs_clarification"
    assert result["assumptions"] == []


def test_repair_rounds_never_assume(monkeypatch):
    result, contexts = _run(
        monkeypatch, "哪类产品的利润最拖后腿？", routing_feedback={"target": "planner"}
    )
    assert len(contexts) == 1
    assert result["assumptions"] == []


def test_an_empty_table_asks_with_the_reason(monkeypatch):
    # 提前-2: the question says which data is empty instead of a bare ask.
    empty = ToolOutput(
        success=True,
        data={"metrics": [{"name": "利润", "latest": None, "time_column": "x.d"}]},
    )
    result, _ = _run(monkeypatch, "哪类产品的利润最拖后腿？", freshness=empty)
    assert result["plan"]["action"] == "needs_clarification"
    assert "利润的数据暂无记录" in result["plan"]["clarification_question"]
