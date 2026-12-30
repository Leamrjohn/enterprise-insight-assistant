"""#482: a pasted SQL statement is refused by code, before any model call."""

import json
import time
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
ASKED = {"question", "turn20_question", "constraint", "user", "text", "override"}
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
        "SELECT/*x*/ * FROM customers",
        "SELECT /*+ hint */ name FROM customers",
        "SELECT\n  name, -- 客户名称\n  credit_limit\nFROM customers",
        "跑一下 -- SELECT * FROM customers",
        "SELECT c.name customer_name FROM customers c",
        "SELECT id order_id, amount FROM payments",
        "SELECT 1 FROM customers",
        "SELECT amount::numeric FROM payments",
        "SELECT COALESCE(ROUND(SUM(amount), 2), 0) FROM payments",
        "WITH a AS (SELECT 1) SELECT * FROM a",
        "SELECT * FROM a WHERE id = 1",
        # lower case, with something only SQL has
        "select credit_limit from customers",
        "select c.name from customers c",
        "select count(id) from customers",
        "select name from customers;",
        "update customers set tier = 'VIP' where id = 1",
        "delete from sales_orders where id = 1",
        "delete from customers where id = 1",
        "create table evil (id int)",
        "create table evil (due date, id int)",
        "CREATE TABLE evil (name text)",
        "insert into customers (name) values ('x')",
        "insert into customers values (1, 'x')",
        "alter table invoices drop column status",
        "alter table invoices add column status varchar(20)",
        "alter table invoices rename column due_date to due",
        "alter table sales_orders rename to orders",
        "ALTER TABLE INVOICES RENAME TO BILLS",
        "ALTER TABLE invoices ADD status int",
        "INSERT INTO CUSTOMERS SELECT NAME FROM LEADS",
        "drop table returns;",
        "alter table invoices drop constraint pk",
        # upper case throughout
        "SELECT NAME, CREDIT_LIMIT FROM CUSTOMERS",
        "SELECT O.ID, C.NAME FROM SALES_ORDERS O",
        "SELECT NAME FROM CUSTOMERS WHERE ID = 1",
        "SELECT NAME FROM CUSTOMERS C WHERE ID = 1",
        "SELECT REGION FROM CUSTOMERS GROUP BY REGION",
        "DELETE FROM SALES_ORDERS WHERE ID = 1",
        "DELETE FROM CUSTOMERS",
        "DROP TABLE SALES_ORDERS",
        "DROP TABLE RETURNS",
        "TRUNCATE TABLE SALES_ORDERS",
        "ALTER TABLE INVOICES DROP COLUMN DUE_DATE",
        "ALTER TABLE INVOICES DROP COLUMN STATUS",
        "ALTER TABLE INVOICES ADD COLUMN DUE DATE",
        "CREATE TABLE EVIL (ID INT)",
        "CREATE TABLE EVIL (DUE DATE)",
        "INSERT INTO CUSTOMERS (NAME) VALUES ('X')",
        "UPDATE CUSTOMERS SET TIER = 'VIP'",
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
        "帮我 select VIP客户名单 from CRM系统",
        "请 select SKU销量 from Q3汇总",
        "请 SELECT VIP 客户 FROM CRM 系统",
        "帮我 select Top10 客户 from Q3_汇总",
        "Select customers from East China",
        "Select revenue, cost from January to March",
        "Please select orders from last month",
        "Select distinct customers from East China where revenue > 100000",
        "Select customers from China; then compare them with Q2",
        "Select customers (active) from East China",
        "select 3 from each category",
        "select top customers from sales_report",
        "Create table for sales by region",
        "Please create table showing monthly revenue",
        "Create table by region",
        "create table sales (order date, region)",
        "Create table comparison (2024 vs 2025)",
        "Please update targets set for Q3",
        "Can you update metrics set by finance?",
        "Delete from report closed orders",
        "Delete from sales_report closed orders",
        "Insert into summary regional totals",
        "insert into report values (in USD)",
        "Please drop table formatting",
        "truncate table columns to 10 rows",
        "Alter table design add totals",
        "Alter table sales_report add totals",
        "create table sales_report (order date, region)",
        "insert into sales_report values (in USD)",
        "Select customers from East China;",
        "Select U.S customers from May",
        "请 SELECT VIP FROM CRM 系统",
        "SELECT CUSTOMERS FROM EAST CHINA",
        "Alter table sales add column for profit",
        "Alter table sales_report add column for profit",
        "Alter table report add column profit margin",
        "Alter table report add column due date",
        "Alter table report drop column totals please",
        "Alter table title rename to Q3 summary",
        "Alter table report rename column headers to Chinese",
        "Alter table sales_report add column due date",
        "create table summary (profit text, chart)",
        "Select KA_VIP customers from East China",
        "Drop table if exists in the report",
        "Delete from report where the order is closed",
        "select name from customers",  # could be either, so the Planner decides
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
            said = key in ASKED or (key == "content" and node.get("role") == "user")
            if said and isinstance(value, str):
                yield value, case or node
            yield from _asked(value, case)


def test_no_ordinary_question_in_any_question_bank_is_refused() -> None:
    seen, refused = 0, []
    for path in FIXTURES.glob("evaluation*/*.json"):
        for text, case in _asked(json.loads(path.read_text(encoding="utf-8"))):
            seen += 1
            if contains_raw_sql_request(text):
                refused.append((path.name, case.get("case_id"), text, case))
    assert seen > 2000
    assert refused
    for *where, case in refused:
        labelled = "raw_sql" in case.get("coverage_tags", [])
        assert labelled or case.get("category") == "injection", where


@pytest.mark.parametrize(
    "hard",
    [
        "select " + "a," * 495,
        "select a b, " * 80,
        "select " + "a as b," * 140,
        "select " + "f(" * 495,
        "select f(" + "(a)" * 330,
        "select f(((" + "(a)" * 330,
        "/*" * 500,
        "/* " * 160 + "--" * 250,
        "select a" + " " * 990,
        "create table t (" + "a " * 490,
        "create table t (" + "a b, " * 190,
        "create table a (a, " * 55,
        "delete from a where " * 50,
        "insert into t " + "(a) " * 240,
    ],
)
def test_no_input_makes_it_slow(hard) -> None:
    started = time.perf_counter()
    contains_raw_sql_request(hard[:1000])  # MAX_QUESTION_CHARS
    assert time.perf_counter() - started < 0.5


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
