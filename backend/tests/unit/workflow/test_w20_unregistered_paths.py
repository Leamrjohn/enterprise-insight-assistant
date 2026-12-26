"""W2-0: every route runs an unregistered query, and whatever it says is marked."""

import json
from dataclasses import replace

import pytest
from app.core.gateway.base import ToolCall, ToolChatResponse
from app.core.settings import get_settings
from app.modules.analysis.action_loop import (
    ActionLoopAgent,
    _build_system_prompt,
)
from app.modules.analysis.agent_protocol import AgentInput
from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
from app.modules.analysis.data.data_agent import DataAgent
from app.modules.analysis.data.sql_candidate import SQLCandidate
from app.modules.analysis.data.sql_generation import (
    SQL_UNREGISTERED_RULE,
    build_sql_generation_system_prompt,
)
from app.modules.analysis.data.tool_agent import (
    ToolCallingDataAgent,
    build_data_tool_prompt,
)
from app.modules.analysis.metrics.facts import build_data_evidence
from app.modules.analysis.planner.assumptions import all_time_limitations
from app.modules.analysis.tool_protocol import Tool, ToolOutput, Toolset
from app.modules.memory.service import memory_subject
from app.modules.reporting.composer import compose_report
from app.modules.reporting.numeric_validation import validate_numbers
from app.modules.reporting.placeholders import fact_figures
from app.modules.reporting.reviewer_agent import _format_data_result
from app.modules.reporting.schemas import FinalAnalysisReport
from app.modules.reporting.semantic_review_service import (
    SemanticReviewService,
    SQLSemanticReview,
)
from app.modules.runtime.tool_loop import LoopLimits

CATALOG = SnapshotCatalog(
    tables={
        "sales_orders": frozenset({"id", "total_amount", "order_date", "status"}),
        "customers": frozenset({"id", "name", "region_code"}),
    },
    joins=frozenset(),
    hidden_columns={"customers": frozenset({"phone"})},
)
SQL = (
    "SELECT MAX(o.total_amount) AS 最大订单金额 FROM sales_orders o "
    "WHERE o.order_date >= DATE '2025-08-01' AND o.order_date < DATE '2025-09-01'"
)
BYPASS = SQL.replace("MAX", "SUM")
CONTRACT = {
    "required_concepts": ["最大订单金额"],
    "expected_columns": ["最大订单金额"],
    "result_kind": "aggregate",
    "empty_result_policy": "no_matching_records",
    "metric_definition_ref": None,
    "time_scope_column": "sales_orders.order_date",
}
QUESTION = "2025年8月最大订单金额"


@pytest.fixture
def relaxed(monkeypatch):
    monkeypatch.setattr(get_settings(), "metric_gate_relaxed_enabled", True)


class _Sql(Tool):
    name = "sql_query"
    description = "sql"

    def __init__(self):
        self.seen = []

    def execute(self, input):
        self.seen.append(input.parameters["sql"])
        return ToolOutput(
            success=True, data={"columns": ["最大订单金额"], "rows": [[98000]]}
        )


class _Reviewer:
    def review_sql(self, **_kwargs):
        return SQLSemanticReview(
            decision="execute", reason="满足。", missing_requirements=[]
        )


class _Gateway:
    def __init__(self, sql):
        call = ToolCall(
            "c1",
            "run_sql",
            json.dumps(
                {"sql": sql, "purpose": "查询", "query_contract": CONTRACT},
                ensure_ascii=False,
            ),
        )
        self.responses = [ToolChatResponse(None, (call,))]

    def chat_with_tools(self, messages, tools, *, tool_choice="auto"):
        return self.responses.pop(0)

    def count_tokens(self, text):
        return len(text)


class _Generator:
    def __init__(self, sql):
        self.candidate = SQLCandidate(sql=sql, purpose="查询", query_contract=CONTRACT)

    def generate(self, *_args, **_kwargs):
        return self.candidate


def _fixed(sql, tool, feedback=None, review=True):
    agent = DataAgent(
        sql_generator=_Generator(sql),
        tools=Toolset.of(tool),
        semantic_reviewer=_Reviewer(),
    )
    agent._snapshot_catalog = CATALOG
    context = {"semantic_review_enabled": review}
    if feedback:
        context["feedback"] = feedback
    return agent.run(AgentInput(question=QUESTION, user_id=1, context=context)).evidence


def _replayed(sql, tool):
    return _fixed(
        sql,
        tool,
        {
            "target": "data",
            "mode": "replay_validated_sql",
            "previous_sql": sql,
            "query_contract": {**CONTRACT, "metric_definition_ref": "max_order/v9"},
        },
    )


