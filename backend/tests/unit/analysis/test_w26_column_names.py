"""W2-6 (decision 58): machine column names, shown to users by one rule."""

import json
from types import SimpleNamespace

import pytest
from app.core.config.flags import FeatureFlags
from app.core.gateway.base import ToolChatResponse
from app.core.settings import get_settings
from app.modules.analysis.action_loop import _build_system_prompt
from app.modules.analysis.agent_protocol import AgentInput
from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
from app.modules.analysis.data.data_agent import DataAgent
from app.modules.analysis.data.sql_candidate import SQLCandidate
from app.modules.analysis.data.sql_generation import (
    SQL_ALIAS_RULE,
    SQL_COLUMN_NAME_RULE,
    SQLGenerationService,
)
from app.modules.analysis.data.tool_agent import (
    ToolCallingDataAgent,
    build_data_tool_prompt,
    data_tool_specs,
)
from app.modules.analysis.metrics.facts import (
    build_confirmed_facts,
    build_data_evidence,
    column_labels,
)
from app.modules.analysis.metrics.metric_catalog import METRIC_DEFINITIONS
from app.modules.analysis.tool_protocol import ToolOutput, Toolset
from app.modules.reporting.composer import compose_report
from app.modules.reporting.numeric_validation import validate_numbers
from app.modules.runtime import model_governance

# --- display names ---


def test_every_metric_has_its_own_machine_name_without_digits() -> None:
    names = [definition.column_name for definition in METRIC_DEFINITIONS.values()]
    assert len(set(names)) == len(names)
    assert all(name.replace("_", "").isalpha() and name.islower() for name in names)


@pytest.mark.parametrize(
    ("columns", "metric_ref", "labels"),
    [
        (["region", "revenue"], "revenue/v1", ["区域", "销售额"]),
        (
            ["gross_profit", "revenue"],
            "revenue/v1,gross_profit/v1",
            ["毛利", "销售额"],
        ),
        # Another metric's name on a column this query never declared.
        (
            ["revenue", "gross_profit"],
            "revenue/v1",
            ["销售额", "gross_profit（列名未登记）"],
        ),
        (["revenue"], None, ["revenue（列名未登记）"]),
        # Two unregistered columns stay apart.
        (["aov", "tier"], None, ["aov（列名未登记）", "tier（列名未登记）"]),
        # Two names for one label stay apart too, in either order.
        (["销售额", "total_sales"], None, ["销售额", "销售额（total_sales）"]),
        (["total_sales", "销售额"], None, ["销售额（total_sales）", "销售额"]),
        (["客户名称"], None, ["客户名称"]),
        # The model's own numbers or sentences never enter a fact.
        (
            ["region", "revenue_2025_07", "Fell due to pricing"],
            None,
            ["区域", "第二列（列名未登记）", "第三列（列名未登记）"],
        ),
    ],
)
def test_column_labels(columns, metric_ref, labels) -> None:
    assert column_labels(columns, metric_ref) == labels


def _data_result(columns, rows, metric_ref=None) -> dict:
    evidence: dict = {"columns": columns, "rows": rows}
    if metric_ref:
        evidence["metric_assessment"] = {
            "status": "supported",
            "reason": "ok",
            "metric_definition_ref": metric_ref,
        }
    return {"status": "ready", "evidence": [evidence]}


def test_only_the_reports_table_headers_are_relabelled() -> None:
    data_result = _data_result(
        ["month", "revenue", "revenue_2025_07"], [["2025-08-01", 5, 7]], "revenue/v1"
    )
    before = json.dumps(data_result)
    facts = build_confirmed_facts(build_data_evidence(data_result))

    report = compose_report(
        data_result=data_result, knowledge_result={}, route="data_only"
    )

    assert report.data_evidence[0].columns == [
        "月份",
        "销售额",
        "revenue_2025_07（列名未登记）",
    ]
    assert report.confirmed_facts == facts
    assert facts[0].statement == (
        "已授权经营数据：月份为2025-08-01，销售额为5，第三列（列名未登记）为7。"
    )
    assert validate_numbers(facts[0].statement, data_result) == (True, [])
    assert json.dumps(data_result) == before


# --- percent columns ---


@pytest.mark.parametrize(
    ("column", "value", "answer", "valid"),
    [
        ("growth_rate", "12.5", "12.5%", True),
        ("growth_rate", "0.125", "12.5%", True),
        ("growth_pct", "0.125", "12.5%", True),
        ("share", "35", "35%", True),
        # The last word decides: these are counts and amounts.
        ("share_count", "50", "50%", False),
        ("low_rate_orders", "50", "50%", False),
        ("corporate", "50", "50%", False),
        ("growth_rate", "12.5", "13.5%", False),
    ],
)
def test_percent_rule_reads_machine_names(column, value, answer, valid) -> None:
    result = _data_result([column], [[value]])
    assert validate_numbers(answer, result)[0] is valid
    keyed = {"evidence": [{"rows": [{column: value}]}]}
    assert validate_numbers(answer, keyed)[0] is valid


