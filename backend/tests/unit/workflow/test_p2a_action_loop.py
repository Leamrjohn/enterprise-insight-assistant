"""P2a-2 tests: ACTION_LOOP_MODE rollout, cross-source action loop, budget split,
insufficient remaining budget -> ModelBudgetExceeded, action_loop_incomplete -> partial,
plan.requested_output_mode / analysis_depth alignment, and static fallback."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from app.core.gateway.base import (
    ModelGateway,
    ToolCall,
    ToolCallingUnsupportedError,
    ToolChatResponse,
)
from app.core.settings import get_settings
from app.modules.analysis.action_loop import ActionLoopAgent
from app.modules.analysis.agent_protocol import AgentInput
from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
from app.modules.analysis.tool_protocol import Tool, ToolInput, ToolOutput, Toolset
from app.modules.reporting.composer import NO_MATCHING_RECORDS, compose_report
from app.modules.reporting.reviewer_agent import ReviewerAgent
from app.modules.reporting.schemas import FinalAnalysisReport, has_gaps
from app.modules.reporting.semantic_review import EvidenceSemanticReview
from app.modules.reporting.suspicions import evidence_sql
from app.modules.runtime import model_governance
from app.modules.runtime.model_governance import (
    ACTION_LOOP_NODE_NAME,
    ACTION_LOOP_RESERVED_DOWNSTREAM_CALLS,
    ACTION_LOOP_RESERVED_DOWNSTREAM_TOKENS,
    ModelBudgetExceeded,
    compute_action_loop_budget,
)
from app.modules.workflow import tasks
from app.modules.workflow.lifecycle.publication import (
    answer_result,
    approved_decision,
    decide_completion,
    report_has_answer,
)
from app.modules.workflow.orchestration import graph as graph_module
from app.modules.workflow.orchestration import toolsets
from app.modules.workflow.orchestration.nodes import action_loop as action_loop_node_mod
from app.modules.workflow.orchestration.nodes.reviewer import _reviewer_node
from app.modules.workflow.orchestration.nodes.smart_router import _smart_router_node

CATALOG = SnapshotCatalog(
    tables={
        "sales_orders": frozenset(
            {"id", "customer_id", "total_amount", "order_date", "status"}
        ),
        "customers": frozenset({"id", "region_code", "tier"}),
    },
    joins=frozenset({("sales_orders", "customer_id", "customers", "id")}),
    # As in the business database; #270: a blank total proves "no records" only then.
    not_null_columns=frozenset({("sales_orders", "total_amount")}),
)


class _ScriptedGateway(ModelGateway):
    def __init__(self, responses: list[Any]) -> None:
        self.responses = list(responses)
        self.requests: list[list[dict]] = []
        self.offered_tools: list[list[str]] = []

    def chat(self, prompt, system_prompt=None, *, json_mode=False):
        raise AssertionError("chat() should not be called by action loop")

    def chat_with_tools(self, messages, tools, *, tool_choice="auto"):
        self.requests.append([dict(m) for m in messages])
        self.offered_tools.append([t["function"]["name"] for t in tools])
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def count_tokens(self, text):
        return len(text)


class _FakeTool(Tool):
    def __init__(self, tool_name: str, handler) -> None:
        self._name = tool_name
        self._handler = handler
        self.calls: list[dict[str, Any]] = []

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return f"fake {self._name}"

    def execute(self, input: ToolInput) -> ToolOutput:
        self.calls.append(dict(input.parameters))
        return self._handler(input.parameters)


def _sql_contract() -> dict[str, Any]:
    return {
        "required_concepts": ["销售额"],
        "expected_columns": ["销售额"],
        "result_kind": "aggregate",
        "empty_result_policy": "no_matching_records",
        "metric_definition_ref": "revenue/v1",
        "time_scope_column": "sales_orders.order_date",
    }


def _sql_args() -> str:
    return json.dumps(
        {
            "sql": (
                'SELECT SUM(o.total_amount) AS "销售额" FROM sales_orders o '
                "WHERE o.status = 'delivered' "
                "AND o.order_date >= '2025-08-01' AND o.order_date < '2025-09-01'"
            ),
            "purpose": "统计2025年8月销售额",
            "query_contract": _sql_contract(),
        },
        ensure_ascii=False,
    )


# --- 1. Rollout gate & authenticated company_id allowlist -----------------------


def test_action_loop_gate_off_and_allowlist_use_authenticated_company_id(monkeypatch):
    off = get_settings().model_copy(
        update={"action_loop_mode": "off", "action_loop_company_ids": [42]}
    )
    monkeypatch.setattr(toolsets, "runtime_settings", lambda: off)
    assert toolsets.action_loop_enabled(42) is False
    assert (
        graph_module._route_after_state_extract({"company_id": 42})  # type: ignore[arg-type]
        == "planner_node"
    )

    allow = get_settings().model_copy(
        update={"action_loop_mode": "allowlist", "action_loop_company_ids": [42]}
    )
    monkeypatch.setattr(toolsets, "runtime_settings", lambda: allow)
    assert toolsets.action_loop_enabled(42) is True
    assert toolsets.action_loop_enabled(99) is False
    assert toolsets.action_loop_enabled(None) is False
    assert (
        graph_module._route_after_state_extract({"company_id": 42})  # type: ignore[arg-type]
        == "action_loop_node"
    )
    assert (
        graph_module._route_after_state_extract({"company_id": 99})  # type: ignore[arg-type]
        == "planner_node"
    )
    # Repair rounds routed by smart_router stay on the legacy repair path.
    assert (
        graph_module._route_after_state_extract(
            {"company_id": 42, "routing_feedback": {"mode": "repair"}}  # type: ignore[arg-type]
        )
        == "planner_node"
    )


# --- 2. Cross-source SQL -> RAG -> finish_analysis -> Reviewer ------------------


def test_cross_source_action_loop_collects_sql_and_rag_and_passes_output_fields():
    sql_tool = _FakeTool(
        "sql_query",
        lambda _p: ToolOutput(
            success=True, data={"columns": ["销售额"], "rows": [[128000]]}
        ),
    )
    rag_tool = _FakeTool(
        "rag_search",
        lambda _p: ToolOutput(
            success=True,
            data={
                "status": "ready",
                "evidences": [
                    {
                        "chunk_id": 77,
                        "document_id": 5,
                        "document_name": "华东渠道复盘.md",
                        "page_number": 1,
                        "content": "2025年8月华东区进行了经销商切换导致发货延迟。",
                    }
                ],
            },
        ),
    )
    gateway = _ScriptedGateway(
        [
            ToolChatResponse(None, (ToolCall("c1", "run_sql", _sql_args()),)),
            ToolChatResponse(
                None,
                (
                    ToolCall(
                        "c2", "search_documents", '{"query": "华东 销售额 下降 原因"}'
                    ),
                ),
            ),
            # First try with a fabricated chunk_id -> rejected as repairable!
            ToolChatResponse(
                None,
                (
                    ToolCall(
                        "c3",
                        "finish_analysis",
                        json.dumps(
                            {
                                "resolved_question": "2025年8月华东区销售额与下降原因",
                                "selected_evidence_ids": ["E1"],
                                "cited_chunk_ids": [999],
                                "knowledge_answer": "经销商切换导致发货延迟。",
                                "requested_output_mode": "report",
                                "analysis_depth": "diagnostic",
                                "reason": "尝试引用不存在片段",
                            },
                            ensure_ascii=False,
                        ),
                    ),
                ),
            ),
            # Second try with real E1 + 77 -> accepted!
            ToolChatResponse(
                None,
                (
                    ToolCall(
                        "c4",
                        "finish_analysis",
                        json.dumps(
                            {
                                "resolved_question": "2025年8月华东区销售额与下降原因",
                                "selected_evidence_ids": ["E1"],
                                "cited_chunk_ids": [77],
                                "knowledge_answer": "2025年8月华东区进行了经销商切换导致发货延迟。",
                                "requested_output_mode": "report",
                                "analysis_depth": "diagnostic",
                                "reason": "已查齐销售数据与文档原因",
                            },
                            ensure_ascii=False,
                        ),
                    ),
                ),
            ),
        ]
    )

    agent = ActionLoopAgent(
        tools=Toolset.of(sql_tool, rag_tool),
        snapshot_catalog=CATALOG,
        gateway=gateway,
        sleep=lambda _s: None,
    )
    outcome = agent.run(
        question="2025年8月华东区销售额是多少，为什么下降？请出详细报告",
        user_id=7,
        company_id=3,
        document_ids=[5],
        document_titles=[{"document_id": 5, "name": "华东渠道复盘.md"}],
        semantic_review_enabled=False,
    )

    assert outcome.kind == "analysis"
    assert outcome.plan is not None
    assert outcome.plan["route"] == "hybrid"
    assert outcome.plan["requested_output_mode"] == "report"
    assert outcome.plan["analysis_depth"] == "diagnostic"
    assert outcome.incomplete_reason is None
    assert len(outcome.data_evidences) == 1
    assert [e["chunk_id"] for e in outcome.knowledge_evidences] == [77]
    # Code locked company_id and frozen document_ids on rag_search.
    assert rag_tool.calls[0]["company_id"] == 3
    assert rag_tool.calls[0]["document_ids"] == [5]
    # RAG R5: it searches again and again, so it takes no whole sections.
    assert "expand_parents" not in rag_tool.calls[0]
    # Fabricated chunk_id 999 was rejected before finish_analysis succeeded.
    assert outcome.telemetry["trace"][2]["error_code"] == "citation_unknown"


def test_empty_document_scope_hides_document_tools():
    sql_tool = _FakeTool(
        "sql_query",
        lambda _p: ToolOutput(
            success=True, data={"columns": ["销售额"], "rows": [[10]]}
        ),
    )
    doc_read_tool = _FakeTool("doc_read", lambda _p: ToolOutput(success=True, data={}))
    gateway = _ScriptedGateway(
        [
            ToolChatResponse(
                None,
                (
                    ToolCall(
                        "c1",
                        "finish_direct",
                        json.dumps(
                            {
                                "action": "needs_clarification",
                                "reason": "缺少时间范围",
                                "clarification_question": "请问查看哪个月份？",
                                "missing_slots": ["time_range"],
                            },
                            ensure_ascii=False,
                        ),
                    ),
                ),
            )
        ]
    )
    agent = ActionLoopAgent(
        tools=Toolset.of(sql_tool, doc_read_tool),
        snapshot_catalog=CATALOG,
        gateway=gateway,
        sleep=lambda _s: None,
    )
    outcome = agent.run(
        question="销售额怎么样",
        user_id=7,
        company_id=3,
        document_ids=[],
        document_titles=[],
        semantic_review_enabled=False,
    )

    assert outcome.kind == "direct"
    assert outcome.plan is not None
    assert outcome.plan["action"] == "needs_clarification"
    assert "search_documents" not in gateway.offered_tools[0]
    assert "doc_read" not in gateway.offered_tools[0]
    assert "当前任务没有可用文档" in gateway.requests[0][1]["content"]


# --- 3. Budget split & remaining <= 0 raises ModelBudgetExceeded ----------------


def test_compute_action_loop_budget_carves_and_raises_when_remaining_non_positive(
    monkeypatch,
):
    # Plenty of budget left: 10 calls, 20000 tokens -> min(6, 7)=6, min(16000, 16000)=16000.
    monkeypatch.setattr(model_governance, "remaining_model_budget", lambda: (10, 20000))
    assert compute_action_loop_budget(max_rounds=6, max_total_tokens=16000) == (
        6,
        16000,
    )

    # Tighter remaining budget: 5 calls, 9000 tokens -> 5-3=2 rounds, 9000-4000=5000 tokens.
    monkeypatch.setattr(model_governance, "remaining_model_budget", lambda: (5, 9000))
    assert compute_action_loop_budget(max_rounds=6, max_total_tokens=16000) == (
        2,
        5000,
    )

    # Claude #161 edge case: remaining calls <= reserve -> raise before entering loop!
    monkeypatch.setattr(
        model_governance,
        "remaining_model_budget",
        lambda: (ACTION_LOOP_RESERVED_DOWNSTREAM_CALLS, 20000),
    )
    with pytest.raises(ModelBudgetExceeded):
        compute_action_loop_budget(max_rounds=6, max_total_tokens=16000)

    # Remaining tokens <= reserve -> also raise before entering loop!
    monkeypatch.setattr(
        model_governance,
        "remaining_model_budget",
        lambda: (10, ACTION_LOOP_RESERVED_DOWNSTREAM_TOKENS),
    )
    with pytest.raises(ModelBudgetExceeded):
        compute_action_loop_budget(max_rounds=6, max_total_tokens=16000)


def test_action_loop_agent_does_not_call_model_when_remaining_budget_is_exhausted(
    monkeypatch,
):
    monkeypatch.setattr(model_governance, "remaining_model_budget", lambda: (2, 10000))
    gateway = _ScriptedGateway([ToolChatResponse("never called")])
    agent = ActionLoopAgent(
        tools=Toolset.of(),
        snapshot_catalog=CATALOG,
        gateway=gateway,
        sleep=lambda _s: None,
    )

    with pytest.raises(ModelBudgetExceeded):
        agent.run(
            question="查询销售额",
            user_id=7,
            company_id=3,
            document_ids=[],
            document_titles=[],
            semantic_review_enabled=False,
        )
    assert gateway.requests == []


# --- 4. Early stop with partial evidence -> action_loop_incomplete -> partial ---


def test_early_stop_with_partial_evidence_forces_partial_report_with_limitation(
    monkeypatch,
):
    # Cap action_loop to 1 round so it stops right after run_sql without finish_analysis.
    tight_settings = get_settings().model_copy(update={"action_loop_max_rounds": 1})
    monkeypatch.setattr(
        "app.modules.analysis.action_loop.runtime_settings", lambda: tight_settings
    )
    sql_tool = _FakeTool(
        "sql_query",
        lambda _p: ToolOutput(
            success=True, data={"columns": ["销售额"], "rows": [[50000]]}
        ),
    )
    gateway = _ScriptedGateway(
        [ToolChatResponse(None, (ToolCall("c1", "run_sql", _sql_args()),))]
    )
    agent = ActionLoopAgent(
        tools=Toolset.of(sql_tool),
        snapshot_catalog=CATALOG,
        gateway=gateway,
        sleep=lambda _s: None,
    )
    outcome = agent.run(
        question="2025年8月销售额及原因",
        user_id=7,
        company_id=3,
        document_ids=[],
        document_titles=[],
        semantic_review_enabled=False,
    )

    assert outcome.kind == "analysis"
    assert outcome.incomplete_reason == "max_rounds"
    assert outcome.plan is not None
    assert outcome.plan["action_loop_incomplete_reason"] == "max_rounds"

    # Hand off to ReviewerAgent: must NEVER publish as completed!
    reviewer = ReviewerAgent()
    reviewed = reviewer.run(
        AgentInput(
            question="2025年8月销售额及原因",
            user_id=7,
            context={
                "plan": outcome.plan,
                "data_result": {"status": "ready", "evidence": outcome.data_evidences},
                "knowledge_result": {},
                "semantic_review_enabled": False,
            },
        )
    )
    assert reviewed.success is True
    meta = reviewed.evidence[0]
    assert meta["review_status"] == "partial"
    report = meta["report"]
    assert has_gaps(report["limitations"])
    assert any(lim["code"] == "action_loop_incomplete" for lim in report["limitations"])


def test_the_loop_does_not_keep_a_stored_nan_as_no_records():
    blank = {"columns": ["销售额"], "rows": [[None]], "non_finite": True}
    gateway = _ScriptedGateway(
        [
            ToolChatResponse(None, (ToolCall("c1", "run_sql", _sql_args()),)),
            ToolChatResponse("放弃"),
        ]
    )
    outcome = ActionLoopAgent(
        tools=Toolset.of(
            _FakeTool("sql_query", lambda _p: ToolOutput(success=True, data=blank))
        ),
        snapshot_catalog=CATALOG,
        gateway=gateway,
        sleep=lambda _s: None,
    ).run(
        question="2025年8月销售额及原因",
        user_id=7,
        company_id=3,
        document_ids=[],
        document_titles=[],
        semantic_review_enabled=False,
    )
    assert outcome.data_evidences == []


def test_a_confirmed_empty_result_the_loop_hands_over_is_not_a_fact(monkeypatch):
    """W2-1: the report must not state "区域为华东，销售额未返回" as a fact."""
    one_round = get_settings().model_copy(update={"action_loop_max_rounds": 1})
    monkeypatch.setattr(
        "app.modules.analysis.action_loop.runtime_settings", lambda: one_round
    )
    args = json.loads(_sql_args())
    args["sql"] = args["sql"].replace("SELECT ", "SELECT '华东' AS 区域, ", 1)
    sql_tool = _FakeTool(
        "sql_query",
        lambda _p: ToolOutput(
            success=True, data={"columns": ["区域", "销售额"], "rows": [["华东", None]]}
        ),
    )
    outcome = ActionLoopAgent(
        tools=Toolset.of(sql_tool),
        snapshot_catalog=CATALOG,
        gateway=_ScriptedGateway(
            [ToolChatResponse(None, (ToolCall("c1", "run_sql", json.dumps(args)),))]
        ),
        sleep=lambda _s: None,
    ).run(
        question="2025年8月华东区销售额及原因",
        user_id=7,
        company_id=3,
        document_ids=[],
        document_titles=[],
        semantic_review_enabled=False,
    )
    (evidence,) = outcome.data_evidences
    assert evidence["result_assessment"]["status"] == "no_matching_records"

    report = compose_report(
        data_result={"status": "ready", "evidence": [evidence]},
        knowledge_result={},
        route="hybrid",
    )
    assert report.confirmed_facts == []
    assert report.data_evidence == []


# --- 4b. #272: only "no records" and no documents -> the fixed route's answer -----

_EMPTY = ToolOutput(success=True, data={"columns": ["销售额"], "rows": [[None]]})
_FOUND = ToolOutput(success=True, data={"columns": ["销售额"], "rows": [[50000]]})
_UNREADABLE = ToolOutput(success=True, data={"columns": ["其他"], "rows": [[1]]})
_DOWN = ToolOutput(success=False, error="连不上", error_code="business_db_unavailable")


def _query(call_id: str, month: int = 8) -> ToolChatResponse:
    sql = _sql_args().replace("2025-09-01", f"2025-{month + 1:02}-01")
    sql = sql.replace("2025-08-01", f"2025-{month:02}-01")
    return ToolChatResponse(None, (ToolCall(call_id, "run_sql", sql),))


def _finish(evidence_ids: list[str], chunk_ids: list[int]) -> ToolChatResponse:
    args = {
        "resolved_question": "2025年8月销售额是多少",
        "selected_evidence_ids": evidence_ids,
        "cited_chunk_ids": chunk_ids,
        "knowledge_answer": "8月进行了渠道调整。" if chunk_ids else None,
        "requested_output_mode": "auto",
        "analysis_depth": "point",
        "reason": "已查询",
    }
    return ToolChatResponse(
        None, (ToolCall("done", "finish_analysis", json.dumps(args)),)
    )


def _loop_state(monkeypatch, responses, results, **settings) -> dict[str, Any]:
    """The workflow state after the real loop ran on these model and tool replies."""
    monkeypatch.setattr(
        "app.modules.analysis.action_loop.runtime_settings",
        lambda: get_settings().model_copy(update=settings),
    )
    monkeypatch.setattr(
        "app.modules.analysis.action_loop.get_model_gateway",
        lambda: _ScriptedGateway(responses),
    )
    monkeypatch.setattr(
        action_loop_node_mod.SnapshotCatalog, "from_snapshot", lambda _s: CATALOG
    )
    monkeypatch.setattr(action_loop_node_mod, "_frozen_document_titles", lambda _s: [])
    replies = list(results)
    chunk = {"chunk_id": 101, "document_id": 9, "content": "8月进行了渠道调整。"}
    tools = Toolset.of(
        _FakeTool("sql_query", lambda _p: replies.pop(0)),
        _FakeTool(
            "rag_search",
            lambda _p: ToolOutput(success=True, data={"evidences": [chunk]}),
        ),
    )
    state: dict[str, Any] = {
        "question": "2025年8月销售额是多少",
        "user_id": 7,
        "company_id": 3,
        "document_ids": [9],
        "tool_runtime": object(),
        "schema_catalog": {},
        "business_data_source": object(),
        "semantic_review_enabled": False,
    }
    step = action_loop_node_mod._loop_step(state, tools)  # type: ignore[arg-type]
    return {**state, **step.update}


def _published(state: dict[str, Any], **policy):
    """Reviewer, router and the publication decision, as the task runs them."""
    state = {**state, **_reviewer_node(state).update}  # type: ignore[arg-type]
    state.update(_smart_router_node(state).update)  # type: ignore[arg-type]
    report = FinalAnalysisReport.model_validate(state["review_result"]["report"])
    inputs = {
        "report": report,
        "data_result": state["data_result"],
        "knowledge_result": state.get("knowledge_result"),
    }
    terminal = state["terminal_result"]
    decision = decide_completion(
        final_answer=state["final_answer"],
        terminal_outcome=terminal["outcome"],
        terminal_reason=terminal["reason"],
        review_status=state["review_result"]["review_status"],
        company_id=3,
        **inputs,
        **policy,
    )
    answer = answer_result(decision=decision, outcome=terminal["outcome"], **inputs)
    return state, report, decision, answer


def test_only_empty_results_without_documents_answer_no_records(monkeypatch):
    state = _loop_state(
        monkeypatch,
        [_query("c1"), _query("c2", month=7), _finish(["E1", "E2"], [])],
        [_EMPTY, _EMPTY],
    )
    data = state["data_result"]
    assert (data["status"], data["error_code"]) == (
        "insufficient_evidence",
        "no_matching_records",
    )
    assert state["data_outcome"]["status"] == "no_matching_records"
    assert "2025-08-01" in data["candidate"]["sql"]
    # The fixed route's shape, key for key, and the SQL of the other query (#361).
    fixed_route = {"status", "error_code", "error", "attempts", "candidate"}
    assert set(data) == fixed_route | {"other_candidates"}
    (other,) = data["other_candidates"]
    assert "2025-07-01" in other["sql"]

    state, report, decision, answer = _published(state)

    assert state["final_answer"] == NO_MATCHING_RECORDS
    assert report.executive_summary == NO_MATCHING_RECORDS
    assert report.confirmed_facts == []
    assert state["review_result"]["answer_validation"]["numbers_valid"] is True
    assert state["routing_action"] == "stop"
    # Partial, never a full answer: the same as the fixed route.
    assert decision.publication == "published_partial"
    assert answer == {"kind": "confirmed_none", "reason_code": "no_matching_records"}


@pytest.mark.parametrize(
    ("responses", "results", "statuses"),
    [
        (
            [_query("c1"), _query("c2", month=7), _finish(["E1", "E2"], [])],
            [_EMPTY, _FOUND],
            ["no_matching_records", "supported"],
        ),
        (
            [
                _query("c1"),
                ToolChatResponse(
                    None, (ToolCall("c2", "search_documents", '{"query": "渠道"}'),)
                ),
                _finish(["E1"], [101]),
            ],
            [_EMPTY],
            ["no_matching_records"],
        ),
    ],
    ids=["another result has rows", "documents are cited"],
)
def test_other_evidence_keeps_every_result(monkeypatch, responses, results, statuses):
    """The stored SQL is what marks suspected data for human review."""
    data = _loop_state(monkeypatch, responses, results)["data_result"]

    assert data["status"] == "ready"
    assert [e["result_assessment"]["status"] for e in data["evidence"]] == statuses


def test_empty_results_beside_documents_are_said_too(monkeypatch):
    """Issue #355: the documents answer, and the user learns no record matched."""
    monkeypatch.setattr(
        "app.modules.workflow.orchestration.nodes.reviewer.validate_citations",
        lambda *_a, **_k: (True, []),
    )
    search = ToolChatResponse(
        None, (ToolCall("c2", "search_documents", '{"query": "渠道"}'),)
    )
    state = _loop_state(
        monkeypatch, [_query("c1"), search, _finish(["E1"], [101])], [_EMPTY]
    )
    state, report, decision, answer = _published(state)

    assert state["final_answer"].startswith(f"{NO_MATCHING_RECORDS}\n文档线索")
    assert report.document_findings
    assert decision.publication == "published_partial"
    assert answer["kind"] == "partial_answer"


