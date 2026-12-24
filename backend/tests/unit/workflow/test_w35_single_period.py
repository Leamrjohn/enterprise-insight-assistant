"""W3-5: the plan's period also decides which document versions are valid, and an
assumed period survives a replan.  All behind PLAN_PERIOD_ENABLED."""

from datetime import date
from types import SimpleNamespace

import pytest
from app.core.settings import get_settings
from app.modules.analysis.agent_protocol import AgentOutput
from app.modules.analysis.planner.assumptions import (
    assumed_quarter,
    assumption_limitations,
)
from app.modules.analysis.planner.period import plan_validity_window
from app.modules.analysis.planner.planner_decision import PlannerDecision
from app.modules.analysis.planner.planning import (
    build_planning_repair_prompt,
    build_planning_user_prompt,
)
from app.modules.analysis.tool_protocol import ToolOutput
from app.modules.knowledge.rag.validity import (
    ValidityWindow,
    business_today,
    resolve_validity_window,
)
from app.modules.reporting.semantic_review_service import (
    _REVIEW_TODAY_NOTE,
    SemanticReviewService,
)
from app.modules.workflow.lifecycle.recovery import recovery_decision_for_node
from app.modules.workflow.orchestration.nodes import knowledge, planner, smart_router
from pydantic import ValidationError
from tests.unit.workflow.test_assume_time_node import ANALYZE, CLARIFY

TODAY = date(2026, 12, 24)
EVERY = ValidityWindow(date.min, TODAY)
QUARTER = "2025-10 to 2025-12"
QUESTION = "哪类产品的利润最拖后腿？"


def _plan(period: str | None, **changes) -> dict:
    scope = {"entities": [], "period": period}
    return {
        **ANALYZE,
        "resolved_question": QUESTION,
        "evaluation_scope": scope,
        **changes,
    }


@pytest.fixture
def switch(monkeypatch):
    def turn(enabled: bool) -> None:
        settings = get_settings().model_copy(update={"plan_period_enabled": enabled})
        for module in (knowledge, planner, smart_router):
            monkeypatch.setattr(module, "runtime_settings", lambda: settings)

    for module in (knowledge, planner):
        monkeypatch.setattr(module, "business_today", lambda: TODAY)
    return turn


@pytest.mark.parametrize(
    ("period", "start", "end"),
    [
        ("2025", date(2025, 1, 1), date(2025, 12, 31)),
        ("2025年全年", date(2025, 1, 1), date(2025, 12, 31)),
        ("2025-Q3", date(2025, 7, 1), date(2025, 9, 30)),
        ("2025年第二季度", date(2025, 4, 1), date(2025, 6, 30)),
        ("2024-02", date(2024, 2, 1), date(2024, 2, 29)),
        ("2024-06-15", date(2024, 6, 15), date(2024, 6, 15)),
        ("2024-11 to 2025-02", date(2024, 11, 1), date(2025, 2, 28)),
        ("2025-08 compared_to 2024-08", date(2024, 8, 1), date(2025, 8, 31)),
        ("2025-Q3 compared_to 2025-Q2", date(2025, 4, 1), date(2025, 9, 30)),
    ],
)
def test_the_window_is_the_plans_period(period, start, end):
    window = plan_validity_window("退货规定是什么？", _plan(period), TODAY)
    assert window == ValidityWindow(start, end)


@pytest.mark.parametrize("period", [None, "unspecified"])
def test_no_period_anywhere_means_the_rules_in_force_today(period):
    window = plan_validity_window("住宿费上限是多少？", _plan(period), TODAY)
    assert window == ValidityWindow(TODAY, TODAY)
    assert plan_validity_window("住宿费上限是多少？", None, TODAY) == window


@pytest.mark.parametrize(
    ("question", "period"),
    [
        ("退货规定是什么？", "截至2025年底"),  # cannot be read
        ("退货规定是什么？", "2025-08 compared_to 去年"),  # only half of it can
        ("2024年6月时报销上限是多少？", None),  # the plan left it out
        # The plan kept the orders' month and left out the year of the rules.
        ("按2024年的折扣制度，2025年8月有多少订单超标？", "2025-08"),
        ("旧版差旅标准是什么？", None),
        ("旧版差旅标准是什么？", "2025"),
    ],
)
def test_a_period_unread_or_short_of_the_question_keeps_every_version(question, period):
    assert plan_validity_window(question, _plan(period), TODAY) == EVERY


