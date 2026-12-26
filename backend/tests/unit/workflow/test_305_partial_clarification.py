"""#305: a question that is only partly clear gets the clear part answered, and one
question back about the rest.  Behind PARTIAL_CLARIFICATION_ENABLED."""

import json

import pytest
from app.core.settings import get_settings
from app.modules.analysis.agent_protocol import AgentInput, AgentOutput
from app.modules.analysis.planner import planner_agent, planning
from app.modules.analysis.planner.planner_agent import PlannerAgent
from app.modules.analysis.planner.planner_decision import PlannerDecision
from app.modules.analysis.planner.planning import UNCLEAR_PART_NOTE, PlanningService
from app.modules.reporting import semantic_review_service
from app.modules.reporting.semantic_review_service import SemanticReviewService
from app.modules.workflow import tasks
from app.modules.workflow.lifecycle.recovery import (
    RESUME_STATE_KEYS,
    recovery_decision_for_node,
)
from app.modules.workflow.orchestration.nodes import planner
from tests.unit.runtime.test_planner_context import RecordingGateway
from tests.unit.workflow.test_worker_terminal_result import (
    FakeDb,
    FakeTaskRecord,
    _save,
)

CLEAR = "2025年8月华东区销售额是多少"
VAGUE = "费用是多少"
QUESTION = f"{CLEAR}，另外{VAGUE}？"
PART = {"point": VAGUE, "missing_slots": ["time_range"]}
ASK = "另外，“费用是多少”这一部分没写清时间范围，这次没有回答。请补充时间范围。"


def _plan(**changes) -> dict:
    return {
        "action": "analyze",
        "route": "data_only",
        "reason": "测试",
        "clarification_question": None,
        "response_message": None,
        "resolved_question": CLEAR,
        "clarification": None,
        "intent": {"kind": "business_metric", "required_capabilities": ["销售额"]},
        "evaluation_scope": {"entities": ["华东"], "period": "2025-08"},
        **changes,
    }


ASK_BACK = _plan(
    action="needs_clarification",
    route=None,
    resolved_question=None,
    intent=None,
    evaluation_scope=None,
    clarification_question="请问要看哪个月？",
    clarification={"missing_slots": ["time_range"], "examples": []},
)


@pytest.fixture
def switch(monkeypatch):
    def turn(on: bool) -> None:
        settings = get_settings().model_copy(
            update={"partial_clarification_enabled": on}
        )
        monkeypatch.setattr(planning, "runtime_settings", lambda: settings)

    return turn


def _run_agent(*outputs: dict) -> tuple[AgentOutput, list[str]]:
    gateway = RecordingGateway([json.dumps(o, ensure_ascii=False) for o in outputs])
    agent = PlannerAgent(PlanningService(gateway=gateway, sleeper=lambda _s: None))
    result = agent.run(AgentInput(question=QUESTION, user_id=7))
    return result, [call["prompt"] for call in gateway.calls]


# --- planning -----------------------------------------------------------------


def test_with_the_switch_off_nothing_is_asked_nor_read(switch) -> None:
    switch(False)
    result, (prompt,) = _run_agent(_plan(unclear=PART))
    assert result.success and result.unclear is None
    assert prompt == planning.build_planning_user_prompt(QUESTION, None)
    # Not even a malformed one costs a repair call.
    result, prompts = _run_agent(_plan(unclear={"point": ""}))
    assert result.success and len(prompts) == 1


def test_the_part_left_out_comes_beside_the_plan(switch) -> None:
    switch(True)
    result, (prompt,) = _run_agent(_plan(unclear=PART))
    assert prompt.endswith(UNCLEAR_PART_NOTE)
    assert result.unclear == PART
    assert result.plan is not None
    assert "unclear" not in result.plan
    result, _ = _run_agent(_plan(unclear=None))
    assert result.success and result.unclear is None


def test_a_malformed_part_is_repaired_not_dropped(switch) -> None:
    switch(True)
    bad = _plan(unclear={"point": VAGUE, "missing_slots": ["预算"]})
    result, prompts = _run_agent(bad, _plan(unclear=PART))
    assert result.unclear == PART
    assert len(prompts) == 2 and prompts[1].endswith(UNCLEAR_PART_NOTE)