_SEARCH = ToolChatResponse(
    None, (ToolCall("c3", "search_documents", '{"query": "渠道"}'),)
)


def _documents_dropped(monkeypatch, responses, results, **settings) -> dict[str, Any]:
    """The loop's state, with an evidence review that will reject its documents."""
    review = EvidenceSemanticReview(verdict="partial", reason="资料没有回答该问题。")
    monkeypatch.setattr(
        "app.modules.reporting.reviewer_agent.SemanticReviewService",
        lambda: SimpleNamespace(review_evidence=lambda **_k: review),
    )
    state = _loop_state(monkeypatch, responses, results, **settings)
    assert state["data_result"]["status"] == "ready"
    return {**state, "semantic_review_enabled": True}


def test_empty_results_whose_documents_were_dropped_confirm_none(monkeypatch):
    """Issue #393: the same as the fixed route, published no more than before."""
    state = _documents_dropped(
        monkeypatch,
        [_query("c1"), _query("c2", month=7), _SEARCH, _finish(["E1", "E2"], [101])],
        [_EMPTY, _EMPTY],
    )
    done, report, decision, answer = _published(state)

    assert done["final_answer"].startswith(NO_MATCHING_RECORDS)
    assert report.executive_summary == NO_MATCHING_RECORDS
    assert not report.document_findings and not report.complete
    # Never a new plan: a failed one could then publish what was not before (#256).
    assert done["routing_action"] == "stop"
    assert decision.task_status == "completed"
    assert decision.publication == "published_partial"
    assert answer == {"kind": "confirmed_none", "reason_code": "no_matching_records"}

    # The gates before it are untouched.
    _, _, failed, answer = _published(
        state, deterministic_validation={"status": "failed"}
    )
    assert failed.publication == "not_published"
    assert answer["kind"] == "cannot_answer"
    _, _, held, answer = _published(state, review_policy="strict", render_mode="report")
    assert held.publication == "awaiting_human_review"
    assert answer is None
    approved = approved_decision(
        report,
        done["data_result"],
        done["knowledge_result"],
        review_status=done["review_result"]["review_status"],
        terminal_reason=done["terminal_result"]["reason"],
    )
    assert approved == decision

    # A data result that failed confirms nothing, whatever evidence it carries.
    failed_data = {**done["data_result"], "status": "failed"}
    assert not report_has_answer(report, failed_data, done["knowledge_result"])


