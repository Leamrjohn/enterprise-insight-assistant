"""W3-1: the Planner sees what each source can answer, splits the question into
points, and code widens the route to the sources they name."""

import json

import pytest
from app.core.settings import get_settings
from app.modules.analysis.agent_protocol import AgentOutput
from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
from app.modules.analysis.metrics.metric_catalog import METRIC_DEFINITIONS
from app.modules.analysis.planner import planning
from app.modules.analysis.planner.capability import capability_cards
from app.modules.analysis.planner.planner_decision import PlannerDecision
from app.modules.analysis.planner.planning import (
    PlanningService,
    build_planning_repair_prompt,
    build_planning_user_prompt,
    finalize_decision,
)
from app.modules.workflow.orchestration import graph
from app.modules.workflow.orchestration.nodes import planner
from pydantic import ValidationError
from tests.unit.runtime.test_planner_context import (
    LONG_REPLY,
    RecordingGateway,
    _long_conversation,
)

QUESTION = "2025年8月华东区销售额是多少，制度怎么规定回款期限？"
DATA = {"point": "8月华东区销售额", "sources": ["data"]}
RULE = {"point": "制度规定的回款期限", "sources": ["knowledge"]}


def _snapshot(*references: str, closed: str | None = None) -> dict:
    tables: dict[str, list[dict]] = {}
    for reference in references:
        for column in sorted(METRIC_DEFINITIONS[reference].source_columns):
            table, name = column.split(".")
            tables.setdefault(table, []).append(
                {"name": name, "exposed": column != closed}
            )
    return {"tables": tables}


def _cards(snapshot: dict | None, document_ids=(1,), question=QUESTION) -> dict:
    cards = capability_cards(
        question,
        catalog=SnapshotCatalog.from_snapshot(snapshot) if snapshot else None,
        document_ids=None if document_ids is None else list(document_ids),
    )
    return {card["source"]: card for card in cards}


CARDS = list(_cards(_snapshot("revenue/v1")).values())


def _output(**changes) -> dict:
    return {
        "action": "analyze",
        "route": "data_only",
        "reason": "需要取证。",
        "clarification_question": None,
        "response_message": None,
        "resolved_question": QUESTION,
        **changes,
    }


def _decide(output: dict, *, capabilities=CARDS, **context):
    gateway = RecordingGateway([json.dumps(output, ensure_ascii=False)])
    decision = PlanningService(gateway=gateway).decide(
        QUESTION, capabilities=capabilities, **context
    )
    return decision, gateway.calls[0]["prompt"]


def test_a_card_lists_only_what_the_snapshot_opens_and_no_internal_name() -> None:
    both = _snapshot("revenue/v1", "refund_amount/v1")
    assert "退款金额" in _cards(both)["data"]["can_answer"]
    [column] = [
        c
        for c in METRIC_DEFINITIONS["refund_amount/v1"].source_columns
        if "amount" in c
    ]
    closed = _cards(_snapshot("revenue/v1", "refund_amount/v1", closed=column))
    assert "销售额" in closed["data"]["can_answer"]
    assert "退款" not in closed["data"]["can_answer"]
    text = json.dumps(_cards(both), ensure_ascii=False)
    names = {*both["tables"], *(c["name"] for t in both["tables"].values() for c in t)}
    assert not [name for name in names - {"id"} if name in text]


def test_a_source_the_task_cannot_reach_has_no_card() -> None:
    assert set(_cards(None)) == {"knowledge"}
    assert set(_cards(_snapshot("revenue/v1"), document_ids=())) == {"data"}
    # None is "no limit was frozen", an empty list is "nothing visible".
    assert set(_cards(_snapshot("revenue/v1"), document_ids=None)) == {
        "data",
        "knowledge",
    }


def test_without_registered_metrics_the_card_does_not_push_the_model_off_data() -> None:
    card = _cards({"tables": {"notes": [{"name": "body"}]}})["data"]["can_answer"]
    assert "已登记" not in card and "数据不足" not in card


def test_the_balance_is_listed_only_for_a_question_about_it() -> None:
    snapshot = _snapshot("open_receivable/v1", "invoice_amount/v1")
    assert "未收余额" not in _cards(snapshot)["data"]["can_answer"]
    asked = _cards(snapshot, question="客户现在还欠款多少")["data"]["can_answer"]
    assert "未收余额" in asked


@pytest.mark.parametrize(
    ("route", "points", "intent", "expected"),
    [
        ("data_only", [DATA, RULE], None, "hybrid"),
        ("knowledge_only", [DATA], "business_metric", "hybrid"),
        # Only adds: a point that names less never takes a source away.
        ("hybrid", [DATA], "business_cause", "hybrid"),
        ("data_only", [DATA], "business_metric", "data_only"),
        ("data_only", [], None, "data_only"),
        # What a document says stays with the documents.
        ("knowledge_only", [DATA], "document_question", "knowledge_only"),
    ],
)
def test_the_route_takes_in_what_the_points_need(
    route, points, intent, expected
) -> None:
    decision, _ = _decide(
        _output(
            route=route,
            points=points,
            intent=intent and {"kind": intent, "required_capabilities": ["销售额"]},
        )
    )
    assert decision.route == expected
    assert len(decision.points) == len(points)


@pytest.mark.parametrize(
    "points",
    [
        "8月销售额",
        None,
        [{"point": "销售额", "sources": []}],
        [{"point": "销售额", "sources": ["附件"]}],
        [{"point": "长" * 81, "sources": ["knowledge"]}],
        [RULE] * 6,
    ],
)
def test_malformed_points_cost_neither_the_plan_nor_a_repair(points) -> None:
    decision, _ = _decide(_output(points=points))  # one canned reply: no second call
    assert (decision.route, decision.points) == ("data_only", [])


