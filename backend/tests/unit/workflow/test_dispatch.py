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
    should_escalate_to_model_tools,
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


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("sql_semantic_unsupported", True),
        ("query_contract_incomplete", True),
        ("no_matching_records", False),
        ("insufficient_schema", False),
        ("tool_company_scope_denied", False),
        ("data_source_not_allowed", False),
        ("tool_current_authorization_denied", False),
        ("tool_circuit_open", False),
        ("business_db_execution_failed", False),
        ("mcp_transport_unavailable", False),
        ("tool_budget_exhausted", False),
        ("model_budget_exhausted", False),
        ("task_cancelled", False),
        (None, False),
    ],
)
def test_escalation_whitelist_never_escalates_denials_infra_or_empty(code, expected):
    assert should_escalate_to_model_tools(code) is expected


def _set_mode(monkeypatch, mode: str) -> None:
    settings = get_settings().model_copy(update={"model_tool_mode": mode})
    monkeypatch.setattr(dispatch, "runtime_settings", lambda: settings)


def test_shadow_records_dispatch_without_invoking_tool_loop(monkeypatch):
    _set_mode(monkeypatch, "shadow")
    called = []

    class _Fixed:
        def __init__(self, **_kw):
            pass

        def run(self, _inp):
            called.append("fixed")
            return AgentOutput(
                success=True,
                attempts={"model_attempts": 1, "sql_attempts": 1},
                evidence=[{"columns": ["销售额"], "rows": [["10"]]}],
            )

    class _Loop:
        def __init__(self, **_kw):
            raise AssertionError("shadow mode must not construct ToolCallingDataAgent")

    monkeypatch.setattr(nodes.data, "DataAgent", _Fixed)
    monkeypatch.setattr(nodes.data, "ToolCallingDataAgent", _Loop)
    state = {
        "question": "最近哪个区域的销售表现最差？",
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
        "plan": {
            "route": "data_only",
            "evaluation_scope": {"entities": [], "period": "unspecified"},
        },
    }
    res = nodes.data_node(state)
    assert called == ["fixed"]
    assert res["data_result"]["attempts"]["dispatch"] == {
        "mode": "shadow",
        "layer": "model_chosen",
        "rule": "vague_needs_exploration",
        "tool": None,
    }


def test_enforce_escalates_whitelisted_gap_but_never_denial(monkeypatch):
    _set_mode(monkeypatch, "all")
    calls = []

    def _run_with_fixed_code(error_code: str):
        calls.clear()

        class _Fixed:
            def __init__(self, **_kw):
                pass

            def run(self, _inp):
                calls.append("fixed")
                return AgentOutput(
                    success=False,
                    attempts={"model_attempts": 2, "sql_attempts": 0},
                    error="失败",
                    error_code=error_code,
                )

        class _Loop:
            def __init__(self, **_kw):
                pass

            def run(self, _inp):
                calls.append("model_chosen")
                return AgentOutput(
                    success=True,
                    attempts={"model_attempts": 2, "sql_attempts": 1},
                    evidence=[{"columns": ["销售额"], "rows": [["99"]]}],
                )

        monkeypatch.setattr(nodes.data, "DataAgent", _Fixed)
        monkeypatch.setattr(nodes.data, "ToolCallingDataAgent", _Loop)
        state = {
            "question": "2025年8月华东区销售额是多少？",
            "user_id": 1,
            "company_id": 1,
            "tool_runtime": type(
                "_R",
                (),
                {"circuit_open": lambda self, _n: None, "wrap": lambda self, t: t},
            )(),
            "business_data_source": object(),
            "schema_catalog": {
                "tables": {
                    k: [{"name": c} for c in v.columns]
                    for k, v in BUSINESS_TABLES.items()
                },
                "joins": [],
            },
            "plan": {
                "route": "data_only",
                "evaluation_scope": {"entities": ["华东"], "period": "2025-08"},
            },
        }
        return nodes.data_node(state)

    ok = _run_with_fixed_code("sql_semantic_unsupported")
    assert calls == ["fixed", "model_chosen"]
    assert ok["data_result"]["status"] == "ready"
    assert ok["data_result"]["attempts"]["escalated_from_fixed"] == (
        "sql_semantic_unsupported"
    )

    denied = _run_with_fixed_code("tool_company_scope_denied")
    assert calls == ["fixed"]
    assert denied["data_result"]["status"] != "ready"