def test_the_widened_window_reaches_a_later_date_in_the_question():
    window = plan_validity_window("2027年3月的规定是什么？", _plan(None), TODAY)
    assert window == ValidityWindow(date.min, date(2027, 3, 31))


def test_now_in_the_question_adds_today():
    window = plan_validity_window("2024年的规定和现在有何不同？", _plan("2024"), TODAY)
    assert window == ValidityWindow(date(2024, 1, 1), TODAY)


@pytest.mark.parametrize("enabled", [False, True])
def test_the_node_searches_the_plans_period_only_with_the_switch_on(
    monkeypatch, switch, enabled
):
    switch(enabled)
    searched: list[dict] = []

    class Tools:
        def call(self, name, parameters):
            searched.append({"name": name, **parameters})
            return ToolOutput(
                success=True,
                data={
                    "status": "insufficient_evidence",
                    "answer": "无",
                    "evidences": [],
                },
            )

    monkeypatch.setattr(knowledge, "build_toolset", lambda *_args: Tools())
    # The data side already queries this quarter; the text alone names no date.
    question = "最近一个完整季度利润下降，当时的定价规定是什么？"
    knowledge._knowledge_node(
        {
            "question": question,
            "user_id": 1,
            "company_id": 3,
            "document_ids": [8],
            "plan": _plan(QUARTER, resolved_question=question),
        }  # type: ignore[typeddict-item]
    )
    [search] = searched
    today = resolve_validity_window(question, business_today()).to_parameter()
    expected = ["2025-10-01", "2025-12-31"] if enabled else today
    assert search["validity_window"] == expected
    assert (search["company_id"], search["document_ids"]) == (3, [8])


def _replan(monkeypatch, state: dict, reply: dict) -> tuple[dict, list[dict]]:
    """The router's replan, then the planner node, with the model's reply canned."""
    monkeypatch.setattr(
        smart_router, "choose_next_action", lambda _s: ("replan", "validation_failure")
    )
    routed = smart_router._smart_router_node(state)  # type: ignore[arg-type]
    assert routed.next_node == "planner_node"
    # What a crash and resume at planner_node would clear is gone as well.
    decision = recovery_decision_for_node("planner_node")
    assert decision is not None
    cleared = {key: None for key in decision.invalidated_state_keys}
    contexts: list[dict] = []

    class Planner:
        def run(self, agent_input):
            contexts.append(agent_input.context)
            return AgentOutput(success=True, plan=reply, attempts={})

    monkeypatch.setattr(planner, "PlannerAgent", Planner)
    update = planner._planner_node({**state, **routed.update, **cleared}).update
    return update, contexts


ASSUMED = {
    "question": QUESTION,
    "user_id": 1,
    "assumptions": [assumed_quarter(QUARTER)],
}


@pytest.mark.parametrize("period", [QUARTER, "2025-08", None])
def test_a_replan_keeps_the_assumed_period_and_says_so(monkeypatch, switch, period):
    switch(True)
    update, contexts = _replan(monkeypatch, ASSUMED, _plan(period))
    feedback = contexts[0]["feedback"]
    assert feedback["target"] == "planner"
    assert feedback["time_assumption"]["period"] == QUARTER
    # Whatever the model wrote, the plan is held to what the report states.
    assert update["plan"]["evaluation_scope"]["period"] == QUARTER
    [stated] = assumption_limitations(update["assumptions"])
    assert "2025-10 至 2025-12" in stated["message"]


def test_a_period_compared_to_the_assumed_one_stays(monkeypatch, switch):
    switch(True)
    both = f"{QUARTER} compared_to 2025-07 to 2025-09"
    update, _ = _replan(monkeypatch, ASSUMED, _plan(both))
    assert update["plan"]["evaluation_scope"]["period"] == both
    assert update["assumptions"] == ASSUMED["assumptions"]
    window = plan_validity_window(QUESTION, update["plan"], TODAY)
    assert window == ValidityWindow(date(2025, 7, 1), date(2025, 12, 31))


def test_a_replan_that_asks_back_states_no_assumption(monkeypatch, switch):
    switch(True)
    update, _ = _replan(monkeypatch, ASSUMED, CLARIFY)
    assert update["assumptions"] == []
    assert update["plan"]["evaluation_scope"] is None


