"""T9: declarative dispatch table, shadow recording, and non-escalation gates."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from app.core.settings import get_settings
from app.modules.analysis.agent_protocol import AgentOutput
from app.modules.analysis.catalog.semantic_catalog import BUSINESS_TABLES
from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
from app.modules.workflow.orchestration import dispatch, nodes
from app.modules.workflow.orchestration.dispatch import (
    DISPATCH_TABLE,
    DispatchContext,
    DispatchRule,
    select_dispatch,
)

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"
CATALOG = SnapshotCatalog(
    tables={name: list(table.columns) for name, table in BUSINESS_TABLES.items()},
    joins=[],
)


def _load_business_cases(
    split: str = "development",
) -> list[tuple[str, str, str, str, list[str], str | None]]:
    layers = json.loads(
        (FIXTURES / "evaluation_layers" / "layers_v1.json").read_text(encoding="utf-8")
    )
    by_file: dict[str, dict[str, dict]] = {}
    out = []
    for entry in layers["cases"]:
        # Held-out cases measure the rules; they never tune them (T15).
        if entry["layer"] == "system" or entry["split"] != split:
            continue
        rel = entry["set"]
        if rel not in by_file:
            raw = json.loads((FIXTURES / rel).read_text(encoding="utf-8"))
            by_file[rel] = {c["case_id"]: c for c in raw["cases"]}
        case = by_file[rel][entry["case_id"]]
        route = case.get("expected_route") or "data_only"
        node = "knowledge" if route == "knowledge_only" else "data"
        if entry["case_id"] == "collaboration-heldout-dependency-invalidation":
            node = "knowledge"
        entities = case.get("entities")
        if entities is None:
            entities = case.get("expected_entities") or []
        period = case.get("period") or case.get("expected_period")
        out.append(
            (entry["case_id"], entry["layer"], node, case["question"], entities, period)
        )
    return out


def test_dispatch_table_matches_every_development_case_in_layers_v1():
    mismatches = []
    for cid, expected_layer, node, question, entities, period in _load_business_cases():
        plan = (
            {"evaluation_scope": {"entities": entities, "period": period}}
            if entities or period
            else {}
        )
        ctx = DispatchContext.build(
            node,  # type: ignore[arg-type]
            question=question,
            plan=plan,
            catalog=CATALOG,
        )
        decision = select_dispatch(ctx)
        if decision.layer != expected_layer:
            mismatches.append((cid, expected_layer, decision.layer, decision.rule))
    assert mismatches == []


def test_adding_a_fixed_tool_takes_a_single_rule_row():
    extra = DispatchRule(
        name="inventory_snapshot_fixed",
        node="data",
        layer="fixed",
        matches=lambda ctx: "实时库存快照" in ctx.question,
        tool="inventory_snapshot",
    )
    ctx = DispatchContext.build(
        "data", question="查看华东仓实时库存快照", plan={}, catalog=CATALOG
    )
    decision = select_dispatch(ctx, table=(extra, *DISPATCH_TABLE))
    assert (decision.layer, decision.rule, decision.tool) == (
        "fixed",
        "inventory_snapshot_fixed",
        "inventory_snapshot",
    )


def _set_mode(monkeypatch, mode: str) -> None:
    settings = get_settings().model_copy(update={"model_tool_mode": mode})
    monkeypatch.setattr(dispatch, "runtime_settings", lambda: settings)


def _state(question: str, scope: dict) -> dict:
    return {
        "question": question,
        "user_id": 1,
        "company_id": 1,
        "tool_runtime": type(
            "_R", (), {"circuit_open": lambda self, _n: None, "wrap": lambda self, t: t}
        )(),
        "business_data_source": object(),
        "schema_catalog": {
            "tables": {
                k: [{"name": c} for c in v.columns] for k, v in BUSINESS_TABLES.items()
            },
            "joins": [],
        },
        "plan": {"route": "data_only", "evaluation_scope": scope},
    }


def _fake_agents(monkeypatch, fixed_output: AgentOutput) -> list[tuple[str, dict]]:
    """Replace both data agents; return (agent, context) for every run."""
    calls: list[tuple[str, dict]] = []

    class _Fixed:
        def __init__(self, **_kw):
            pass

        def run(self, inp):
            calls.append(("fixed", dict(inp.context)))
            return fixed_output

    class _Loop:
        def __init__(self, **_kw):
            pass

        def run(self, inp):
            calls.append(("model_chosen", dict(inp.context)))
            return AgentOutput(
                success=True,
                attempts={"model_attempts": 2, "sql_attempts": 1},
                evidence=[{"columns": ["销售额"], "rows": [["99"]]}],
            )

    monkeypatch.setattr(nodes.data, "DataAgent", _Fixed)
    monkeypatch.setattr(nodes.data, "ToolCallingDataAgent", _Loop)
    return calls


def _ok() -> AgentOutput:
    # A fresh output per test: the node writes dispatch records into attempts.
    return AgentOutput(
        success=True,
        attempts={"model_attempts": 1, "sql_attempts": 1},
        evidence=[{"columns": ["销售额"], "rows": [["10"]]}],
    )


VAGUE = ("最近哪个区域的销售表现最差？", {"entities": [], "period": "unspecified"})
PLAIN = ("2025年8月华东区销售额是多少？", {"entities": ["华东"], "period": "2025-08"})


def test_off_records_model_chosen_but_runs_fixed(monkeypatch):
    _set_mode(monkeypatch, "off")
    calls = _fake_agents(monkeypatch, _ok())
    res = nodes.data_node(_state(*VAGUE))
    assert [agent for agent, _ in calls] == ["fixed"]
    assert res["data_result"]["attempts"]["dispatch"] == {
        "mode": "off",
        "layer": "model_chosen",
        "executed": "fixed",
        "rule": "vague_needs_exploration",
        "tool": None,
    }


def test_enforce_runs_model_chosen_directly_without_a_fixed_pass(monkeypatch):
    _set_mode(monkeypatch, "all")
    calls = _fake_agents(monkeypatch, _ok())
    res = nodes.data_node(_state(*VAGUE))
    assert [agent for agent, _ in calls] == ["model_chosen"]
    assert res["data_result"]["attempts"]["dispatch"]["executed"] == "model_chosen"


@pytest.mark.parametrize(
    ("error_code", "misroute"),
    [("sql_semantic_unsupported", True), ("tool_company_scope_denied", False)],
)
def test_fixed_failure_never_moves_to_the_tool_loop(monkeypatch, error_code, misroute):
    _set_mode(monkeypatch, "all")
    failed = AgentOutput(
        success=False,
        attempts={"model_attempts": 2, "sql_attempts": 0},
        error="失败",
        error_code=error_code,
    )
    calls = _fake_agents(monkeypatch, failed)
    res = nodes.data_node(_state(*PLAIN))
    assert [agent for agent, _ in calls] == ["fixed"]
    assert res["data_result"]["status"] != "ready"
    record = res["data_result"]["attempts"].get("dispatch", {})
    assert record.get("suspected_misroute", False) is misroute


def test_template_match_is_decided_once_and_handed_to_data_agent(monkeypatch):
    _set_mode(monkeypatch, "off")
    calls = _fake_agents(monkeypatch, _ok())
    res = nodes.data_node(
        _state(
            "比较华南区2025年9月与8月已交付订单销售额。",
            {"entities": ["华南"], "period": "2025-09 compared_to 2025-08"},
        )
    )
    [(agent, context)] = calls
    assert agent == "fixed"
    assert context["template_request"].query_id == "regional_revenue_comparison"
    assert res["data_result"]["attempts"]["dispatch"]["executed"] == "template"


def test_repair_round_is_not_dispatched(monkeypatch):
    _set_mode(monkeypatch, "all")
    calls = _fake_agents(monkeypatch, _ok())
    state = _state(*VAGUE)
    state["routing_feedback"] = {"target": "data", "mode": "repair"}
    res = nodes.data_node(state)
    assert [agent for agent, _ in calls] == ["fixed"]
    assert "template_request" not in calls[0][1]
    assert "dispatch" not in res["data_result"]["attempts"]


def test_data_agent_no_longer_matches_templates_itself():
    source = (
        Path(__file__).resolve().parents[3] / "app/modules/analysis/data/data_agent.py"
    ).read_text(encoding="utf-8")
    assert "match_template_request" not in source
