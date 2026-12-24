"""W4-2 (decision 23): the router does not rerun a node for a failure that a
rerun already brought back unchanged; a different failure keeps its retry.

Only the SQL generator and the database are faked; no model is called.
"""

from functools import partial

import pytest
from app.modules.analysis.data.data_agent import DataAgent
from app.modules.analysis.data.sql_generation import SQLCandidate
from app.modules.analysis.tool_protocol import ToolOutput, Toolset
from app.modules.workflow.lifecycle.publication import (
    STOPPED_EARLY_REASONS,
    decide_completion,
)
from app.modules.workflow.lifecycle.recovery import recovery_decision_for_node
from app.modules.workflow.orchestration import nodes
from app.modules.workflow.orchestration.graph import build_workflow
from app.modules.workflow.orchestration.nodes import smart_router_node
from app.modules.workflow.orchestration.nodes.smart_router import BLOCKED_RETRY_REASONS
from tests.unit.analysis.test_agents import FakeSQLGenerator, FakeSQLTool

SQL = (
    'SELECT SUM(o.total_amount) AS "销售额" FROM sales_orders AS o '
    "WHERE o.status = 'delivered' "
    "AND o.order_date >= DATE '2025-08-01' AND o.order_date < DATE '2025-09-01'"
)
CANDIDATE = SQLCandidate(
    sql=SQL,
    purpose="查询销售额",
    query_contract={
        "required_concepts": ["销售额"],
        "expected_columns": ["销售额"],
        "result_kind": "aggregate",
        "metric_definition_ref": "revenue/v1",
        "time_scope_column": "sales_orders.order_date",
    },
)
DOWN = ToolOutput(
    success=False,
    error="经营数据查询暂时无法完成。",
    error_code="business_db_execution_failed",
)
ROWS = ToolOutput(success=True, data={"columns": ["销售额"], "rows": [(100,)]})


def _run_data_question(monkeypatch, outputs: list[ToolOutput]):
    tool = FakeSQLTool(outputs)
    generator = FakeSQLGenerator(CANDIDATE)
    monkeypatch.setattr(
        nodes.data, "build_toolset", lambda *_: Toolset({"sql_query": tool})
    )
    monkeypatch.setattr(
        nodes.data, "DataAgent", partial(DataAgent, sql_generator=generator)
    )
    state = (
        build_workflow()
        .compile()
        .invoke(
            {
                "question": "销售额是多少？",
                "user_id": 1,
                "plan": {"action": "analyze", "route": "data_only"},
                "resume_next_node": "data_node",
                "external_retry_count": 0,
                "max_external_retries": 2,
            }
        )
    )
    return state, [call.parameters["sql"] for call in tool.inputs], generator


def test_a_passing_database_fault_is_retried_and_answers(monkeypatch) -> None:
    state, executed, generator = _run_data_question(monkeypatch, [DOWN, ROWS])

    assert executed == [SQL, SQL]
    assert len(generator.calls) == 1  # replayed, not written again
    assert state["loop_stop_reason"] == "evidence_complete"
    assert state["data_result"]["status"] == "ready"


def test_a_database_that_stays_down_is_not_asked_a_third_time(monkeypatch) -> None:
    state, executed, _ = _run_data_question(monkeypatch, [DOWN, DOWN, DOWN])

    assert executed == [SQL, SQL]
    assert state["external_retry_count"] == 1
    assert state["terminal_result"]["reason"] == "repeated_failure"
    assert state["terminal_result"]["rejected_by"] == "retryable_data_failure"


CHECKS_PASSED = {
    "schema_valid": True,
    "schema_errors": [],
    "numbers_valid": True,
    "number_errors": [],
}


def _unsupported(
    sql: str = SQL, *, question: str = "销售额是多少？", code="sql_semantic_unsupported"
) -> dict:
    result = {
        "status": "insufficient_evidence",
        "error_code": code,
        "candidate": {"sql": sql, "missing_requirements": ["模型写的话"]},
    }
    return {
        "plan": {"route": "hybrid", "resolved_question": question},
        "final_answer": "可用数据不足以回答该问题。",
        "data_result": result,
        "data_outcome": {
            "status": "repairable_error",
            "error_code": code,
            "retry_hint": "repair",
        },
        "review_result": {},
    }


def _contract_gap(*missing: str) -> dict:
    state = _unsupported(code="query_contract_incomplete")
    state["data_result"]["candidate"]["missing_requirements"] = list(missing)
    return state