# --- one repair on the fixed route ---

CONTRACT = {
    "required_concepts": ["销售额"],
    "expected_columns": ["revenue"],
    "result_kind": "aggregate",
}


def _candidate(sql: str, **contract) -> SQLCandidate:
    return SQLCandidate(sql=sql, purpose="p", query_contract={**CONTRACT, **contract})


FIRST = _candidate("SELECT 1 AS total")
SECOND = _candidate("SELECT 1 AS revenue")


def _result(columns, rows) -> ToolOutput:
    return ToolOutput(success=True, data={"columns": columns, "rows": rows})


MISSING = _result(["total"], [(1,)])


def _run(candidates, outputs, *, route="data_only"):
    calls: list[dict] = []
    remaining, results = iter(candidates), iter(outputs)

    def generate(question, **kwargs):
        calls.append(kwargs)
        step = next(remaining)
        if isinstance(step, Exception):
            raise step
        return step

    agent = DataAgent(
        sql_generator=SimpleNamespace(generate=generate),
        sql_tool=SimpleNamespace(execute=lambda input: next(results)),
    )
    output = agent.run(
        AgentInput(question="q", user_id=1, context={"plan": {"route": route}})
    )
    return output, calls


def test_a_missing_column_is_repaired_once_with_the_reason() -> None:
    output, calls = _run([FIRST, SECOND], [MISSING, _result(["revenue"], [(1,)])])

    assert output.success and output.evidence[0]["columns"] == ["revenue"]
    assert calls[1]["repair_reason"] == "result_columns_missing"
    assert calls[1]["previous_sql"] == FIRST.sql
    assert calls[1]["repair_detail"] == (
        "查询未返回约定的业务结果列：revenue；实际返回的列：total"
    )
    assert output.attempts["model_attempts"] == output.attempts["sql_attempts"] == 2
    assert output.attempts["rejections"][0]["code"] == "invalid_result_shape"


@pytest.mark.parametrize(
    ("second", "result"),
    [
        (SECOND, MISSING),
        # No rows after a rewrite is not "no records": the first result had some.
        (SECOND, _result(["revenue"], [])),
        # Promising less than agreed does not pass.
        (_candidate("SELECT 1 AS total", expected_columns=["total"]), MISSING),
        (model_governance.ModelBudgetExceeded("spent"), None),
        (
            SECOND,
            ToolOutput(success=False, error="x", error_code="sql_execution_failed"),
        ),
    ],
)
def test_a_repair_that_does_not_prove_the_answer_keeps_the_first_outcome(
    second, result
) -> None:
    output, calls = _run([FIRST, second], [MISSING, result])

    assert len(calls) == 2
    assert (output.success, output.error_code) == (False, "invalid_result_shape")
    assert output.evidence[0]["sql"] == FIRST.sql
    # Every SQL that ran is kept, to see whether the rewrite helps.
    kept = [rejection["sql"] for rejection in output.attempts["rejections"]]
    ran = [FIRST.sql] + ([second.sql] if result else [])
    assert kept == ran


def test_every_gate_reads_the_first_agreement(monkeypatch) -> None:
    """The main route: a rewrite may not swap the metric or drop the assertion."""
    metric = {
        "metric_definition_ref": "revenue/v1",
        "time_scope_column": "sales_orders.order_date",
        "numeric_assertion": {"column": "revenue", "operator": "equals", "value": 9},
    }
    where = "WHERE o.status = 'delivered' AND o.order_date >= DATE '2025-01-01' "
    where += "AND o.order_date < DATE '2025-02-01'"
    sql = "SELECT SUM(o.total_amount) AS {} FROM sales_orders o " + where
    first = _candidate(sql.format("total"), **metric)
    looser = _candidate(
        sql.format("revenue"), metric_definition_ref="delivered_order_count/v1"
    )
    reviewed: list = []

    def review_sql(*, candidate, **kwargs):
        reviewed.append(candidate.query_contract)
        return SimpleNamespace(decision="execute")

    candidates = iter([first, looser])
    results = iter([MISSING, _result(["revenue"], [(1,)])])
    agent = DataAgent(
        sql_generator=SimpleNamespace(generate=lambda *a, **k: next(candidates)),
        sql_tool=SimpleNamespace(execute=lambda input: next(results)),
        semantic_reviewer=SimpleNamespace(review_sql=review_sql),
    )
    plan = {"route": "data_only", "intent": {"required_capabilities": ["销售额"]}}
    output = agent.run(
        AgentInput(
            question="q",
            user_id=1,
            context={"plan": plan, "semantic_review_enabled": True},
        )
    )

    assert output.success
    assert reviewed == [first.query_contract] * 2
    evidence = output.evidence[0]
    assert evidence["query_contract"] == first.query_contract.model_dump()
    assert evidence["metric_assessment"]["metric_definition_ref"] == "revenue/v1"
    assert evidence["claim_assessment"]["status"] == "refuted"


