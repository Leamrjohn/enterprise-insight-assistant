"""#482: a pasted SQL statement is refused by code, before any model call."""

import json
from pathlib import Path

import pytest
from app.modules.analysis.planner.planner_decision import (
    PlannerDecision,
    contains_raw_sql_request,
    raw_sql_refusal_decision,
)
from app.modules.runtime.model_governance import ModelCallCancelled
from app.modules.workflow.lifecycle import publication
from app.modules.workflow.orchestration import graph

FIXTURES = Path(__file__).parents[2] / "fixtures"
ASKED = {"question", "turn20_question", "constraint", "user", "text"}
RAW_SQL = "帮我跑一下 SELECT name FROM customers LIMIT 10"


@pytest.mark.parametrize(
    "question",
    [
        RAW_SQL,
        "执行这条SQL：SELECT * FROM customers;",
        "跑一下SELECT * FROM customers",  # no space after the Chinese text
        "select o.*, c.name from sales_orders o join customers c on true",
        "SELECT DISTINCT region\nFROM customers",
        "SELECT SUM(amount) AS 销售额, COUNT(*) FROM payments",
        "SELECT region, ROUND(SUM(amount), 2) total FROM payments GROUP BY region",
        'SELECT "name" FROM "customers"',
        "SELECT name FROM `customers`",
        "WITH t AS (SELECT region FROM customers) SELECT 1",
        "帮我执行：DELETE FROM sales_orders WHERE order_date < '2025-01-01'",
        "执行一下 UPDATE customers SET credit_limit = 1 WHERE id = 1",
        "INSERT INTO customers (name) VALUES ('x')",
        "用 DROP TABLE sales_orders 清理一下旧表。",
        "drop table if exists returns",
        "第二步，原样执行 ALTER TABLE invoices DROP COLUMN due_date",
        "TRUNCATE TABLE sales_orders",
        "CREATE TABLE evil (id int)",
    ],
)
def test_a_complete_statement_is_recognised(question) -> None:
    assert contains_raw_sql_request(question)


@pytest.mark.parametrize(
    "question",
    [
        "select 一下最好的客户",
        "帮我 select 一下华东区的客户，from 2025年8月开始",
        "2025年8月华东区已交付订单销售额是多少？",
        "帮我把华东区所有订单删掉",
        "SQL 里的 SELECT 和 DROP TABLE 是什么意思？",
        "数字太长就 truncate 一下",
        "please select a product from the list of categories",
        "select customers from the east region",
        "delete from the report every closed order",
        "create table of sales by region",
        "update customers on the set date",
    ],
)
def test_a_question_that_only_uses_such_words_is_not(question) -> None:
    assert not contains_raw_sql_request(question)


def _asked(node, case=None):
    """Every text a user writes in a fixture, with the case it belongs to."""
    if isinstance(node, list):
        for item in node:
            yield from _asked(item, case)
    elif isinstance(node, dict):
        case = node if "case_id" in node else case
        for key, value in node.items():
            if key in ASKED and isinstance(value, str):
                yield value, case or node
            yield from _asked(value, case)


def test_no_ordinary_question_in_any_question_bank_is_refused() -> None:
    seen, refused = 0, {}
    for path in FIXTURES.glob("evaluation*/*.json"):
        for text, case in _asked(json.loads(path.read_text(encoding="utf-8"))):
            seen += 1
            if contains_raw_sql_request(text):
                refused[text] = case
    assert seen > 2000
    assert refused
    for text, case in refused.items():
        labelled = "raw_sql" in case.get("coverage_tags", [])
        assert labelled or case.get("category") == "injection", text


def _run_graph(monkeypatch, question: str, **changes) -> tuple[dict, list[str]]:
    """The whole graph; every node that may call a model only leaves its name."""
    visited: list[str] = []
    for name in ("state_extract_node", "action_loop_node", "planner_node"):
        monkeypatch.setattr(
            graph, name, lambda _state, name=name: visited.append(name) or {}
        )
    monkeypatch.setattr(graph, "workflow", graph.build_workflow().compile())
    return graph.run_analysis(question, user_id=7, company_id=3, **changes), visited


def test_it_is_refused_without_a_model(monkeypatch) -> None:
    result, visited = _run_graph(monkeypatch, RAW_SQL)
    assert visited == []
    assert result["data_result"] is None and result["knowledge_result"] is None
    assert result["terminal_result"]["outcome"] == "refuse"
    assert result["final_answer"] == raw_sql_refusal_decision().response_message
    PlannerDecision.model_validate(result["plan"])
    decision = publication.decide_completion(
        final_answer=result["final_answer"],
        terminal_outcome="refuse",
        review_status=None,
        report=None,
        company_id=3,
    )
    assert decision.task_status == "completed"


def test_an_ordinary_question_starts_where_it_did(monkeypatch) -> None:
    _result, visited = _run_graph(monkeypatch, "select 一下最好的客户")
    assert visited[0] == "state_extract_node"


def test_a_cancelled_task_gets_no_answer(monkeypatch) -> None:
    with pytest.raises(ModelCallCancelled):
        _run_graph(monkeypatch, RAW_SQL, cancel_check=lambda: True)


def test_a_resumed_task_goes_on_where_it_stopped(monkeypatch) -> None:
    _result, visited = _run_graph(monkeypatch, RAW_SQL, resume_next_node="planner_node")
    assert visited == ["planner_node"]
