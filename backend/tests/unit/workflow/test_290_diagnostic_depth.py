"""Issue #290: code marks a question that asks why as diagnostic, on the plan that
is followed, so what depends on it happens in a run and not only in unit tests."""

import json
from pathlib import Path

import pytest
from app.core.settings import get_settings
from app.modules.analysis.agent_protocol import AgentOutput
from app.modules.analysis.planner import planning
from app.modules.reporting import semantic_review_service
from app.modules.workflow.orchestration import graph
from app.modules.workflow.orchestration.nodes import planner, reviewer
from tests.unit.reporting.test_w23_inference_writer import (
    BOTH_FINE,
    DATA,
    UNCITED,
    _draft,
)
from tests.unit.workflow.test_worker_terminal_result import (
    FakeDb,
    FakeTaskRecord,
    _save,
)

WHY = "华东区2025年8月销售额为什么变化？"
CASSETTES = Path(__file__).parents[2] / "fixtures" / "evaluation_routing"


def _plan(kind="business_cause", question=WHY, **changes) -> dict:
    return {
        "action": "analyze",
        "route": "data_only",
        "reason": "需要经营数据。",
        "clarification_question": None,
        "response_message": None,
        "resolved_question": question,
        "intent": {"kind": kind, "required_capabilities": ["销售额"]},
        **changes,
    }


REFUSED = _plan(
    action="refuse",
    route=None,
    resolved_question=None,
    intent=None,
    response_message="无法处理。",
)


@pytest.fixture
def switch(monkeypatch):
    def turn(depth: bool, inference: bool = False) -> None:
        settings = get_settings().model_copy(
            update={
                "diagnostic_depth_enabled": depth,
                "inference_writer_enabled": inference,
            }
        )
        monkeypatch.setattr(planner, "runtime_settings", lambda: settings)
        monkeypatch.setattr(reviewer, "runtime_settings", lambda: settings)

    return turn


@pytest.mark.parametrize(
    ("question", "plan", "expected"),
    [
        (WHY, _plan(), "diagnostic"),
        # The words may be in either text: "那华北呢？" is resolved to a why-question.
        ("那华北呢？", _plan(), "diagnostic"),
        ("诊断一下华东区8月的经营情况", _plan(question="华东区8月经营"), "diagnostic"),
        ("算出超预算的金额", _plan(question="算出超预算的金额"), "point"),
        ("纪要里提了哪些原因？", _plan("document_question"), "point"),
        (WHY, _plan("business_metric"), "point"),
        (WHY, REFUSED, "point"),
        (WHY, _plan("business_metric", analysis_depth="diagnostic"), "diagnostic"),
    ],
)
def test_both_the_intent_and_the_words_are_needed(
    switch, question, plan, expected
) -> None:
    switch(True)
    assert (
        planner._with_depth(question, plan).get("analysis_depth", "point") == expected
    )
    switch(False)
    assert planner._with_depth(question, plan) == plan


def test_recorded_plans_that_ask_no_cause_stay_as_they_are(switch) -> None:
    """The model calls these questions causes too; only one, asked twice, is about a cause."""
    switch(True)
    causes, marked = set(), set()
    for name in ("cassettes_heldout_v1", "cassettes_memory_help_v1"):
        for path in (CASSETTES / name).glob("*.json"):
            plan = json.loads(
                json.loads(path.read_text(encoding="utf-8"))["response"],
            )
            question = plan.get("resolved_question") or ""
            if (plan.get("intent") or {}).get("kind") == "business_cause":
                causes.add(question)
            if planner._with_depth(question, plan) != plan:
                marked.add(question)
    assert len(causes) == 8
    assert len(marked) == 2 and all("爆仓" in question for question in marked)


class _Gateway:
    """One model behind every prompt of a run, answering in order."""

    def __init__(self, *responses) -> None:
        self.responses = list(responses)
        self.prompts: list[str] = []

    def chat(self, prompt, system_prompt=None, *, json_mode=False):
        self.prompts.append(prompt)
        return json.dumps(self.responses.pop(0), ensure_ascii=False)


