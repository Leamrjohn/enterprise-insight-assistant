"""#318: a rewrite that repeats the SQL just refused is not run or reviewed again."""

from types import SimpleNamespace

import pytest
from app.modules.analysis.agent_protocol import AgentInput
from app.modules.analysis.data.data_agent import DataAgent
from app.modules.analysis.data.sql_candidate import SQLCandidate
from app.modules.analysis.data.sql_tool import SQLTool
from app.modules.analysis.tool_protocol import ToolInput, ToolOutput
from tests.unit.analysis.test_agents import FakeSQLGenerator, FakeSQLTool

SQL = "SELECT o.total_amount FROM sales_orders AS o"
CONTRACT = {
    "required_concepts": ["销售额"],
    "expected_columns": ["revenue"],
    "result_kind": "aggregate",
}
ROWS = ToolOutput(success=True, data={"columns": ["total_amount"], "rows": [(1,)]})


def _refusal(code: str) -> ToolOutput:
    return ToolOutput(success=False, error="被拒", error_code=code, repairable=True)


def _candidate(sql: str = SQL, contract: dict | None = None) -> SQLCandidate:
    return SQLCandidate(sql=sql, purpose="p", query_contract=contract)


def _run(candidates, outputs):
    generator = FakeSQLGenerator(outcomes=candidates)
    tool = FakeSQLTool(outputs)
    agent = DataAgent(sql_generator=generator, sql_tool=tool)
    output = agent.run(AgentInput(question="销售额是多少？", user_id=1))
    return output, generator.calls, tool.inputs


@pytest.mark.parametrize(
    "code", ["sql_validation_error", "sql_semantic_error", "sql_statement_rejected"]
)
def test_the_same_refused_sql_runs_once(code) -> None:
    output, asked, ran = _run([_candidate(), _candidate()], [_refusal(code)] * 2)

    assert (len(asked), len(ran)) == (2, 1)
    # What the router reads is what a second refusal gave.
    assert (output.success, output.error, output.error_code) == (False, "被拒", code)
    assert output.evidence == [{"sql": SQL, "purpose": "p", "query_contract": None}]
    assert output.attempts == {
        "model_attempts": 2,
        "sql_attempts": 1,
        "rejections": [
            {"code": "sql_repeated", "reason": "被拒", "metric_ref": None, "sql": SQL}
        ],
    }


def test_the_real_tool_refuses_the_same_sql_the_same_way(monkeypatch) -> None:
    """Refused by the validator, before any connection is opened."""
    sql = "SELECT u.email FROM users AS u"
    tool, ran = SQLTool(), []
    refusals = [tool.execute(ToolInput({"sql": sql})) for _ in range(2)]
    assert refusals[0] == refusals[1]
    assert refusals[0].error_code == "sql_validation_error"

    execute = tool.execute
    monkeypatch.setattr(tool, "execute", lambda i: ran.append(i) or execute(i))
    generator = FakeSQLGenerator(outcomes=[_candidate(sql)] * 2)
    output = DataAgent(sql_generator=generator, sql_tool=tool).run(
        AgentInput(question="q", user_id=1)
    )

    assert len(ran) == 1
    assert (output.error, output.error_code) == (
        refusals[0].error,
        "sql_validation_error",
    )


@pytest.mark.parametrize("code", ["sql_statement_timeout", "mcp_transport_unavailable"])
def test_a_failure_that_may_pass_next_time_is_tried_again(code) -> None:
    output, _, ran = _run([_candidate(), _candidate()], [_refusal(code), ROWS])

    assert output.success and len(ran) == 2


def test_a_changed_sql_still_runs() -> None:
    output, _, ran = _run(
        [_candidate(), _candidate(SQL + " LIMIT 5")],
        [_refusal("sql_validation_error"), ROWS],
    )

    assert output.success and len(ran) == 2


def test_the_same_sql_is_not_reviewed_again() -> None:
    """Nor with another contract, nor when a second review would refuse it: the
    refusal of the tool, which reads only the SQL, is what the router gets."""
    reviewed: list[str] = []

    def review_sql(*, candidate, **_kwargs):
        reviewed.append(candidate.sql)
        if len(reviewed) == 1:
            return SimpleNamespace(decision="execute")
        return SimpleNamespace(decision="repair", reason="r", missing_requirements=[])

    # A registered metric, so the metric gate lets the SQL through to the tool.
    candidate = _candidate(
        "SELECT SUM(o.total_amount) AS revenue FROM sales_orders o "
        "WHERE o.status = 'delivered' AND o.order_date >= DATE '2025-01-01' "
        "AND o.order_date < DATE '2025-02-01'",
        {
            **CONTRACT,
            "metric_definition_ref": "revenue/v1",
            "time_scope_column": "sales_orders.order_date",
        },
    )
    changed = candidate.model_copy(deep=True)
    changed.query_contract.required_concepts = ["回款"]
    tool = FakeSQLTool([_refusal("sql_validation_error")] * 2)
    output = DataAgent(
        sql_generator=FakeSQLGenerator(outcomes=[candidate, changed]),
        sql_tool=tool,
        semantic_reviewer=SimpleNamespace(review_sql=review_sql),
    ).run(
        AgentInput(question="q", user_id=1, context={"semantic_review_enabled": True})
    )

    assert output.error_code == "sql_validation_error"
    assert len(reviewed) == 1
    assert [call.parameters for call in tool.inputs] == [{"sql": candidate.sql}]


def test_a_rewrite_for_missing_columns_that_repeats_the_sql_does_not_run() -> None:
    same = _candidate(contract=CONTRACT)
    output, asked, ran = _run([same, same], [ROWS, ROWS])

    assert (len(asked), len(ran)) == (2, 1)
    assert (output.success, output.error_code) == (False, "invalid_result_shape")
    # The first result is kept, with its rows.
    assert output.evidence[0]["rows"] == [[1]]
    codes = [item["code"] for item in output.attempts["rejections"]]
    assert codes == ["invalid_result_shape", "sql_repeated"]
