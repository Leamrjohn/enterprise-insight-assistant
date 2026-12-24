"""W3-4 (decision 52): a direct reply states no figure nobody looked up, and a
declined question is told what can be asked.  Behind DIRECT_REPLY_CHECK_ENABLED."""

import json

import pytest
from app.core.exceptions import PermanentModelError
from app.core.gateway.base import ToolCall, ToolChatResponse
from app.core.settings import get_settings
from app.modules.analysis import action_loop
from app.modules.analysis.action_loop import ActionLoopAgent, FinishDirectArgs
from app.modules.analysis.agent_protocol import AgentOutput
from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
from app.modules.analysis.planner import planning
from app.modules.analysis.planner.capability import what_i_can_do
from app.modules.analysis.planner.direct_reply import (
    NOT_LOOKED_UP,
    PLAIN_REPLIES,
    states_a_figure,
)
from app.modules.analysis.planner.planner_decision import PlannerDecision
from app.modules.analysis.tool_protocol import ToolOutput, Toolset
from app.modules.runtime.model_governance import ModelBudgetExceeded
from app.modules.workflow.lifecycle import publication
from app.modules.workflow.orchestration import graph
from app.modules.workflow.orchestration.nodes import planner
from celery.exceptions import SoftTimeLimitExceeded
from tests.unit.analysis.test_w31_capability_points import _snapshot
from tests.unit.runtime.test_planner_context import RecordingGateway
from tests.unit.workflow.test_p2a_action_loop import (
    CATALOG,
    _FakeTool,
    _ScriptedGateway,
    _sql_args,
)

QUESTION = "华东8月销售额是1200万元吗？"
FIGURE = "是的，是1200万元。"
PLAIN = "您好，我可以查经营数据和公司资料。"


@pytest.mark.parametrize(
    "reply",
    [
        FIGURE,
        "8月GMV1200万",
        "ROI3.5",
        "平均回款周期45日",
        "华东销售额一千二百万",
        "上月退货三件",
        "新增投诉三项",
        "同比增长12%",
        "毛利率约三成",
        "华东有3家客户",
        "账期30天",
        "2025年8月1200万",
        "近30天销售额是1200",
        "CUST-0001欠款5000元",
        "销售额是１２００万",
        "增长了一半",
        "3个月",
        "1.5月",
        "华东目前300万元",
        "目前12家客户逾期",
        "目前15%的客户流失",
        "此前80万元",
        "前30%的客户贡献了大部分收入",
        "目前10名客户逾期",
        "当前10名客户逾期",
        "当前3位客户流失",
        "提前10位",
        "回款周期接近30天",
        "账期将近30天",
        "同比YoY-15%",
        "利润率MoM-1.5",
    ],
)
def test_a_figure_is_found(reply) -> None:
    assert states_a_figure(reply)


@pytest.mark.parametrize(
    "reply",
    [
        None,
        "",
        PLAIN,
        "您可以问：近30天销售额前10名的客户",
        "前10的客户、前十大客户、2025年前3名客户、TOP10 客户",
        "我能做2类事",
        "我能做三件事：查数据、查资料、写报告。",
        "两种来源：经营数据和公司资料",
        "最近3个月的回款情况，或最近一个月的销售额",
        "2025年8月华东区销售额是多少",
        "2025-08 华东，2025年9月5日的订单",
        "第三季度或Q3的销售额",
        "1. 查询经营数据\n2. 查找公司资料",
        "我能：1. 查数；2. 查资料；",
        "CUST-0001 的回款，或 CUST-0001.",
        "一个问题说清楚指标、时间和对象就行",
        "这是统一的入口，万一没查到我会说明",
    ],
)
def test_dates_codes_and_fixed_phrases_are_no_figures(reply) -> None:
    assert not states_a_figure(reply)


def _direct(reply: str | None, action: str = "direct_response") -> dict:
    return {
        "action": action,
        "route": None,
        "reason": "测试",
        "clarification_question": None,
        "response_message": reply,
        "resolved_question": None,
    }


@pytest.mark.parametrize("model", [PlannerDecision, FinishDirectArgs])
def test_a_reply_may_have_1000_characters(model) -> None:
    fields = _direct("好" * 1000)
    if model is FinishDirectArgs:
        fields = {k: fields[k] for k in ("action", "reason", "response_message")}
    model.model_validate(fields)
    with pytest.raises(ValueError):
        model.model_validate({**fields, "response_message": "好" * 1001})


@pytest.fixture
def switch(monkeypatch):
    def turn(on: bool) -> None:
        settings = get_settings().model_copy(update={"direct_reply_check_enabled": on})
        monkeypatch.setattr(planner, "runtime_settings", lambda: settings)
        monkeypatch.setattr(action_loop, "runtime_settings", lambda: settings)

    return turn


def _state(**changes) -> dict:
    return {
        "question": QUESTION,
        "user_id": 7,
        "business_data_source": object(),
        "schema_catalog": _snapshot("revenue/v1"),
        "document_ids": [1],
        **changes,
    }