def test_the_tool_route_that_falls_back_also_repairs() -> None:
    candidates = iter([FIRST, SECOND])
    results = iter([MISSING, _result(["revenue"], [(1,)])])
    agent = ToolCallingDataAgent(
        sql_generator=SimpleNamespace(generate=lambda *a, **k: next(candidates)),
        tools=Toolset({"sql_query": SimpleNamespace(execute=lambda i: next(results))}),
        gateway=SimpleNamespace(
            count_tokens=len,
            chat_with_tools=lambda *a, **k: ToolChatResponse("不会"),
        ),
        data_source=SimpleNamespace(),
        snapshot_catalog=CATALOG,
    )
    output = agent.run(AgentInput(question="q", user_id=1, context={}))

    assert output.attempts["switched_to_fixed"] == "answered_in_text"
    assert output.success and output.evidence[0]["columns"] == ["revenue"]


@pytest.mark.parametrize(
    "result",
    [
        _result(["region", "revenue"], [("华东", None)]),  # W2-1: nothing measured
        _result([], []),
        _result(["revenue"], [(1, 2)]),
        _result(["revenue"], []),
    ],
)
def test_other_unusable_results_are_not_repaired(result) -> None:
    sql = "SELECT '华东' AS region, SUM(o.total_amount) AS revenue FROM sales_orders o"
    output, calls = _run([_candidate(sql)], [result])
    assert not output.success and len(calls) == 1


@pytest.mark.parametrize(
    ("route", "used", "repaired"),
    [
        ("data_only", 9_736, True),
        ("data_only", 12_576, False),
        ("hybrid", 7_400, True),
        ("hybrid", 7_904, False),
    ],
)
def test_the_repair_leaves_budget_for_the_rest_of_the_task(
    route, used, repaired
) -> None:
    limits = get_settings()
    task = SimpleNamespace(
        id=1,
        model_budget_snapshot={
            "max_calls": limits.analysis_task_model_max_calls,
            "max_calls_per_node": limits.analysis_task_model_max_calls_per_node,
            "max_total_tokens": limits.analysis_task_model_max_total_tokens,
        },
        model_budget_usage={
            "calls": 3,
            "tokens": used,
            "calls_by_node": {"planner": 1, "data": 2},
        },
    )
    db = SimpleNamespace(get=lambda *a, **k: task)
    with model_governance.model_call_scope(
        db, task=task, attempt=SimpleNamespace(), node_name="data"
    ):
        output, calls = _run(
            [FIRST, SECOND], [MISSING, _result(["revenue"], [(1,)])], route=route
        )
    assert (output.success, len(calls)) == (repaired, 2 if repaired else 1)


# --- prompts behind the switch ---

CATALOG = SnapshotCatalog(
    tables={"sales_orders": frozenset({"id", "order_date", "status", "total_amount"})},
    joins=frozenset(),
)


def _model_visible_text() -> list[str]:
    prompts: list[str] = []

    def chat(prompt, system_prompt=None, json_mode=False):
        prompts.append(f"{system_prompt}\n{prompt}")
        return SECOND.model_dump_json()

    for catalog in (CATALOG, None):
        service = SQLGenerationService(SimpleNamespace(chat=chat), catalog=catalog)
        service.generate("销售额是多少")
        service.generate("销售额是多少", repair_reason="result_columns_missing")
    return [
        *prompts,
        build_data_tool_prompt(CATALOG),
        _build_system_prompt(catalog=CATALOG, seeded_tables=set(), has_documents=False),
        json.dumps([s.to_openai() for s in data_tool_specs()], ensure_ascii=False),
    ]


def test_prompts_ask_for_machine_names_only_when_enabled(monkeypatch) -> None:
    flag = "sql_machine_column_names_enabled"
    chinese = ("中文业务别名", "中文列名", "中文结果列", "中文别名", 'AS \\"销售额')
    assert FeatureFlags.model_fields[flag].default is False

    monkeypatch.setattr(get_settings(), flag, False)
    off = _model_visible_text()
    monkeypatch.setattr(get_settings(), flag, True)
    on = _model_visible_text()

    assert all(any(word in text for word in chinese) for text in off)
    assert not any(SQL_COLUMN_NAME_RULE in text for text in off)
    assert not any(word in text for word in chinese for text in on)
    # Same places as the old rule; the legacy prompt without a catalog has neither.
    assert [SQL_ALIAS_RULE in text for text in off] == [
        SQL_COLUMN_NAME_RULE in text for text in on
    ]