def test_points_nobody_asked_for_change_nothing() -> None:
    decision, prompt = _decide(_output(points=[RULE]), capabilities=None)
    assert (decision.route, decision.points) == ("data_only", [])
    assert "capability_cards" not in prompt
    loose = PlannerDecision.model_validate(_output(points=[RULE]))
    assert finalize_decision(QUESTION, loose).route == "data_only"


def test_a_terminal_plan_ignores_its_points() -> None:
    decision, _ = _decide(
        _output(
            action="refuse",
            route=None,
            resolved_question=None,
            response_message="无法处理。",
            points=[RULE],
        )
    )
    assert decision.route is None


def test_points_stay_out_of_the_stored_plan_and_of_the_tool_text() -> None:
    decision, _ = _decide(_output(points=[DATA]))
    assert decision.points and "points" not in decision.model_dump()
    schema = json.dumps(PlannerDecision.model_json_schema())
    assert "points" not in schema and "PlanPoint" not in schema


def test_the_cards_only_add_a_block_at_the_end_and_a_repair_keeps_it() -> None:
    plain = build_planning_user_prompt(QUESTION, None)
    carded = build_planning_user_prompt(QUESTION, None, capabilities=CARDS)
    assert carded.startswith(plain) and "第十个字段 points" in carded[len(plain) :]
    with pytest.raises(ValidationError) as broken:
        PlannerDecision.model_validate(_output(route=None))
    before = build_planning_repair_prompt(QUESTION, None, "{}", broken.value)
    after = build_planning_repair_prompt(
        QUESTION, None, "{}", broken.value, capabilities=CARDS
    )
    assert after == before + carded[len(plain) :]


def test_the_cards_go_before_any_history_is_shortened(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "context_planner_mode", "enforce")
    # Three long replies fit alone; with the cards the oldest would be shortened.
    history = {"messages": _long_conversation(3)}
    _, without = _decide(_output(), capabilities=None, conversation_context=history)
    assert without.count(LONG_REPLY) == 3
    decision, prompt = _decide(_output(points=[RULE]), conversation_context=history)
    assert prompt == without
    assert (decision.route, decision.points) == ("data_only", [])
    _, short = _decide(
        _output(), conversation_context={"messages": _long_conversation(2)}
    )
    assert "capability_cards" in short


def test_a_point_that_needs_documents_gets_them_looked_up(monkeypatch) -> None:
    """The whole graph with the switch on; only what fetches evidence is canned."""
    settings = get_settings().model_copy(update={"planner_points_enabled": True})
    monkeypatch.setattr(planner, "runtime_settings", lambda: settings)
    intent = {"kind": "business_metric", "required_capabilities": ["销售额"]}
    plan = _output(points=[DATA, RULE], intent=intent)
    gateway = RecordingGateway([json.dumps(plan, ensure_ascii=False)])
    monkeypatch.setattr(planning, "get_model_gateway", lambda: gateway)
    looked_up = []
    for name in ("data_node", "knowledge_node", "reviewer_node"):
        monkeypatch.setattr(
            graph, name, lambda _state, name=name: looked_up.append(name) or {}
        )
    monkeypatch.setattr(graph, "workflow", graph.build_workflow().compile())
    result = graph.run_analysis(
        QUESTION, user_id=7, document_ids=[1], semantic_review_enabled=False
    )
    assert looked_up == ["data_node", "knowledge_node", "reviewer_node"]
    assert result["plan"]["route"] == "hybrid" and "points" not in result["plan"]
    assert '"source": "knowledge"' in gateway.calls[0]["prompt"]


@pytest.mark.parametrize(("enabled", "tools"), [(False, False), (True, True)])
def test_the_node_gives_cards_only_to_the_fixed_route_with_the_switch_on(
    monkeypatch, enabled, tools
) -> None:
    seen = _run_node(monkeypatch, enabled=enabled, tools=tools)
    assert "capabilities" not in seen


def test_the_node_builds_the_cards_from_what_the_task_froze(monkeypatch) -> None:
    seen = _run_node(monkeypatch, enabled=True)
    assert [card["source"] for card in seen["capabilities"]] == ["data", "knowledge"]
    seen = _run_node(monkeypatch, enabled=True, business_data_source=None)
    assert [card["source"] for card in seen["capabilities"]] == ["knowledge"]


def _run_node(monkeypatch, *, enabled: bool, tools: bool = False, **changes) -> dict:
    seen: dict = {}

    class Planned:
        def __init__(self, **_kwargs) -> None: ...

        def run(self, agent_input):
            seen.update(agent_input.context)
            decision = PlannerDecision.model_validate(_output())
            return AgentOutput(success=True, plan=decision.model_dump())

    settings = get_settings().model_copy(update={"planner_points_enabled": enabled})
    monkeypatch.setattr(planner, "runtime_settings", lambda: settings)
    monkeypatch.setattr(planner, "model_tools_enabled", lambda _company: tools)
    monkeypatch.setattr(planner, "build_toolset", lambda *_args: None)
    monkeypatch.setattr(planner, "ToolCallingPlannerAgent", Planned)
    monkeypatch.setattr(planner, "PlannerAgent", Planned)
    planner._planner_node(
        {
            "question": QUESTION,
            "user_id": 7,
            "tool_runtime": object() if tools else None,
            "business_data_source": object(),
            "schema_catalog": _snapshot("revenue/v1"),
            "document_ids": [1],
            **changes,
        }  # type: ignore[typeddict-item]
    )
    return seen