# --- what the user gets -------------------------------------------------------


@pytest.mark.parametrize("action", ["direct_response", "scope_exit", "refuse"])
def test_with_the_switch_off_the_reply_stays_as_it_was(switch, action) -> None:
    switch(False)
    assert planner._planner_terminal_node(_state(plan=_direct(FIGURE, action))) == {
        "terminal_result": {"outcome": action, "reason": "测试"},
        "final_answer": FIGURE,
    }


def test_a_figure_that_is_still_there_becomes_a_question(switch) -> None:
    switch(True)
    update = planner._planner_terminal_node(_state(plan=_direct(FIGURE)))
    assert update["final_answer"].startswith(NOT_LOOKED_UP + "我能帮你：")
    assert "1200" not in json.dumps(update, ensure_ascii=False)
    assert update["terminal_result"] == {
        "outcome": "needs_clarification",
        "reason": "测试",
        "direct_reply_replaced": True,
    }
    assert update["plan"]["action"] == "needs_clarification"
    assert update["plan"]["response_message"] is None
    decision = publication.decide_completion(
        final_answer=update["final_answer"],
        terminal_outcome=update["terminal_result"]["outcome"],
        review_status=None,
        report=None,
        company_id=3,
    )
    assert decision.task_status == "waiting_user"


def test_a_plain_reply_is_left_alone(switch) -> None:
    switch(True)
    assert planner._planner_terminal_node(_state(plan=_direct(PLAIN))) == {
        "terminal_result": {"outcome": "direct_response", "reason": "测试"},
        "final_answer": PLAIN,
    }


@pytest.mark.parametrize("action", ["scope_exit", "refuse"])
def test_a_declined_question_is_told_what_can_be_asked(switch, action) -> None:
    switch(True)
    update = planner._planner_terminal_node(_state(plan=_direct("无法回答。", action)))
    assert update["final_answer"].startswith("无法回答。\n\n我能帮你：查询经营数字")
    assert update["terminal_result"]["outcome"] == action
    update = planner._planner_terminal_node(_state(plan=_direct(FIGURE, action)))
    assert update["final_answer"].startswith(PLAIN_REPLIES[action])
    assert "1200" not in json.dumps(update, ensure_ascii=False)


def test_what_can_be_asked_names_only_what_the_task_may_read() -> None:
    def text(snapshot, document_ids) -> str:
        catalog = SnapshotCatalog.from_snapshot(snapshot) if snapshot else None
        return what_i_can_do(QUESTION, catalog=catalog, document_ids=document_ids)

    both = text(_snapshot("revenue/v1"), [1])
    assert "销售额" in both and "公司资料" in both
    assert "sales_orders" not in both and not states_a_figure(both)
    # No data source: available_metrics(None) would list every metric.
    assert text(None, [1]) == "我能帮你：查找公司资料里写明的制度、口径和说明。"
    closed = text(_snapshot("revenue/v1", closed="sales_orders.total_amount"), [])
    assert closed == "我能帮你：查询经营数字。"
    assert text(None, []) == ""


# --- planning once more -------------------------------------------------------


def _run_node(monkeypatch, second, *, fits: bool = True) -> tuple[dict, list[dict]]:
    contexts: list[dict] = []

    class Planned:
        def run(self, agent_input):
            contexts.append(agent_input.context)
            outcome = _direct(FIGURE) if len(contexts) == 1 else second
            if isinstance(outcome, Exception):
                raise outcome
            if outcome is None:
                return AgentOutput(success=False, error_code="planner_invalid_output")
            return AgentOutput(
                success=True, plan=outcome, attempts={"model_attempts": 1}
            )

    monkeypatch.setattr(planner, "PlannerAgent", Planned)
    monkeypatch.setattr(planner, "retry_round_fits", lambda *_args: fits)
    step = planner._planner_node(_state())  # type: ignore[arg-type]
    return step.update, contexts


def test_a_figure_is_planned_again_with_the_reason(monkeypatch, switch) -> None:
    switch(True)
    analyze = {**_direct(None, "analyze"), "route": "data_only"}
    update, contexts = _run_node(monkeypatch, analyze)
    assert update["plan"]["action"] == "analyze"
    assert "feedback" not in contexts[0]
    assert "direct_reply_figure" in contexts[1]["feedback"]
    assert update["planner_result"]["attempts"] == {
        "model_attempts": 1,
        "before_figure_check": {"model_attempts": 1},
    }


@pytest.mark.parametrize("second", [None, ModelBudgetExceeded("用完")])
def test_a_failed_second_pass_keeps_the_first(monkeypatch, switch, second) -> None:
    switch(True)
    update, contexts = _run_node(monkeypatch, second)
    assert len(contexts) == 2
    assert update["plan"]["response_message"] == FIGURE


def test_a_stop_signal_is_not_swallowed(monkeypatch, switch) -> None:
    switch(True)
    with pytest.raises(SoftTimeLimitExceeded):
        _run_node(monkeypatch, SoftTimeLimitExceeded())