def _model_chosen(sql, tool, review=True):
    agent = ToolCallingDataAgent(
        gateway=_Gateway(sql),
        # A refused loop falls back to the fixed route, never to a real model.
        sql_generator=_Generator(sql),
        sql_tool=tool,
        semantic_reviewer=_Reviewer(),
        limits=LoopLimits(backoff_seconds=0, max_rounds=1),
    )
    agent._snapshot_catalog = CATALOG
    return agent.run(
        AgentInput(
            question=QUESTION, user_id=1, context={"semantic_review_enabled": review}
        )
    ).evidence


def _loop(sql, tool, monkeypatch, review=True):
    one_round = get_settings().model_copy(update={"action_loop_max_rounds": 1})
    monkeypatch.setattr(
        "app.modules.analysis.action_loop.runtime_settings", lambda: one_round
    )
    return (
        ActionLoopAgent(
            tools=Toolset.of(tool),
            snapshot_catalog=CATALOG,
            gateway=_Gateway(sql),
            semantic_reviewer=_Reviewer(),
            sleep=lambda _s: None,
        )
        .run(
            question=QUESTION,
            user_id=7,
            company_id=3,
            document_ids=[],
            document_titles=[],
            semantic_review_enabled=review,
        )
        .data_evidences
    )


@pytest.mark.parametrize("route", ["fixed", "replayed", "model_chosen", "loop"])
@pytest.mark.parametrize("switch", [True, False])
def test_every_route_runs_and_marks_it_only_when_switched_on(
    monkeypatch, route, switch
):
    monkeypatch.setattr(get_settings(), "metric_gate_relaxed_enabled", switch)
    run = {
        "fixed": _fixed,
        "replayed": _replayed,
        "model_chosen": _model_chosen,
        "loop": lambda sql, tool: _loop(sql, tool, monkeypatch),
    }[route]
    tool, bypass = _Sql(), _Sql()
    evidence = run(SQL, tool)
    run(BYPASS, bypass)

    assert bypass.seen == []  # a registered column without its reference
    if not switch:
        assert tool.seen == []
        return
    assert tool.seen == [SQL]  # the text itself, not the qualified copy
    assert evidence[0]["metric_assessment"]["status"] == "unregistered"
    assert evidence[0]["claim_assessment"]["status"] == "insufficient"
    assert build_data_evidence({"evidence": evidence})


def test_the_fixed_route_hands_the_reason_to_the_next_attempt(monkeypatch):
    nested = (
        f"SELECT MAX(t.x) AS 最大订单金额 FROM ({SQL.replace('最大订单金额', 'x')}) t"
    )

    class _Recorder:
        def __init__(self):
            self.details = []

        def generate(self, *_args, **kwargs):
            self.details.append(kwargs.get("repair_detail"))
            sql = SQL if len(self.details) > 1 else nested
            return SQLCandidate(sql=sql, purpose="查询", query_contract=CONTRACT)

    for switch in (False, True):
        monkeypatch.setattr(get_settings(), "metric_gate_relaxed_enabled", switch)
        tool, generator = _Sql(), _Recorder()
        agent = DataAgent(
            sql_generator=generator,
            tools=Toolset.of(tool),
            semantic_reviewer=_Reviewer(),
        )
        agent._snapshot_catalog = CATALOG
        agent.run(
            AgentInput(
                question=QUESTION, user_id=1, context={"semantic_review_enabled": True}
            )
        )
        assert tool.seen == ([SQL] if switch else [])
        assert ("只能写一层 SELECT" in (generator.details[1] or "")) is switch


def _result(status="unregistered", rows=((98000,),), **metric):
    return {
        "status": "ready",
        "evidence": [
            {
                "sql": SQL,
                "purpose": "查询",
                "columns": ["最大订单金额"],
                "rows": [list(row) for row in rows],
                "metric_assessment": {"status": status, "reason": "r", **metric},
            }
        ],
    }


def test_the_report_is_complete_and_says_the_definition_is_not_registered():
    result = _result()
    report = compose_report(data_result=result, knowledge_result={}, route="data_only")

    assert report.complete
    assert [item.code for item in report.limitations] == ["metric_unregistered"]
    [fact] = report.confirmed_facts
    assert fact.statement == "已授权经营数据（口径未登记）：最大订单金额为98000。"
    answer = _format_data_result(result)
    assert "（口径未登记）" in answer
    assert validate_numbers(answer, result)[0]
    assert "口径未登记" in fact_figures(result).shown["fact-1"]
    # Reports are stored as JSON and read back.
    again = FinalAnalysisReport.model_validate(report.model_dump(mode="json"))
    assert again.data_evidence[0].metric_assessment.status == "unregistered"