def _invalid(*errors: str) -> dict:
    return {
        "plan": {"route": "data_only"},
        "final_answer": "销售额为 100。",
        "data_result": {"status": "ready", "evidence": [{"sql": SQL}]},
        "review_result": {
            "answer_validation": {"numbers_valid": False, "number_errors": list(errors)}
        },
    }


def _data_down(knowledge: dict | None = None, **candidate) -> dict:
    return {
        "plan": {"route": "hybrid"},
        "data_result": {
            "status": "failed",
            "error_code": "business_db_execution_failed",
            "candidate": candidate or None,
        },
        "data_outcome": {
            "status": "retryable_error",
            "error_code": "business_db_execution_failed",
            "retry_hint": "retry",
        },
        "knowledge_result": knowledge or {"status": "ready"},
        "review_result": {},
    }


def _two_rounds(first: dict, second: dict) -> dict:
    """The router's update after a first failed round, its rerun and a second one."""
    routed = smart_router_node({"external_retry_count": 0, **first})
    assert routed["routing_action"] != "stop"
    return smart_router_node({**first, **routed, **second})


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (_unsupported(), _unsupported()),
        # Only the layout of the statement, or the words of the plan, changed.
        (_unsupported(), _unsupported(SQL.replace(" FROM", "\n  FROM"))),
        (_unsupported(), _unsupported(question="请问销售额一共多少？")),
        (_invalid("数字 6 没有依据"), _invalid("数字 6 没有依据")),
        (_contract_gap("退款率"), _contract_gap("退款率")),
        # The tool loop names no statement, the fixed path then does.
        (_data_down(), _data_down(sql=SQL)),
        # The document side of a data retry may end differently every time.
        (
            _data_down(),
            _data_down({"status": "failed", "error_code": "rag_search_unavailable"}),
        ),
        # A review that passed its checks, then one that recorded none.
        (
            {**_data_down(), "review_result": {"answer_validation": CHECKS_PASSED}},
            _data_down(),
        ),
    ],
)
def test_the_same_failure_stops(first, second) -> None:
    result = _two_rounds(first, second)
    assert result["routing_action"] == "stop"
    assert result["loop_stop_reason"] == "repeated_failure"


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (_unsupported(), _unsupported(SQL + " AND o.region = '华东'")),
        (_unsupported(), _unsupported(code="query_contract_incomplete")),
        (_unsupported(), _invalid("数字 6 没有依据")),
        (_invalid("数字 6 没有依据"), _invalid("数字 7 没有依据")),
        # One gap closed on the same statement is progress.
        (_contract_gap("客单价", "退款率"), _contract_gap("客单价")),
    ],
)
def test_a_different_failure_keeps_its_retry(first, second) -> None:
    assert _two_rounds(first, second)["routing_action"] == "replan"


def test_history_saved_before_this_change_does_not_block_a_retry() -> None:
    old = [{"attempt": 0, "action": "replan", "reason": "data_repairable_error"}]
    result = smart_router_node(
        {"external_retry_count": 1, "loop_history": old, **_unsupported()}
    )
    assert result["routing_action"] == "replan"


@pytest.mark.parametrize(
    "node", ["planner_node", "data_node", "knowledge_node", "reviewer_node"]
)
def test_no_rerun_or_recovery_forgets_the_failures(node) -> None:
    decision = recovery_decision_for_node(node)
    assert decision is not None
    assert "loop_history" not in decision.invalidated_state_keys


def test_every_blocked_retry_is_published_as_cut_short() -> None:
    # One missing here would let a rejected round publish as a full answer.
    assert BLOCKED_RETRY_REASONS <= STOPPED_EARLY_REASONS


def test_a_repeated_failure_never_counts_as_a_full_answer() -> None:
    terminal = _two_rounds(_unsupported(), _unsupported())["terminal_result"]
    assert terminal == {
        "outcome": "insufficient_evidence",
        "reason": "repeated_failure",
        "rejected_by": "data_repairable_error",
    }
    decision = decide_completion(
        final_answer="可用数据不足以回答该问题。",
        terminal_outcome=terminal["outcome"],
        terminal_reason=terminal["reason"],
        review_status="completed",
        report=None,
        company_id=1,
    )
    assert decision.task_status == "incomplete"
    assert decision.publication == "not_published"