@pytest.mark.parametrize(
    ("responses", "results", "settings", "kind"),
    [
        (
            [
                _query("c1"),
                _query("c2", month=7),
                _SEARCH,
                _finish(["E1", "E2"], [101]),
            ],
            [_EMPTY, _FOUND],
            {},
            "partial_answer",
        ),
        (
            [_query("c1"), _SEARCH],
            [_EMPTY],
            {"action_loop_max_rounds": 2},
            "cannot_answer",
        ),
    ],
    ids=["one has rows", "cut short"],
)
def test_dropped_documents_alone_do_not_confirm_none(
    monkeypatch, responses, results, settings, kind
):
    state = _documents_dropped(monkeypatch, responses, results, **settings)
    state, report, decision, answer = _published(state)

    assert NO_MATCHING_RECORDS not in state["final_answer"]
    assert report.executive_summary != NO_MATCHING_RECORDS
    assert decision.publication == "published_partial"
    assert answer["kind"] == kind


def _stopped_before_review(monkeypatch, responses, results, **settings):
    """What the task keeps when it stops after the loop and before any review."""
    state = _loop_state(monkeypatch, responses, results, **settings)
    assert state["knowledge_result"]["evidences"]
    monkeypatch.setattr(tasks, "latest_workflow_state", lambda _db, task_id: state)
    monkeypatch.setattr(tasks, "nodes_interrupted_twice", lambda _db, task_id: set())
    monkeypatch.setattr(tasks, "_update_stage", lambda *_a: None)
    record = SimpleNamespace(id=1, question=state["question"], user_id=7, company_id=3)
    return tasks._data_only_state(None, record, SimpleNamespace())  # type: ignore[arg-type]