@pytest.mark.parametrize(("on", "fits"), [(False, True), (True, False)])
def test_no_second_pass_when_off_or_without_budget(
    monkeypatch, switch, on, fits
) -> None:
    switch(on)
    _update, contexts = _run_node(monkeypatch, None, fits=fits)
    assert len(contexts) == 1


def test_the_whole_graph_goes_on_to_look_the_figure_up(monkeypatch, switch) -> None:
    switch(True)
    nulls = {"clarification": None, "intent": None, "evaluation_scope": None}
    analyze = {
        **_direct(None, "analyze"),
        **nulls,
        "route": "data_only",
        "resolved_question": "2025年8月华东区销售额是多少",
        "intent": {"kind": "business_metric", "required_capabilities": ["销售额"]},
    }
    replies = [{**_direct(FIGURE), **nulls}, analyze]
    gateway = RecordingGateway([json.dumps(r, ensure_ascii=False) for r in replies])
    monkeypatch.setattr(planning, "get_model_gateway", lambda: gateway)
    looked_up = []
    for name in ("data_node", "reviewer_node"):
        monkeypatch.setattr(
            graph, name, lambda _state, name=name: looked_up.append(name) or {}
        )
    monkeypatch.setattr(graph, "workflow", graph.build_workflow().compile())
    graph.run_analysis(QUESTION, user_id=7, semantic_review_enabled=False)
    assert looked_up == ["data_node", "reviewer_node"]
    assert "direct_reply_figure" in gateway.calls[1]["prompt"]


# --- the action loop ----------------------------------------------------------


def _call(tool: str, **arguments) -> ToolChatResponse:
    call = ToolCall("c", tool, json.dumps(arguments, ensure_ascii=False))
    return ToolChatResponse(None, (call,))


def _reply(message: str | None) -> ToolChatResponse:
    return _call(
        "finish_direct",
        action="direct_response",
        reason="测试",
        response_message=message,
    )


def _loop(*responses, tools: Toolset | None = None):
    gateway = _ScriptedGateway(list(responses))
    agent = ActionLoopAgent(
        tools=tools or Toolset.of(),
        snapshot_catalog=CATALOG,
        gateway=gateway,
        sleep=lambda _s: None,
    )
    outcome = agent.run(
        question=QUESTION,
        user_id=7,
        company_id=3,
        document_ids=[],
        document_titles=[],
        semantic_review_enabled=False,
    )
    return outcome, gateway


def _sql_tool(**output) -> Toolset:
    return Toolset.of(_FakeTool("sql_query", lambda _p: ToolOutput(**output)))


def test_the_loop_sends_a_figure_back_once_then_leaves_it_to_the_last_check(
    switch,
) -> None:
    switch(True)
    outcome, gateway = _loop(_reply(FIGURE), _reply(FIGURE))
    assert outcome.kind == "direct"
    assert "先查询" in gateway.requests[1][-1]["content"]
    update = planner._planner_terminal_node(_state(plan=outcome.plan))
    assert update["terminal_result"]["direct_reply_replaced"]

    outcome, _ = _loop(_reply(FIGURE), _reply(PLAIN))
    assert outcome.plan and outcome.plan["response_message"] == PLAIN
    outcome, gateway = _loop(_reply(None))
    assert outcome.kind == "direct" and len(gateway.requests) == 1


def test_the_loop_accepts_a_figure_with_the_switch_off(switch) -> None:
    switch(False)
    outcome, gateway = _loop(_reply(FIGURE))
    assert outcome.plan and outcome.plan["response_message"] == FIGURE
    assert len(gateway.requests) == 1


def test_a_loop_that_stops_after_the_figure_still_reaches_the_last_check(
    switch,
) -> None:
    switch(True)
    bad = _call("finish_analysis", resolved_question="问", reason="测试")
    outcome, _ = _loop(_reply(FIGURE), bad, bad)
    assert outcome.loop_stop_reason == "no_progress"
    assert outcome.kind == "direct" and outcome.plan
    assert outcome.plan["response_message"] == FIGURE


def test_evidence_found_goes_before_the_figure_sent_back(switch) -> None:
    switch(True)
    rows = {"columns": ["销售额"], "rows": [[1200]]}
    outcome, gateway = _loop(
        _call("run_sql", **json.loads(_sql_args())),
        _reply(FIGURE),
        ToolChatResponse("查完了。", ()),
        tools=_sql_tool(success=True, data=rows),
    )
    assert "finish_analysis" in gateway.requests[2][-1]["content"]
    assert outcome.kind == "analysis" and outcome.data_evidences


def test_a_technical_failure_keeps_its_own_code(switch) -> None:
    switch(True)
    outcome, _ = _loop(_reply(FIGURE), PermanentModelError("模型不可用"))
    assert (outcome.kind, outcome.terminal_outcome) == ("terminal", "failed")
    assert outcome.loop_stop_reason == "model_error"
