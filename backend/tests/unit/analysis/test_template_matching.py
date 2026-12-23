"""T10: Layer-1 template matching, zero-model execution, and non-escalation gates."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from app.modules.analysis.agent_protocol import AgentInput
from app.modules.analysis.catalog.semantic_catalog import BUSINESS_TABLES
from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
from app.modules.analysis.data.data_agent import DataAgent, _validated_evaluation_scope
from app.modules.analysis.data.sql_candidate import SQLCandidate
from app.modules.analysis.data.template_matching import match_template_request
from app.modules.analysis.tool_protocol import Tool, ToolInput, ToolOutput, Toolset
from app.modules.evaluation.result_fingerprint import (
    revenue_month_comparison_fingerprint_from_data_result,
)

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"
CATALOG = SnapshotCatalog(
    tables={name: list(table.columns) for name, table in BUSINESS_TABLES.items()},
    # P0-d2: the template joins orders to customers; a real snapshot has this key.
    joins=frozenset({("sales_orders", "customer_id", "customers", "id")}),
)


class _StubTool(Tool):
    def __init__(self, name: str, output: ToolOutput) -> None:
        self._name = name
        self._output = output
        self.calls: list[dict] = []

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return self._name

    def execute(self, input: ToolInput) -> ToolOutput:
        self.calls.append(input.parameters)
        return self._output


class _ExplodingGenerator:
    def generate(self, *_args, **_kwargs):
        raise AssertionError("model SQL generator must not be called")


def _load_layered_cases() -> list[tuple[str, str, str, list[str], str | None]]:
    layers = json.loads(
        (FIXTURES / "evaluation_layers" / "layers_v1.json").read_text(encoding="utf-8")
    )
    by_file: dict[str, dict[str, dict]] = {}
    items = []
    for entry in layers["cases"]:
        rel = entry["set"]
        if rel not in by_file:
            raw = json.loads((FIXTURES / rel).read_text(encoding="utf-8"))
            by_file[rel] = {c["case_id"]: c for c in raw["cases"]}
        case = by_file[rel][entry["case_id"]]
        entities = case.get("entities")
        if entities is None:
            entities = case.get("expected_entities") or []
        period = case.get("period") or case.get("expected_period")
        items.append(
            (entry["case_id"], entry["layer"], case["question"], entities, period)
        )
    return items


def test_matches_exactly_the_eleven_template_cases_in_layers_v1():
    items = _load_layered_cases()
    expected = {cid for cid, layer, *_ in items if layer == "template"}
    matched = {
        cid
        for cid, _layer, question, entities, period in items
        if match_template_request(
            question,
            plan={},
            evaluation_scope={"entities": entities, "period": period}
            if entities or period
            else None,
            catalog=CATALOG,
        )
        is not None
    }
    assert len(expected) == 11
    assert matched == expected


def test_refuses_comparison_traps_and_missing_schema():
    scope = {"entities": ["华东"], "period": "2025-08 compared_to 2025-07"}
    for question in (
        "华东区2025年8月已交付订单销售额为空时能否计算环比？",
        "若华东区已交付订单对比期销售额为0，应如何报告变化？",
        "华东区2025年8月相对7月已交付销售额下降最多的客户是谁？",
        "比较2025年8月与7月已交付订单销售额。",  # whole company, not all-regions
    ):
        assert (
            match_template_request(
                question,
                plan={},
                evaluation_scope=(
                    {"entities": [], "period": scope["period"]}
                    if "华东" not in question
                    else scope
                ),
                catalog=CATALOG,
            )
            is None
        )
    no_customers = SnapshotCatalog(
        tables={"sales_orders": list(BUSINESS_TABLES["sales_orders"].columns)}, joins=[]
    )
    assert (
        match_template_request(
            "比较华东区2025年7月与8月已交付订单销售额。",
            plan={},
            evaluation_scope=scope,
            catalog=no_customers,
        )
        is None
    )
    req_all = match_template_request(
        "各区域2025年11月已交付订单销售额相对10月分别变化了多少？",
        plan={},
        evaluation_scope={"entities": [], "period": "2025-11 compared_to 2025-10"},
        catalog=CATALOG,
    )
    assert req_all is not None and req_all.region is None
    assert (req_all.current_month, req_all.comparison_month) == (
        date(2025, 11, 1),
        date(2025, 10, 1),
    )


@pytest.mark.parametrize(
    ("entities", "region_matches"),
    [(["各区域"], True), (["全部区域", "所有区域"], True), (["各区域", "华东"], False)],
)
def test_all_regions_written_as_an_entity_still_means_all_regions(
    entities, region_matches
):
    # The real Planner wrote ["各区域"] instead of [] (T9b-2 dispatch evaluation).
    req = match_template_request(
        "各区域2024年8月已交付订单销售额相对7月分别变化了多少？",
        plan={},
        evaluation_scope={
            "entities": entities,
            "period": "2024-08 compared_to 2024-07",
        },
        catalog=CATALOG,
    )
    assert (req is not None and req.region is None) is region_matches


def _dispatched_input(*, question: str, user_id: int, context: dict) -> AgentInput:
    """T9b: dispatch decides the template once and hands its match to DataAgent."""
    plan = context.get("plan")
    request = match_template_request(
        question,
        plan=plan,
        evaluation_scope=_validated_evaluation_scope(plan),
        catalog=CATALOG,
    )
    assert request is not None
    return AgentInput(
        question=question,
        user_id=user_id,
        context={**context, "template_request": request},
    )


def test_a_template_result_with_only_empty_totals_is_no_evidence():
    empty = {
        "columns": ["月份", "销售额"],
        "rows": [["2025-08", None], ["2025-07", None]],
    }
    agent = DataAgent(
        sql_generator=_ExplodingGenerator(),  # type: ignore[arg-type]
        tools=Toolset.of(
            _StubTool("template_query", ToolOutput(success=True, data=empty))
        ),
        data_source=object(),  # type: ignore[arg-type]
        snapshot_catalog=CATALOG,
    )
    output = agent.run(
        _dispatched_input(
            question="比较华东区2025年7月与8月已交付订单销售额。",
            user_id=1,
            context={
                "semantic_review_enabled": True,
                "plan": {
                    "intent": {
                        "kind": "business_comparison",
                        "required_capabilities": ["已交付订单销售额"],
                    },
                    "evaluation_scope": {
                        "entities": ["华东"],
                        "period": "2025-08 compared_to 2025-07",
                    },
                },
            },
        )
    )
    assert (output.success, output.error_code) == (False, "invalid_result_shape")


def test_data_agent_runs_template_with_zero_model_calls_and_matching_fingerprint():
    template_tool = _StubTool(
        "template_query",
        ToolOutput(
            success=True,
            data={
                "query_id": "regional_revenue_comparison",
                "columns": ["月份", "销售额"],
                "rows": [
                    ["2025-08", Decimal("1847604.72")],
                    ["2025-07", Decimal("2014010.64")],
                ],
            },
        ),
    )
    agent = DataAgent(
        sql_generator=_ExplodingGenerator(),  # type: ignore[arg-type]
        tools=Toolset.of(template_tool),
        data_source=object(),  # type: ignore[arg-type]
        snapshot_catalog=CATALOG,
    )
    output = agent.run(
        _dispatched_input(
            question="比较华东区2025年7月与8月已交付订单销售额。",
            user_id=1,
            context={
                "semantic_review_enabled": True,
                "plan": {
                    "intent": {
                        "kind": "business_comparison",
                        "required_capabilities": ["已交付订单销售额"],
                    },
                    "evaluation_scope": {
                        "entities": ["华东"],
                        "period": "2025-08 compared_to 2025-07",
                    },
                },
            },
        )
    )
    assert output.success is True
    assert output.attempts == {
        "model_attempts": 0,
        "sql_attempts": 0,
        "template_attempts": 1,
    }
    assert template_tool.calls[0]["region"] == "EAST"
    fp = revenue_month_comparison_fingerprint_from_data_result(
        {"status": "ready", "evidence": output.evidence},
        period="2025-08 compared_to 2025-07",
    )
    assert fp is not None and fp["value"].startswith("ab3c4bf4")


@pytest.mark.parametrize(
    "error_code",
    ["data_source_not_allowed", "tool_company_scope_denied", "tool_circuit_open"],
)
def test_permission_and_circuit_errors_stop_without_falling_back_to_model(error_code):
    template_tool = _StubTool(
        "template_query",
        ToolOutput(success=False, error="拒绝", error_code=error_code),
    )
    agent = DataAgent(
        sql_generator=_ExplodingGenerator(),  # type: ignore[arg-type]
        tools=Toolset.of(template_tool),
        data_source=object(),  # type: ignore[arg-type]
        snapshot_catalog=CATALOG,
    )
    output = agent.run(
        _dispatched_input(
            question="比较华东区2025年7月与8月已交付订单销售额。",
            user_id=1,
            context={
                "plan": {
                    "evaluation_scope": {
                        "entities": ["华东"],
                        "period": "2025-08 compared_to 2025-07",
                    }
                }
            },
        )
    )
    assert output.success is False
    assert output.error_code == error_code


def test_unimplemented_template_falls_back_to_fixed_sql_route():
    class _FixedGen:
        def generate(self, *_a, **_kw):
            return SQLCandidate(
                sql='SELECT SUM(total_amount) AS "销售额" FROM sales_orders',
                purpose="兜底",
            )

    template_tool = _StubTool(
        "template_query",
        ToolOutput(
            success=False, error="未实现", error_code="template_query_not_implemented"
        ),
    )
    sql_tool = _StubTool(
        "sql_query",
        ToolOutput(success=True, data={"columns": ["销售额"], "rows": [[Decimal(1)]]}),
    )
    agent = DataAgent(
        sql_generator=_FixedGen(),  # type: ignore[arg-type]
        tools=Toolset.of(template_tool, sql_tool),
        data_source=object(),  # type: ignore[arg-type]
        snapshot_catalog=CATALOG,
    )
    output = agent.run(
        _dispatched_input(
            question="比较华东区2025年7月与8月已交付订单销售额。",
            user_id=1,
            context={
                "plan": {
                    "evaluation_scope": {
                        "entities": ["华东"],
                        "period": "2025-08 compared_to 2025-07",
                    }
                }
            },
        )
    )
    assert output.success is True
    assert len(sql_tool.calls) == 1