def test_a_stop_before_the_review_keeps_the_loops_no_records(monkeypatch):
    """Issue #400: as on the fixed route."""
    state = _stopped_before_review(
        monkeypatch,
        [_query("c1"), _query("c2", month=7), _SEARCH, _finish(["E1", "E2"], [101])],
        [_EMPTY, _EMPTY],
    )
    assert state is not None
    review = state["review_result"]
    report = FinalAnalysisReport.model_validate(review["report"])

    assert state["final_answer"].startswith(NO_MATCHING_RECORDS)
    assert state["final_answer"].count(NO_MATCHING_RECORDS) == 1
    assert report.executive_summary == NO_MATCHING_RECORDS
    assert not report.document_findings and not report.document_citations
    assert "渠道" not in state["final_answer"] + report.model_dump_json()
    assert not report.complete
    assert evidence_sql(state["data_result"])  # still marks suspected data

    inputs = {
        "report": report,
        "data_result": state["data_result"],
        "knowledge_result": state["knowledge_result"],
    }

    def decide(**policy):
        return decide_completion(
            final_answer=state["final_answer"],
            terminal_outcome=None,
            terminal_reason="model_budget_exhausted",
            review_status=review["review_status"],
            company_id=3,
            **inputs,
            **policy,
        )

    decision = decide()
    assert decision.task_status == "completed"
    assert decision.publication == "published_partial"
    assert decision.reason_code == "model_budget_exhausted"
    assert answer_result(decision=decision, outcome=None, **inputs) == {
        "kind": "confirmed_none",
        "reason_code": "no_matching_records",
    }
    # The gates before it are untouched.
    assert (
        decide(deterministic_validation={"status": "failed"}).publication
        == "not_published"
    )
    for policy in (
        {"review_policy": "strict", "render_mode": "report"},
        {"suspected_data_present": True, "render_mode": "report"},
    ):
        assert decide(**policy).publication == "awaiting_human_review"