def test_with_the_switch_off_a_replan_still_drops_the_assumption(monkeypatch, switch):
    switch(False)
    update, contexts = _replan(monkeypatch, ASSUMED, _plan("2025-08"))
    assert update["assumptions"] == []
    assert "time_assumption" not in contexts[0]["feedback"]
    assert contexts[0]["conversation_context"] is None
    assert update["plan"]["evaluation_scope"]["period"] == "2025-08"


@pytest.mark.parametrize(
    ("resolved", "action"),
    [
        ("2025年8月哪类产品的利润最低？", "needs_clarification"),
        ("2025年第四季度哪类产品的利润最低？", "analyze"),
        ("2025年10月至12月哪类产品的利润比2024年同期低？", "analyze"),
    ],
)
def test_a_replan_about_other_dates_asks_the_user(
    monkeypatch, switch, resolved, action
):
    switch(True)
    reply = _plan("2025-08", route="knowledge_only", resolved_question=resolved)
    update, _ = _replan(monkeypatch, ASSUMED, reply)
    assert update["plan"]["action"] == action
    assert bool(update["assumptions"]) is (action == "analyze")
    PlannerDecision.model_validate(update["plan"])


def test_a_replan_without_an_assumption_adds_none(monkeypatch, switch):
    switch(True)
    state = {"question": QUESTION, "user_id": 1, "assumptions": []}
    update, contexts = _replan(monkeypatch, state, _plan("2025-08"))
    assert update["assumptions"] == []
    assert "time_assumption" not in contexts[0]["feedback"]
    assert update["plan"]["evaluation_scope"]["period"] == "2025-08"


@pytest.mark.parametrize(
    ("enabled", "resolved"),
    [(False, QUESTION), (True, QUESTION), (True, "2025年8月哪类产品的利润最低？")],
)
def test_plan_review_cannot_move_an_assumed_period(
    monkeypatch, switch, enabled, resolved
):
    switch(enabled)
    seen: dict = {}
    reviewed = PlannerDecision.model_validate(
        _plan(
            "2025-08",
            resolved_question=resolved,
            intent={"kind": "business_metric", "required_capabilities": ["利润"]},
        )
    )

    class Review:
        model_attempts = 1

        def review_plan(self, **kwargs):
            seen.update(kwargs)
            return reviewed

    monkeypatch.setattr(planner, "SemanticReviewService", Review)
    step = planner._planner_semantic_review_node(
        {**ASSUMED, "plan": _plan(QUARTER)}  # type: ignore[typeddict-item]
    )
    update = step.update
    if resolved != QUESTION:  # the review turned to other dates: ask the user
        assert step.next_node == "planner_terminal_node"
        assert update["assumptions"] == []
        return
    assert "assumptions" not in update
    period = update["plan"]["evaluation_scope"]["period"]
    assert period == (QUARTER if enabled else "2025-08")
    today = {"business_today": "2026-12-24"} if enabled else None
    assert seen["conversation_context"] == today


def test_the_planner_is_told_today_and_how_to_write_the_period():
    context = {"business_today": "2026-12-24"}
    with pytest.raises(ValidationError) as broken:
        PlannerDecision.model_validate({"action": "analyze"})
    for build in (
        lambda given: build_planning_user_prompt(QUESTION, given),
        lambda given: build_planning_repair_prompt(QUESTION, given, "{}", broken.value),
    ):
        prompt = build(context)
        assert '"business_today": "2026-12-24"' in prompt
        assert "period 写 null，不要把今天当成期间" in prompt
        assert "另提到的制度年份不要写进去" in prompt
        assert "是否需要追问时间仍按前面的规则" in prompt
        assert "business_today" not in build({"messages": []})


def test_plan_review_reads_today_only_when_given(monkeypatch):
    calls: list[dict] = []
    reply = PlannerDecision.model_validate(_plan("2026-11")).model_dump_json()

    def chat(_self, **kwargs):
        calls.append(kwargs)
        return reply

    monkeypatch.setattr(SemanticReviewService, "_chat", chat)
    service = SemanticReviewService(gateway=SimpleNamespace())  # type: ignore[arg-type]
    for context in (None, {"business_today": "2026-12-24"}):
        service.review_plan(
            question="上个月哪类产品利润最低？",
            proposed_plan=_plan("2026-11"),
            catalog=None,
            conversation_context=context,
        )
    plain, dated = calls
    note = _REVIEW_TODAY_NOTE.format(today="2026-12-24")
    assert dated["system_prompt"] == plain["system_prompt"] + note
    assert dated["payload"] == plain["payload"]