# --- the planner node ---------------------------------------------------------


def _node(monkeypatch, plan: dict, part: dict | None, **state) -> dict:
    class Planned:
        def run(self, _agent_input):
            decision = PlannerDecision.model_validate(plan)
            return AgentOutput(success=True, plan=decision.model_dump(), unclear=part)

    monkeypatch.setattr(planner, "PlannerAgent", Planned)
    return planner._planner_node(
        {"question": QUESTION, "user_id": 7, **state}  # type: ignore[typeddict-item]
    ).update


def test_the_answer_quotes_the_asker_and_the_report_does_not(monkeypatch) -> None:
    unclear = _node(monkeypatch, _plan(), PART)["unclear"]
    assert unclear["ask"] == ASK
    assert VAGUE not in unclear["message"] + unclear["next_step"]


def test_words_the_asker_did_not_write_are_not_quoted(monkeypatch) -> None:
    made_up = {"point": "华东费用下降30%的原因", "missing_slots": ["time_range"]}
    unclear = _node(monkeypatch, _plan(), made_up)["unclear"]
    assert "30%" not in unclear["ask"]
    assert unclear["ask"].startswith("另外，问题里还有一部分没写清时间范围")


def test_a_plan_without_a_part_leaves_the_state_as_it_was(monkeypatch) -> None:
    assert "unclear" not in _node(monkeypatch, _plan(), None)


def test_a_new_plan_keeps_the_part_but_a_question_back_does_not(monkeypatch) -> None:
    old = _node(monkeypatch, _plan(), PART)["unclear"]
    replan = {"routing_feedback": {"error_code": "x"}, "unclear": old}
    assert _node(monkeypatch, _plan(), None, **replan)["unclear"] == old
    assert _node(monkeypatch, ASK_BACK, None, **replan)["unclear"] is None
    # The planner simply ran again after a crash: its new word counts.
    assert _node(monkeypatch, _plan(), None, unclear=old)["unclear"] is None


def test_it_survives_a_resume_and_a_replan() -> None:
    assert "unclear" in RESUME_STATE_KEYS
    for node in ("planner_node", "data_node", "reviewer_node"):
        decision = recovery_decision_for_node(node)
        assert decision and "unclear" not in decision.invalidated_state_keys


# --- plan review --------------------------------------------------------------


def _review(monkeypatch, reviewed: dict, unclear: dict | None) -> tuple[dict, dict]:
    seen: dict = {}

    class Reviewer:
        model_attempts = 1

        def review_plan(self, **kwargs):
            seen.update(kwargs)
            return PlannerDecision.model_validate(reviewed)

    monkeypatch.setattr(planner, "SemanticReviewService", Reviewer)
    state = {"question": QUESTION, "user_id": 7, "plan": _plan()}
    if unclear:
        state["unclear"] = unclear
    step = planner._planner_semantic_review_node(state)  # type: ignore[arg-type]
    return step.update, seen["proposed_plan"]


def test_the_review_is_told_what_was_left_out(monkeypatch) -> None:
    unclear = _node(monkeypatch, _plan(), PART)["unclear"]
    update, proposed = _review(monkeypatch, _plan(), unclear)
    assert proposed == {**_plan(), "unclear_part": PART}
    assert "unclear" not in update
    _, proposed = _review(monkeypatch, _plan(), None)
    assert proposed == _plan()


def test_a_review_that_asks_back_drops_the_part(monkeypatch) -> None:
    unclear = _node(monkeypatch, _plan(), PART)["unclear"]
    update, _ = _review(monkeypatch, ASK_BACK, unclear)
    assert update["unclear"] is None


