"""Decision 33 (user #2151): database errors are told apart by SQLSTATE.

A wrong statement is rewritten in the node with the database's reason, never
replayed; a missing privilege is never retried and drops only the data side;
a dropped connection, restart or conflict is retried as before.
"""

import pytest
from app.modules.analysis.agent_protocol import AgentInput
from app.modules.analysis.data.data_agent import DataAgent
from app.modules.analysis.data.sql_generation import SQLCandidate
from app.modules.analysis.data.sql_tool import SQLTool
from app.modules.analysis.tool_protocol import ToolInput, ToolOutput
from app.modules.runtime.tool_guard import is_infrastructure_failure, outcome_of_failure
from app.modules.runtime.tools.errors import ErrorClass, classify
from app.modules.workflow.orchestration.failure_kinds import failure_kind
from app.modules.workflow.orchestration.node_outcome import stop_status
from app.modules.workflow.orchestration.nodes.smart_router import _smart_router_node
from app.modules.workflow.orchestration.router import (
    RETRYABLE_DATA_CODES,
    build_feedback,
    choose_next_action,
)
from psycopg import errors
from tests.unit.analysis.test_agents import FakeSQLGenerator, FakeSQLTool

SQL = "SELECT o.total_amount FROM sales_orders AS o"


def _tool_output(monkeypatch, error: Exception) -> ToolOutput:
    def raise_error(sql, allowed_tables, **kwargs):
        raise error

    monkeypatch.setattr(
        "app.modules.analysis.data.sql_tool.execute_readonly_sql", raise_error
    )
    return SQLTool().execute(ToolInput(parameters={"sql": SQL}))


@pytest.mark.parametrize(
    "error",
    [
        errors.InvalidDatetimeFormat("bad date"),  # 22007
        errors.DivisionByZero("x"),  # 22012
        errors.SyntaxError("x"),  # 42601
        errors.UndefinedColumn("x"),  # 42703
        errors.UndefinedTable("x"),  # 42P01
        errors.UndefinedFunction("x"),  # 42883
        # W4-2: these were replayed unchanged as if the database had been down.
        errors.DatatypeMismatch("x"),  # 42804
        errors.AmbiguousColumn("x"),  # 42702
        errors.CardinalityViolation("x"),  # 21000
        errors.FeatureNotSupported("x"),  # 0A000
    ],
)
def test_a_wrong_statement_is_repairable_with_the_database_reason(
    monkeypatch, error
) -> None:
    output = _tool_output(monkeypatch, error)
    assert output.error_code == "sql_statement_rejected"
    assert output.repairable is True
    assert output.model_feedback
    assert output.error_code not in RETRYABLE_DATA_CODES  # never replayed as-is


def test_a_wrong_schema_name_is_not_blamed_on_the_statement(monkeypatch) -> None:
    output = _tool_output(monkeypatch, errors.InvalidSchemaName("x"))  # 3F000
    assert output.error_code == "business_db_execution_failed"
    assert output.repairable is False


def test_a_missing_privilege_is_not_retried_and_drops_only_the_data_side(
    monkeypatch,
) -> None:
    output = _tool_output(monkeypatch, errors.InsufficientPrivilege("x"))
    assert output.error_code == "business_db_permission_denied"
    assert output.repairable is False
    assert output.error_code not in RETRYABLE_DATA_CODES
    # A configuration fault, not a user overstepping: the document side still answers.
    assert failure_kind(output.error_code) == "source_failed"


@pytest.mark.parametrize(
    "error",
    [
        errors.SerializationFailure("x"),  # 40001
        errors.DeadlockDetected("x"),  # 40P01
        errors.AdminShutdown("x"),  # 57P01
        errors.ConnectionException("x"),  # 08000
    ],
)
def test_a_passing_database_fault_is_retried_as_before(monkeypatch, error) -> None:
    output = _tool_output(monkeypatch, error)
    assert output.error_code == "business_db_execution_failed"
    assert output.repairable is False
    assert output.model_feedback is None
    assert output.error_code in RETRYABLE_DATA_CODES


def test_the_fixed_route_rewrites_a_rejected_statement_with_the_reason() -> None:
    first = SQLCandidate(sql=SQL + " WHERE o.order_date = '2025-08'", purpose="p")
    second = SQLCandidate(sql=SQL, purpose="p")
    generator = FakeSQLGenerator(outcomes=[first, second])
    tool = FakeSQLTool(
        [
            ToolOutput(
                success=False,
                error="经营数据查询语句被数据库拒绝。",
                error_code="sql_statement_rejected",
                repairable=True,
                model_feedback='invalid input syntax for type date: "2025-08"',
            ),
            ToolOutput(
                success=True, data={"columns": ["total_amount"], "rows": [(1,)]}
            ),
        ]
    )
    result = DataAgent(sql_generator=generator, sql_tool=tool).run(
        AgentInput(question="销售额是多少？", user_id=1)
    )
    assert result.success is True
    assert generator.calls[1]["repair_reason"] == "sql_statement_rejected"
    assert generator.calls[1]["previous_sql"] == first.sql
    assert "2025-08" in str(generator.calls[1]["repair_detail"])


def test_the_router_does_not_replay_a_rejected_statement() -> None:
    state = {
        "plan": {"route": "data_only"},
        "data_result": {
            "status": "failed",
            "error_code": "sql_statement_rejected",
            "candidate": {"sql": SQL},
        },
    }
    action, _ = choose_next_action(state)
    assert action != "retry_data"
    assert build_feedback(state, action, "x") is None or action != "retry_data"


# codex #2157: the missing grant gets its own class, so every layer treats it right.
def test_a_missing_privilege_is_a_config_fault_at_every_layer(monkeypatch) -> None:
    output = _tool_output(monkeypatch, errors.InsufficientPrivilege("x"))
    assert classify(output.error_code) is ErrorClass.CONFIG
    assert is_infrastructure_failure(output) is False  # ToolRuntime does not retry it
    assert (
        outcome_of_failure(output) == "unavailable"
    )  # the tool loop stops, no rewrite
    assert stop_status(output.error_code) == "failed"  # data_outcome, not "denied"


def test_a_hybrid_answer_keeps_its_documents_when_the_grant_is_missing() -> None:
    state = {
        "plan": {"route": "hybrid"},
        "data_outcome": {
            "status": stop_status("business_db_permission_denied"),
            "error_code": "business_db_permission_denied",
            "retry_hint": "stop",
        },
        "review_result": {
            "report": {
                "confirmed_facts": [],
                "document_findings": [{"finding_id": "d1"}],
                "limitations": [{"code": "data_unavailable"}],
            }
        },
    }
    step = _smart_router_node(state)
    assert step.update["terminal_result"]["outcome"] != "failed"