def _run(monkeypatch, *responses, semantic_review=True, question=WHY):
    """The whole graph and the save after it; only the SQL step is canned."""
    gateway = _Gateway(*responses)
    monkeypatch.setattr(planning, "get_model_gateway", lambda: gateway)
    monkeypatch.setattr(semantic_review_service, "get_model_gateway", lambda: gateway)
    monkeypatch.setattr(graph, "data_node", lambda _state: {"data_result": DATA})
    monkeypatch.setattr(graph, "workflow", graph.build_workflow().compile())
    result = graph.run_analysis(
        question, user_id=7, semantic_review_enabled=semantic_review
    )
    record = FakeTaskRecord()
    record.question = question
    _save(FakeDb(), record, result, monkeypatch)
    assert not gateway.responses
    return record.result_data, gateway


SUPPORTED = {
    "verdict": "supported",
    "reason": "证据支持。",
    "hypothesis_verdict": "none",
}


def test_a_why_question_gets_what_to_check_and_a_report(monkeypatch, switch) -> None:
    switch(True, inference=True)
    saved, gateway = _run(monkeypatch, _plan(), _plan(), _draft([UNCITED]), BOTH_FINE)
    assert (saved["render_mode"], saved["render_reason"]) == (
        "report",
        "auto_diagnostic",
    )
    # Only figures were read, so nothing says why: no cause, only what to check.
    assert saved["report"]["hypotheses"] == []
    assert [r["kind"] for r in saved["report"]["recommendations"]] == ["direction"]
    # The plan review reads the same plan as with the switch off.
    proposed = json.loads(gateway.prompts[1])["proposed_plan"]
    assert proposed["analysis_depth"] == "point"


def test_without_the_inference_switch_only_the_display_changes(
    monkeypatch, switch
) -> None:
    switch(True)
    saved, _ = _run(monkeypatch, _plan(), _plan(), SUPPORTED)
    assert saved["render_reason"] == "auto_diagnostic"
    assert saved["report"]["hypotheses"] == []


def test_off_leaves_the_run_as_it_was(monkeypatch, switch) -> None:
    switch(False, inference=True)
    saved, _ = _run(monkeypatch, _plan(), _plan(), SUPPORTED)
    assert saved["plan"]["analysis_depth"] == "point"
    assert saved["render_mode"] == "answer"
    assert saved["report"]["hypotheses"] == []


def test_a_review_that_changes_the_intent_decides(monkeypatch, switch) -> None:
    switch(True, inference=True)
    saved, _ = _run(monkeypatch, _plan(), _plan("business_metric"), SUPPORTED)
    assert saved["plan"]["analysis_depth"] == "point"
    assert saved["render_mode"] == "answer"


def test_with_reviews_off_the_planner_node_marks_it(monkeypatch, switch) -> None:
    switch(True)
    saved, _ = _run(monkeypatch, _plan(), semantic_review=False)
    assert saved["render_reason"] == "auto_diagnostic"


@pytest.mark.parametrize("tools", [False, True])
def test_a_replan_and_the_tool_route_are_marked_too(monkeypatch, switch, tools) -> None:
    switch(True)

    class Planned:
        def __init__(self, **_kwargs) -> None: ...

        def run(self, _input) -> AgentOutput:
            return AgentOutput(success=True, plan=_plan())

    used = "ToolCallingPlannerAgent" if tools else "PlannerAgent"
    monkeypatch.setattr(planner, used, Planned)
    monkeypatch.setattr(planner, "model_tools_enabled", lambda _company: tools)
    monkeypatch.setattr(planner, "build_toolset", lambda *_args: None)
    step = planner._planner_node(
        {
            "question": WHY,
            "user_id": 7,
            "routing_feedback": {"target": "planner", "reason": "validation_failure"},
            "tool_runtime": object() if tools else None,
            "semantic_review_enabled": False,
        }  # type: ignore[typeddict-item]
    )
    assert step.update["plan"]["analysis_depth"] == "diagnostic"