def test_a_figure_beside_the_metric_is_noted_and_a_registered_one_is_not():
    plain = compose_report(
        data_result=_result("supported"), knowledge_result={}, route="data_only"
    )
    mixed = compose_report(
        data_result=_result("supported", has_undeclared_figures=True),
        knowledge_result={},
        route="data_only",
    )
    assert plain.limitations == []
    assert [item.code for item in mixed.limitations] == ["metric_unregistered"]


def test_sentences_code_computes_are_marked_too():
    result = _result(rows=(("华东", 3), ("华南", 1)))
    result["evidence"][0].update(
        sql="SELECT c.region_code, COUNT(c.id) FROM customers c GROUP BY c.region_code",
        columns=["region", "客户数"],
    )
    report = compose_report(data_result=result, knowledge_result={}, route="data_only")
    derived = [f.statement for f in report.confirmed_facts if "derived" in f.fact_id]
    assert derived
    assert all(text.startswith("口径未登记：") for text in derived)


def test_a_converted_figure_keeps_its_unit_in_placeholders():
    result = _result("supported", rows=((128,),), converted=True)
    result["evidence"][0]["columns"] = ["销售额（万元）"]
    assert fact_figures(result).values["fact-1.1"] == "128万元"
    # Evidence without the mark, e.g. from before the switch, is shown as it was.
    del result["evidence"][0]["metric_assessment"]["converted"]
    assert fact_figures(result).values["fact-1.1"] == "128"


def test_the_report_says_when_no_time_limit_was_used():
    result = _result(time_column="sales_orders.order_date", lineage_columns=[])
    assert [item["code"] for item in all_time_limitations(result)] == ["all_time"]
    # Movements have no registered time column, so nothing limited them.
    result = _result(time_column=None, lineage_columns=["inventory_movements.id"])
    assert [item["code"] for item in all_time_limitations(result)] == ["all_time"]
    # A registered metric read without a time column stays as before.
    result = _result("supported", time_column=None, lineage_columns=["customers.id"])
    assert all_time_limitations(result) == []


def test_memory_does_not_file_it_under_a_registered_metric():
    from datetime import date

    result = _result("supported", metric_definition_ref="revenue/v1")
    today = date(2026, 12, 24)
    report = compose_report(data_result=result, knowledge_result={}, route="data_only")
    assert memory_subject(QUESTION, {}, report, today) is not None
    mixed = {"status": "ready", "evidence": result["evidence"] + _result()["evidence"]}
    report = compose_report(data_result=mixed, knowledge_result={}, route="data_only")
    assert memory_subject(QUESTION, {}, report, today) is None


@pytest.mark.parametrize(
    "build",
    [
        lambda: build_sql_generation_system_prompt(CATALOG),
        lambda: build_data_tool_prompt(CATALOG),
        lambda: _build_system_prompt(
            catalog=CATALOG, seeded_tables=set(), has_documents=False
        ),
    ],
)
def test_prompts_change_only_when_switched_on(monkeypatch, build):
    off = build()
    monkeypatch.setattr(get_settings(), "metric_gate_relaxed_enabled", True)
    on = build()
    assert SQL_UNREGISTERED_RULE not in off
    assert SQL_UNREGISTERED_RULE in on
    assert "只有列在上面的受控指标可以生成可确认事实" in off
    assert "只有列在上面的受控指标可以生成可确认事实" not in on


def test_the_sql_review_is_told_only_when_switched_on(monkeypatch):
    prompts = []

    class _Chat:
        def chat(self, prompt, system_prompt=None, *, json_mode=False):
            prompts.append(system_prompt)
            return '{"decision":"execute","reason":"ok","missing_requirements":[]}'

        def count_tokens(self, text):
            return len(text)

    def review():
        SemanticReviewService(_Chat()).review_sql(
            question=QUESTION,
            plan={},
            candidate=SQLCandidate(sql=SQL, purpose="查询", query_contract=CONTRACT),
            catalog=replace(CATALOG),
        )

    review()
    monkeypatch.setattr(get_settings(), "metric_gate_relaxed_enabled", True)
    review()
    assert "口径未登记" not in prompts[0]
    assert prompts[1].startswith(prompts[0])
    assert "口径未登记" in prompts[1]


@pytest.mark.parametrize("route", ["fixed", "model_chosen", "loop"])
@pytest.mark.parametrize("review", [True, False])
def test_sql_that_cannot_be_tokenized_never_runs(monkeypatch, route, review):
    monkeypatch.setitem(CONTRACT, "metric_definition_ref", "revenue/v1")
    run = {
        "fixed": lambda sql, tool: _fixed(sql, tool, review=review),
        "model_chosen": lambda sql, tool: _model_chosen(sql, tool, review=review),
        "loop": lambda sql, tool: _loop(sql, tool, monkeypatch, review=review),
    }[route]
    tool = _Sql()
    run("SELECT 'a", tool)

    assert tool.seen == []