def test_a_stop_after_a_loop_that_was_cut_short_keeps_nothing(monkeypatch):
    kept = _stopped_before_review(
        monkeypatch, [_query("c1"), _SEARCH], [_EMPTY], action_loop_max_rounds=2
    )
    assert kept is None


def test_a_stop_with_one_result_found_does_not_claim_no_records(monkeypatch):
    kept = _stopped_before_review(
        monkeypatch,
        [_query("c1"), _query("c2", month=7), _SEARCH, _finish(["E1", "E2"], [101])],
        [_EMPTY, _FOUND],
    )
    assert kept is not None
    assert kept["review_result"]["report"]["confirmed_facts"]
    assert NO_MATCHING_RECORDS not in kept["final_answer"]


def test_a_loop_out_of_rounds_says_no_records_but_never_in_full(monkeypatch):
    state = _loop_state(monkeypatch, [_query("c1")], [_EMPTY], action_loop_max_rounds=1)
    state, report, decision, _answer = _published(state)

    assert state["final_answer"] == NO_MATCHING_RECORDS
    assert "action_loop_incomplete" in {item.code for item in report.limitations}
    assert decision.publication == "published_partial"


@pytest.mark.parametrize(
    ("second", "outcome", "code"),
    [
        (_DOWN, "failed", "business_db_unavailable"),
        (_UNREADABLE, "insufficient_evidence", "max_rounds"),
    ],
    ids=["the database went down", "a result could not be judged"],
)
def test_an_interrupted_loop_does_not_claim_no_records(
    monkeypatch, second, outcome, code
):
    """W2-1's rule for the fixed route: then only the model may say "no records"."""
    state = _loop_state(
        monkeypatch,
        [_query("c1"), _query("c2", month=7)],
        [_EMPTY, second],
        action_loop_max_rounds=2,
    )

    assert "data_result" not in state
    assert state["terminal_result"]["outcome"] == outcome
    assert state["terminal_result"]["error_code"] == code
    assert NO_MATCHING_RECORDS not in state["final_answer"]