@pytest.mark.parametrize("told", [True, False])
def test_the_review_prompt_changes_only_with_a_part(told) -> None:
    prompts: list[str] = []

    class Gateway:
        def chat(self, prompt, system_prompt=None, *, json_mode=False) -> str:
            prompts.append(system_prompt)
            return json.dumps(_plan(), ensure_ascii=False)

    plan = {**_plan(), "unclear_part": PART} if told else _plan()
    reviewed = SemanticReviewService(gateway=Gateway()).review_plan(  # type: ignore[arg-type]
        question=QUESTION, proposed_plan=plan, catalog=None
    )
    assert reviewed.resolved_question == CLEAR
    note = semantic_review_service._REVIEW_UNCLEAR_NOTE
    assert (note in prompts[0]) is told


# --- what the user gets -------------------------------------------------------


REPORT = {
    "executive_summary": "2025年8月华东区销售额为1200万元。",
    "confirmed_facts": [
        {
            "fact_id": "fact-1",
            "statement": "2025年8月华东区销售额为1200万元。",
            "data_evidence_ids": ["data-1"],
        }
    ],
    "data_evidence": [
        {
            "evidence_id": "data-1",
            "purpose": "查询销售额",
            "sql": "SELECT 1",
            "columns": ["销售额"],
            "rows": [["1200万元"]],
        }
    ],
}


def _saved(
    monkeypatch, *, plan: dict | None, policy: str = "auto", **changes
) -> FakeTaskRecord:
    monkeypatch.setattr(tasks, "persist_report_memory", lambda *_a, **_k: None)
    monkeypatch.setattr(tasks, "create_review_request", lambda *_a, **_k: None)
    monkeypatch.setattr(
        tasks, "_frozen_allowed_chunk_ids", lambda *_a, **_k: frozenset()
    )
    record = FakeTaskRecord()
    record.question = QUESTION
    record.company_id = 3
    result = {
        "plan": plan,
        "unclear": _node(monkeypatch, _plan(), PART)["unclear"],
        "final_answer": REPORT["executive_summary"],
        "review_result": {
            "review_status": "completed",
            "report": json.loads(json.dumps(REPORT)),
        },
        "terminal_result": {"outcome": "completed", "reason": "complete"},
        "data_result": {"status": "ready"},
        **changes,
    }
    _save(FakeDb(), record, result, monkeypatch, output_settings=("auto", policy))
    return record


def test_the_clear_part_is_published_with_the_question_back(monkeypatch) -> None:
    record = _saved(monkeypatch, plan=_plan())
    assert record.status == "completed"
    assert record.result_summary == f"{REPORT['executive_summary']}\n\n{ASK}"
    data = record.result_data
    assert data["answer_result"]["kind"] == "partial_answer"
    codes = [item["code"] for item in data["report"]["limitations"]]
    assert "part_not_answered" in codes
    assert VAGUE not in json.dumps(data["report"], ensure_ascii=False)


def test_a_draft_held_for_review_keeps_both(monkeypatch) -> None:
    """Approval publishes these two as they are."""
    plan = _plan(requested_output_mode="report")
    record = _saved(monkeypatch, plan=plan, policy="strict")
    assert record.status == "awaiting_review"
    data = record.result_data
    assert data["answer"].endswith(ASK)
    assert "part_not_answered" in json.dumps(data["report_draft"])
    assert ASK not in record.result_summary


@pytest.mark.parametrize(
    ("plan", "outcome", "answer"),
    [
        (ASK_BACK, "needs_clarification", "请问要看哪个月？"),
        (None, "failed", "稍后重试。"),
    ],
)
def test_nothing_is_added_when_nothing_was_analysed(
    monkeypatch, plan, outcome, answer
) -> None:
    record = _saved(
        monkeypatch,
        plan=plan,
        final_answer=answer,
        review_result=None,
        terminal_result={"outcome": outcome},
        data_result=None,
    )
    assert record.result_summary == answer


def test_only_the_partial_decision_is_read(monkeypatch) -> None:
    """A planning service that returns a plain decision still works."""

    class Service:
        model_attempts = 1

        def decide(self, _question, **_kwargs):
            return PlannerDecision.model_validate(_plan())

    result = planner_agent.PlannerAgent(Service()).run(  # type: ignore[arg-type]
        AgentInput(question=QUESTION, user_id=7)
    )
    assert result.success and result.unclear is None