def test_a_loop_that_ran_no_query_does_not_claim_no_records(monkeypatch):
    look = ToolCall("c1", "describe_table", '{"tables": ["customers"]}')
    state = _loop_state(
        monkeypatch, [ToolChatResponse(None, (look,))], [], action_loop_max_rounds=1
    )

    assert "data_result" not in state
    assert state["terminal_result"]["error_code"] == "max_rounds"


# --- 5. Gateway unsupported -> clean fallback to static planner_node ------------


def test_tool_calling_unsupported_falls_back_to_static_planner_node(monkeypatch):
    gateway = _ScriptedGateway([ToolCallingUnsupportedError("local llm")])
    monkeypatch.setattr(
        "app.modules.analysis.action_loop.get_model_gateway", lambda: gateway
    )
    monkeypatch.setattr(action_loop_node_mod, "_frozen_document_titles", lambda _s: [])

    class _DummyRuntime:
        def wrap(self, tool):
            return tool

    step = action_loop_node_mod._action_loop_node(
        {
            "question": "查销售额",
            "user_id": 7,
            "company_id": 3,
            "document_ids": [],
            "tool_runtime": _DummyRuntime(),
            "semantic_review_enabled": False,
        }  # type: ignore[arg-type]
    )

    assert step.next_node == "planner_node"
    assert step.update["planner_result"]["status"] == "fallback_to_static"
    assert (
        graph_module._route_after_action_loop(step.update)  # type: ignore[arg-type]
        == "planner_node"
    )
    assert ACTION_LOOP_NODE_NAME == "action_loop"


# --- P2a: brief metric list in the loop prompt, details via metric_lookup -------


def _loop_prompt(catalog):
    from app.modules.analysis.action_loop import _build_system_prompt

    return _build_system_prompt(
        catalog=catalog, seeded_tables=set(), has_documents=True
    )


def test_loop_prompt_lists_metrics_briefly_and_points_to_metric_lookup():
    prompt = _loop_prompt(CATALOG)

    assert "- revenue/v1: 销售额" in prompt
    assert "metric_lookup" in prompt
    # The full contract (unit, aggregate, time column, filters) is looked up, not sent.
    for detail in (
        "单位 CNY",
        "聚合 SUM(sales_orders.total_amount)",
        "业务时间列 sales_orders.order_date",
        "固定筛选 sales_orders.status = delivered",
    ):
        assert detail not in prompt


def test_loop_prompt_without_verifiable_metrics_keeps_the_no_data_line():
    bare = SnapshotCatalog(
        tables={"customers": frozenset({"id", "region_code"})}, joins=frozenset()
    )
    assert "无；快照没有已登记的可验证指标" in _loop_prompt(bare)
    assert "当前任务没有可用经营数据源" in _loop_prompt(None)


def test_metric_lookup_is_offered_to_the_loop_model():
    assert "metric_lookup" in toolsets.NODE_TOOLSETS["action_loop"]
    lookup_tool = _FakeTool(
        "metric_lookup", lambda _p: ToolOutput(success=True, data={})
    )
    gateway = _ScriptedGateway(
        [
            ToolChatResponse(
                None,
                (
                    ToolCall(
                        "c1",
                        "finish_direct",
                        json.dumps(
                            {
                                "action": "needs_clarification",
                                "reason": "缺少时间范围",
                                "clarification_question": "请问查看哪个月份？",
                                "missing_slots": ["time_range"],
                            },
                            ensure_ascii=False,
                        ),
                    ),
                ),
            )
        ]
    )
    agent = ActionLoopAgent(
        tools=Toolset.of(lookup_tool),
        snapshot_catalog=CATALOG,
        gateway=gateway,
        sleep=lambda _s: None,
    )
    agent.run(
        question="销售额怎么样",
        user_id=7,
        company_id=3,
        document_ids=[],
        document_titles=[],
        semantic_review_enabled=False,
    )

    assert "metric_lookup" in gateway.offered_tools[0]
