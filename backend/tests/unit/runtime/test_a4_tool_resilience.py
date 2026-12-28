"""A4 resilience tests: redaction, tri-state ToolReply, 4-class error routing,
differentiated timeouts, shared circuit breakers, late-result discarding, and
SoftTimeLimitExceeded pass-through."""

from __future__ import annotations

import json
import threading
import time
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone

import pytest
from app.core.gateway.base import ModelGateway, ToolCall, ToolChatResponse
from app.core.redaction import REDACTED, redact_text, redact_tool_error
from app.core.settings import get_settings
from app.db.session import set_tenant_scope
from app.modules.analysis.action_loop import ActionLoopAgent
from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
from app.modules.analysis.data.sql_tool import SQLTool
from app.modules.analysis.tool_protocol import Tool, ToolInput, ToolOutput, Toolset
from app.modules.identity.models import User
from app.modules.organizations.models import Company, CompanyMember
from app.modules.runtime import tool_runtime
from app.modules.runtime.tool_guard import (
    CIRCUIT_OPEN_CODE,
    InMemoryBreakerStore,
    InvocationFence,
    reset_shared_tool_resilience,
    shared_breaker_store,
)
from app.modules.runtime.tool_loop import (
    LoopLimits,
    ToolReply,
    ToolSpec,
    run_tool_loop,
)
from app.modules.runtime.tool_runtime import ToolRuntime, ToolRuntimeContext
from app.modules.runtime.tools.context import issue
from app.modules.runtime.tools.direct import reply_for
from app.modules.runtime.tools.errors import classify_failure_category
from app.modules.runtime.tools.mcp_client import call_tool
from app.modules.workflow.audit.events_models import WorkflowEvent
from app.modules.workflow.audit.tool_call import ToolCallRecord
from app.modules.workflow.lifecycle.execution_attempt import TaskExecutionAttempt
from app.modules.workflow.models import AnalysisTask
from app.tool_service.server import ServiceTool, create_tool_server
from celery.exceptions import SoftTimeLimitExceeded
from pydantic import BaseModel, ConfigDict


class _ProbeArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    count: int


_PROBE_SPEC = ToolSpec(
    name="probe",
    version="probe/v1",
    purpose="探测工具",
    when_to_use="需要测试时",
    when_not_to_use="不需要时",
    example={"count": 1},
    common_errors=("count 必须是整数",),
    input_model=_ProbeArgs,
)


class _ScriptedGateway(ModelGateway):
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests: list[list[dict]] = []

    def chat(self, prompt, system_prompt=None, *, json_mode=False):
        raise AssertionError("not used")

    def chat_with_tools(self, messages, tools, *, tool_choice="auto"):
        self.requests.append([dict(m) for m in messages])
        return self.responses.pop(0)

    def count_tokens(self, text):
        return len(text)


class _SlowTool(Tool):
    def __init__(
        self, tool_name: str, delay_s: float, *, gate: threading.Event | None = None
    ):
        self._name = tool_name
        self._delay_s = delay_s
        self._gate = gate
        self.calls = 0

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return "slow test tool"

    def execute(self, input: ToolInput) -> ToolOutput:
        self.calls += 1
        if self._gate is not None:
            self._gate.wait(timeout=self._delay_s)
        else:
            time.sleep(self._delay_s)
        return ToolOutput(success=True, data={"columns": ["c"], "rows": [[1]]})


class _NamedTool(Tool):
    def __init__(self, tool_name: str, outputs: list[ToolOutput | Exception]) -> None:
        self._name = tool_name
        self._outputs = list(outputs)
        self.calls = 0

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return self._name

    def execute(self, input: ToolInput) -> ToolOutput:
        self.calls += 1
        item = self._outputs.pop(0) if len(self._outputs) > 1 else self._outputs[0]
        if isinstance(item, Exception):
            raise item
        return item


def _seed_runtime(
    db_session,
    *,
    company_name: str = "a4-co",
    enforce_in_process_timeout: bool = True,
    step_timeout_seconds: float | None = None,
    breaker_store=tool_runtime._DEFAULT_BREAKER_STORE,
    allowed_tools: list[str] | None = None,
    tool_server=None,
):
    user = User(
        name=f"u-{company_name}-{time.time_ns()}", api_key=f"k-{time.time_ns()}"
    )
    company = Company(name=f"{company_name}-{time.time_ns()}")
    db_session.add_all([user, company])
    db_session.flush()
    set_tenant_scope(db_session, company.id)
    db_session.add(
        CompanyMember(company_id=company.id, user_id=user.id, role="analyst")
    )
    task = AnalysisTask(
        user_id=user.id,
        company_id=company.id,
        question="A4 测试问题",
        status="running",
        stage="querying_data",
        active_execution_id=f"exec-{time.time_ns()}",
    )
    db_session.add(task)
    db_session.flush()
    if allowed_tools is not None:
        task.tool_policy_snapshot = {
            **(task.tool_policy_snapshot or {}),
            "allowed_tools": allowed_tools,
        }
        db_session.flush()
    attempt = TaskExecutionAttempt(
        task_id=task.id,
        execution_id=task.active_execution_id,
        lease_expires_at=datetime.now(timezone.utc) + timedelta(minutes=1),
    )
    db_session.add(attempt)
    db_session.flush()
    rt = ToolRuntime(
        db=db_session,
        attempt=attempt,
        context=ToolRuntimeContext(
            task_id=task.id,
            company_id=company.id,
            allowed_document_ids=frozenset(),
        ),
        tool_server=tool_server,
        sleep=lambda _s: None,
        breaker_store=breaker_store,
        enforce_in_process_timeout=enforce_in_process_timeout,
        step_timeout_seconds=step_timeout_seconds,
    )
    return rt, attempt, company, user


# --- 1. Mandatory redaction before model / event stream ------------------------


def test_redact_tool_error_masks_dsn_secrets_hosts_and_tracebacks():
    raw = (
        "Traceback (most recent call last):\n"
        '  File "/app/backend/app/db/session.py", line 42, in connect\n'
        "    psycopg.connect()\n"
        'psycopg.OperationalError: connection to server at "10.20.30.40" (10.20.30.40), port 5432 failed: '
        "postgresql://db_user:SuperSecret99@10.20.30.40:5432/prod_db "
        "host=10.20.30.40 port=5432 user=admin dbname=secret_sales password=MyPw!123 "
        "Bearer tok_abcdef12345678901234 sk-secretkey1234567890abcdef"
    )
    cleaned = redact_tool_error(raw)
    for leaked in (
        "SuperSecret99",
        "MyPw!123",
        "10.20.30.40",
        "prod_db",
        "secret_sales",
        "tok_abcdef12345678901234",
        "sk-secretkey1234567890abcdef",
        "/app/backend/app/db/session.py",
        "Traceback (most recent call last)",
    ):
        assert leaked not in cleaned
    assert REDACTED in cleaned
    # Backward compatibility for existing redact_text tests
    assert redact_text("postgresql://db:5432/x") == "postgresql://db:5432/x"


def test_sql_tool_redacts_driver_message_primary_and_keeps_column_hint(monkeypatch):
    class _FakeDiag:
        def __init__(self, msg: str) -> None:
            self.message_primary = msg

    class _FakeProgError(Exception):
        def __init__(self, msg: str, sqlstate: str) -> None:
            super().__init__(msg)
            self.sqlstate = sqlstate
            self.diag = _FakeDiag(msg)

    import psycopg

    monkeypatch.setattr(
        "app.modules.analysis.data.sql_tool.ProgrammingError", _FakeProgError
    )
    monkeypatch.setattr(
        "app.modules.analysis.data.sql_tool.execute_readonly_sql",
        lambda *_a, **_k: (_ for _ in ()).throw(
            _FakeProgError(
                'invalid input syntax for type date: "2025-08" '
                "(postgresql://app:TopSecret88@10.0.0.5:5432/biz)",
                "22007",
            )
        ),
    )
    out = SQLTool().execute(ToolInput(parameters={"sql": "SELECT 1"}))
    assert not out.success
    assert out.error_code == "sql_statement_rejected"
    assert out.model_feedback is not None
    assert "TopSecret88" not in out.model_feedback
    assert "10.0.0.5" not in out.model_feedback
    assert "2025-08" in out.model_feedback

    # Verify psycopg itself isn't broken by reference
    assert psycopg is not None


def test_tool_loop_redacts_secret_in_tool_reply_before_model_sees_it():
    gw = _ScriptedGateway(
        [
            ToolChatResponse(None, (ToolCall("c1", "probe", '{"count": 1}'),)),
            ToolChatResponse("done"),
        ]
    )
    result = run_tool_loop(
        gw,
        system_prompt="s",
        user_prompt="u",
        specs=[_PROBE_SPEC],
        handlers={
            "probe": lambda _a: ToolReply(
                {
                    "error": "连接失败: redis://:RedisPass99@192.168.1.8:6379/0 Bearer abcdef1234567890abcd"
                },
                "unavailable",
                "mcp_transport_unavailable",
            )
        },
        limits=LoopLimits(backoff_seconds=0),
    )
    assert result.stop_reason == "unavailable"
    sent_payload = (
        json.loads(gw.requests[0][-1]["content"]) if len(gw.requests) > 1 else None
    )
    assert sent_payload is None  # stopped immediately on unavailable
    # Also test repairable payload redaction reaching next round
    gw2 = _ScriptedGateway(
        [
            ToolChatResponse(None, (ToolCall("c1", "probe", '{"count": 1}'),)),
            ToolChatResponse("fixed"),
        ]
    )
    run_tool_loop(
        gw2,
        system_prompt="s",
        user_prompt="u",
        specs=[_PROBE_SPEC],
        handlers={
            "probe": lambda _a: ToolReply(
                {"error": "bad param near postgresql://u:Pw999@10.1.2.3:5432/db"},
                "repairable",
                "tool_arguments_invalid",
            )
        },
        limits=LoopLimits(backoff_seconds=0),
    )
    tool_msg = json.loads(gw2.requests[1][-1]["content"])
    assert tool_msg["status"] == "failed"
    assert "Pw999" not in tool_msg["error"]
    assert "10.1.2.3" not in tool_msg["error"]


# --- 2. Explicit timeout -> failed (never empty) & late result discard --------


def test_tool_timeout_returns_explicit_failed_never_empty_and_discards_late_result(
    db_session, monkeypatch
):
    gate = threading.Event()
    slow = _SlowTool("metric_lookup", delay_s=0.3, gate=gate)
    monkeypatch.setattr(ToolRuntime, "_timeout_ms", staticmethod(lambda _tool: 20))
    rt, attempt, _co, _u = _seed_runtime(
        db_session,
        enforce_in_process_timeout=True,
        allowed_tools=["metric_lookup"],
        breaker_store=None,
    )

    out = rt.execute(slow, ToolInput(parameters={"name": "销售额"}))
    assert out.success is False
    assert out.resolved_status == "failed"
    assert out.status == "failed"
    assert out.error_code == "tool_call_timeout"
    assert out.timed_out is True
    assert out.retryable is False
    assert out.data is None
    assert out.invocation_id is not None

    # Release the slow thread so it completes late -> fence discards it strictly
    gate.set()
    late = rt.deliver_late_result(
        out.invocation_id,
        ToolOutput(success=True, data={"metrics": [{"name": "late"}]}),
    )
    assert late is None
    assert rt._fence.discarded_count >= 1
    discard_events = (
        db_session.query(WorkflowEvent)
        .filter_by(
            execution_attempt_id=attempt.id, event_type="tool_late_result_discarded"
        )
        .all()
    )
    assert len(discard_events) == 1


def test_tool_loop_timeout_marks_void_and_returns_explicit_failed_not_empty():
    gate = threading.Event()
    fence = InvocationFence()

    def slow_handler(_args):
        gate.wait(timeout=0.3)
        return ToolReply({"rows": [[1]]})

    gw = _ScriptedGateway(
        [ToolChatResponse(None, (ToolCall("c_slow", "probe", '{"count": 1}'),))]
    )
    res = run_tool_loop(
        gw,
        system_prompt="s",
        user_prompt="u",
        specs=[_PROBE_SPEC],
        handlers={"probe": slow_handler},
        limits=LoopLimits(tool_timeout_seconds=0.02, backoff_seconds=0),
        fence=fence,
    )
    assert res.stop_reason == "unavailable"
    assert res.trace[0]["status"] == "failed"
    assert res.trace[0]["error_code"] == "tool_call_timeout"
    assert res.trace[0]["retryable"] is False
    assert fence.is_void("loop:c_slow")
    gate.set()
    time.sleep(0.05)
    assert fence.accept_or_discard("loop:c_slow", {"late": True}) is None


# --- 3. Empty status never retried -------------------------------------------


def test_empty_result_returns_explicit_empty_and_is_not_retried():
    catalog = SnapshotCatalog(
        tables={
            "sales_orders": frozenset({"id", "total_amount", "order_date", "status"})
        },
        joins=frozenset(),
        not_null_columns=frozenset({("sales_orders", "total_amount")}),
    )
    sql_tool = _NamedTool(
        "sql_query",
        [ToolOutput(success=True, data={"columns": ["销售额"], "rows": []})],
    )
    rag_tool = _NamedTool(
        "rag_search",
        [
            ToolOutput(
                success=True, data={"status": "insufficient_evidence", "evidences": []}
            )
        ],
    )
    sql_call = ToolCall(
        "c1",
        "run_sql",
        json.dumps(
            {
                "sql": "SELECT SUM(o.total_amount) AS \"销售额\" FROM sales_orders o WHERE o.status = 'delivered'",
                "purpose": "查销售额",
                "query_contract": {
                    "required_concepts": ["销售额"],
                    "expected_columns": ["销售额"],
                    "result_kind": "aggregate",
                    "empty_result_policy": "no_matching_records",
                    "metric_definition_ref": "revenue/v1",
                    "time_scope_column": "sales_orders.order_date",
                },
            },
            ensure_ascii=False,
        ),
    )
    gw = _ScriptedGateway(
        [
            ToolChatResponse(None, (sql_call,)),
            ToolChatResponse(
                None, (ToolCall("c2", "search_documents", '{"query": "无此制度"}'),)
            ),
            ToolChatResponse(
                None, (ToolCall("c3", "search_documents", '{"query": "无此制度"}'),)
            ),
            ToolChatResponse(
                None,
                (
                    ToolCall(
                        "c4",
                        "finish_analysis",
                        json.dumps(
                            {
                                "resolved_question": "查销售额与制度",
                                "selected_evidence_ids": ["E1"],
                                "cited_chunk_ids": [],
                                "requested_output_mode": "auto",
                                "analysis_depth": "point",
                                "reason": "数据为空",
                            },
                            ensure_ascii=False,
                        ),
                    ),
                ),
            ),
        ]
    )
    outcome = ActionLoopAgent(
        tools=Toolset.of(sql_tool, rag_tool),
        snapshot_catalog=catalog,
        gateway=gw,
        sleep=lambda _s: None,
    ).run(
        question="销售额和制度是什么",
        user_id=1,
        company_id=1,
        document_ids=[1],
        document_titles=[{"document_id": 1, "name": "制度.md"}],
        semantic_review_enabled=False,
    )
    assert outcome.kind == "analysis"
    assert sql_tool.calls == 1
    assert rag_tool.calls == 1  # deduplicate_calls prevented repeating empty search
    tool_msgs = [
        json.loads(m["content"]) for m in gw.requests[-1] if m["role"] == "tool"
    ]
    assert tool_msgs[0]["status"] == "empty"
    assert "该条件下无数据" in tool_msgs[0]["note"]
    assert tool_msgs[1]["status"] == "empty"
    assert "该条件下无数据" in tool_msgs[1]["note"]
    assert "该条件下无数据" in tool_msgs[2]["error"]

    # direct_tools reply_for also returns explicit empty for empty collections
    direct_empty = reply_for(ToolOutput(success=True, data={"documents": []}))
    assert direct_empty.status == "empty"
    assert direct_empty.content["status"] == "empty"
    assert direct_empty.retryable is False


# --- 4. Four-class failure routing, Retry-After & write no-retry -------------


def test_read_tool_respects_retry_after_and_aborts_if_exceeding_step_limit(db_session):
    sleeps: list[float] = []
    rt, _attempt, _co, _u = _seed_runtime(
        db_session,
        allowed_tools=["metric_lookup"],
        breaker_store=None,
        step_timeout_seconds=2.0,
    )
    rt._sleep = sleeps.append
    tool = _NamedTool(
        "metric_lookup",
        [
            ToolOutput(
                success=False,
                error="rate limited",
                error_code="tool_rate_limited",
                retry_after_seconds=0.8,
            ),
            ToolOutput(success=True, data={"metrics": []}),
        ],
    )
    res = rt.execute(tool, ToolInput(parameters={"name": "销售额"}))
    assert res.success is True
    assert tool.calls == 2
    assert sleeps == [0.8]

    # Retry-After > remaining step budget -> aborts retry immediately without sleeping
    sleeps.clear()
    rt2, _a2, _c2, _u2 = _seed_runtime(
        db_session,
        allowed_tools=["metric_lookup"],
        breaker_store=None,
        step_timeout_seconds=0.5,
    )
    rt2._sleep = sleeps.append
    tool2 = _NamedTool(
        "metric_lookup",
        [
            ToolOutput(
                success=False,
                error="rate limited",
                error_code="tool_rate_limited",
                retry_after_seconds=5.0,
            ),
        ],
    )
    res2 = rt2.execute(tool2, ToolInput(parameters={"name": "销售额"}))
    assert res2.success is False
    assert res2.status == "failed"
    assert res2.retryable is False
    assert tool2.calls == 1
    assert sleeps == []


def test_write_tool_timeout_or_infra_error_never_blind_retries(db_session, monkeypatch):
    # Simulate a write tool whose handler/propose hits an unexpected infra error
    rt, attempt, _co, _u = _seed_runtime(
        db_session,
        allowed_tools=["report_save"],
        breaker_store=None,
    )
    calls = 0

    def failing_propose(*_a, **_k):
        nonlocal calls
        calls += 1
        raise TimeoutError("write db timeout")

    monkeypatch.setattr(tool_runtime, "propose_write", failing_propose)
    dummy = _NamedTool("report_save", [])
    out = rt.execute(dummy, ToolInput(parameters={"task_id": 1, "title": "t"}))
    assert out.success is False
    assert out.status == "failed"
    assert out.retryable is False
    assert calls == 1  # never blind-retried!
    records = (
        db_session.query(ToolCallRecord)
        .filter_by(execution_attempt_id=attempt.id)
        .all()
    )
    assert len(records) == 1


def test_four_failure_categories_and_field_errors_and_permission_name(db_session):
    assert classify_failure_category("tool_call_timeout") == "transient"
    assert classify_failure_category("tool_rate_limited") == "transient"
    assert classify_failure_category("tool_arguments_invalid") == "invalid_input"
    assert (
        classify_failure_category("tool_current_authorization_denied")
        == "permission_or_circuit"
    )
    assert classify_failure_category("tool_circuit_open") == "permission_or_circuit"
    assert classify_failure_category("mcp_response_malformed") == "corrupted"
    assert classify_failure_category("tool_output_contract_invalid") == "corrupted"

    # Category 2: invalid input returns structured field_errors without leaking values
    rt, _a, _co, _u = _seed_runtime(
        db_session, allowed_tools=["metric_lookup"], breaker_store=None
    )
    bad = rt.execute(
        _NamedTool("metric_lookup", []), ToolInput(parameters={"name": 123})
    )
    assert bad.error_code == "tool_input_schema_invalid"
    assert bad.repairable is True
    assert bad.field_errors and bad.field_errors[0]["field"] == "name"

    # Category 3: permission denied names missing permission
    db_session.query(CompanyMember).filter_by(company_id=_co.id).delete()
    db_session.flush()
    denied = rt.execute(
        _NamedTool("metric_lookup", []), ToolInput(parameters={"name": "销售额"})
    )
    assert denied.error_code == "tool_current_authorization_denied"
    assert "data:catalog" in (denied.error or "")

    # Category 4: corrupted response retries once then fails
    rt_corr, _a2, _co2, _u2 = _seed_runtime(
        db_session, allowed_tools=["metric_lookup"], breaker_store=None
    )
    bad_shape_tool = _NamedTool(
        "metric_lookup",
        [
            ToolOutput(success=True, data={"wrong_key": 1}),
            ToolOutput(success=True, data={"wrong_key": 2}),
        ],
    )
    corr_out = rt_corr.execute(bad_shape_tool, ToolInput(parameters={"name": "销售额"}))
    assert corr_out.success is False
    assert corr_out.error_code == "tool_output_contract_invalid"
    assert corr_out.retryable is False
    assert bad_shape_tool.calls == 2


# --- 5. Differentiated timeouts & shared breaker + S06-F02 isolation ---------


def test_differentiated_timeouts_by_tool_category():
    assert ToolRuntime._timeout_ms(_NamedTool("metric_lookup", [])) == 5_000
    assert ToolRuntime._timeout_ms(_NamedTool("report_export", [])) == 12_000
    assert ToolRuntime._timeout_ms(_NamedTool("report_save", [])) == 5_000
    assert ToolRuntime._timeout_ms(_NamedTool("sql_query", [])) == 12_000
    assert ToolRuntime._timeout_ms(_NamedTool("rag_search", [])) == 15_000


def test_shared_breaker_persists_across_tasks_and_resets_with_hook(
    db_session, monkeypatch
):
    reset_shared_tool_resilience()
    tight = get_settings().model_copy(
        update={
            "tool_breaker_failure_threshold": 3,
            "tool_breaker_cooldown_seconds": 30,
        }
    )
    monkeypatch.setattr(tool_runtime, "runtime_settings", lambda: tight)

    # Task 1 & Task 2 on same company share the process-level breaker store
    rt1, _a1, co, user = _seed_runtime(db_session, allowed_tools=["metric_lookup"])
    rt1._breaker_store = shared_breaker_store()
    # Second task in same company
    task2 = AnalysisTask(
        user_id=user.id,
        company_id=co.id,
        question="Task 2",
        status="running",
        stage="querying_data",
        active_execution_id="exec-task2",
    )
    db_session.add(task2)
    db_session.flush()
    task2.tool_policy_snapshot = {
        **(task2.tool_policy_snapshot or {}),
        "allowed_tools": ["metric_lookup"],
    }
    db_session.flush()
    attempt2 = TaskExecutionAttempt(
        task_id=task2.id,
        execution_id="exec-task2",
        lease_expires_at=datetime.now(timezone.utc) + timedelta(minutes=1),
    )
    db_session.add(attempt2)
    db_session.flush()
    rt2 = ToolRuntime(
        db=db_session,
        attempt=attempt2,
        context=ToolRuntimeContext(
            task_id=task2.id, company_id=co.id, allowed_document_ids=frozenset()
        ),
        sleep=lambda _s: None,
    )

    failing = _NamedTool(
        "metric_lookup",
        [ToolOutput(success=False, error="timeout", error_code="tool_call_timeout")]
        * 6,
    )
    # 2 failures from task 1 (2 attempts), then 1 call from task 2 hits threshold=3 -> 2nd call in task 2 opens circuit
    rt1.execute(failing, ToolInput(parameters={"name": "销售额"}))
    rt2.execute(failing, ToolInput(parameters={"name": "销售额"}))
    blocked = rt2.execute(failing, ToolInput(parameters={"name": "销售额"}))
    assert blocked.error_code == CIRCUIT_OPEN_CODE

    # Reset hook clears shared state
    reset_shared_tool_resilience()
    assert rt2.circuit_open("metric_lookup") is None


def test_tool_service_handler_exception_is_isolated_to_company_not_shared_service_breaker(
    db_session, monkeypatch
):
    """S06-F02: one tenant's crashing handler must not trip the global tool-service breaker."""
    store = InMemoryBreakerStore()
    server = create_tool_server(
        signing_key=get_settings().tool_context_signing_key.get_secret_value().encode(),
        session_factory=lambda: nullcontext(db_session),
        tools={
            "doc_list": ServiceTool(
                read=lambda _db, _ctx, _args: (_ for _ in ()).throw(
                    KeyError("postgresql://u:SecretLeak@10.0.0.9:5432/db")
                )
            )
        },
    )
    rt, _a, _co, _u = _seed_runtime(
        db_session,
        allowed_tools=["doc_list"],
        tool_server=server,
        breaker_store=store,
    )
    settings = get_settings().model_copy(
        update={"tool_service_enabled": True, "tool_breaker_failure_threshold": 3}
    )
    monkeypatch.setattr(tool_runtime, "runtime_settings", lambda: settings)

    out1 = rt.execute(_NamedTool("doc_list", []), ToolInput(parameters={}))
    out2 = rt.execute(_NamedTool("doc_list", []), ToolInput(parameters={}))
    assert out1.error_code == "tool_handler_failed"
    assert "SecretLeak" not in (out1.error or "")
    assert out2.error_code == CIRCUIT_OPEN_CODE
    service_breaker, _dep_breaker = rt._breakers("doc_list")  # type: ignore[misc]
    assert service_breaker is not None
    assert service_breaker.is_open() is False  # global service breaker stayed closed!


# --- 6. SoftTimeLimitExceeded pass-through ----------------------------------


def test_soft_time_limit_propagates_across_all_tool_layers(db_session, monkeypatch):
    from app.modules.runtime.tool_guard import CircuitBreaker, run_with_timeout
    from app.modules.runtime.tools import mcp_client

    # 1. ToolRuntime
    rt, _a, _co, _u = _seed_runtime(
        db_session, allowed_tools=["metric_lookup"], breaker_store=None
    )
    with pytest.raises(SoftTimeLimitExceeded):
        rt.execute(
            _NamedTool("metric_lookup", [SoftTimeLimitExceeded()]),
            ToolInput(parameters={"name": "销售额"}),
        )

    # 2. run_tool_loop
    gw = _ScriptedGateway(
        [ToolChatResponse(None, (ToolCall("c1", "probe", '{"count": 1}'),))]
    )
    with pytest.raises(SoftTimeLimitExceeded):
        run_tool_loop(
            gw,
            system_prompt="s",
            user_prompt="u",
            specs=[_PROBE_SPEC],
            handlers={
                "probe": lambda _a: (_ for _ in ()).throw(SoftTimeLimitExceeded())
            },
            limits=LoopLimits(backoff_seconds=0),
        )

    # 3. run_with_timeout
    with pytest.raises(SoftTimeLimitExceeded):
        run_with_timeout(
            lambda: (_ for _ in ()).throw(SoftTimeLimitExceeded()),
            timeout_seconds=1.0,
            invocation_id="soft-1",
            fence=InvocationFence(),
        )

    # 4. CircuitBreaker._safely
    class _SoftLimitStore(InMemoryBreakerStore):
        def exists(self, key: str) -> int:
            raise SoftTimeLimitExceeded()

    with pytest.raises(SoftTimeLimitExceeded):
        CircuitBreaker("k", _SoftLimitStore()).before_call()

    # 5. mcp_client.call_tool
    rt_s, _a_s, co_s, u_s = _seed_runtime(
        db_session, allowed_tools=["doc_list"], breaker_store=None
    )
    ctx = issue(
        task_id=rt_s._attempt.task_id,
        execution_id=rt_s._attempt.execution_id,
        logical_call_id="l1",
        actor_id=u_s.id,
        authorized_role="analyst",
        company_id=co_s.id,
        document_scope_sha256="a" * 64,
        now=1_800_000_000,
        ttl_seconds=60,
    )

    async def _raise_soft(*_a, **_k):
        raise SoftTimeLimitExceeded()

    monkeypatch.setattr(mcp_client, "_call", _raise_soft)
    with pytest.raises(SoftTimeLimitExceeded):
        call_tool(
            "http://127.0.0.1:9/mcp",
            "doc_list",
            {},
            ctx,
            key=b"k" * 32,
            timeout_seconds=1.0,
            fence=InvocationFence(),
        )


def test_mcp_client_timeout_voids_invocation_and_discards_late_reply(
    db_session, monkeypatch
):
    from app.modules.runtime.tools import mcp_client

    rt_s, _a_s, co_s, u_s = _seed_runtime(
        db_session, allowed_tools=["doc_list"], breaker_store=None
    )
    ctx = issue(
        task_id=rt_s._attempt.task_id,
        execution_id=rt_s._attempt.execution_id,
        logical_call_id="l-timeout",
        actor_id=u_s.id,
        authorized_role="analyst",
        company_id=co_s.id,
        document_scope_sha256="a" * 64,
        now=1_800_000_000,
        ttl_seconds=60,
    )
    fence = InvocationFence()

    async def _slow_call(
        server,
        name,
        arguments,
        context,
        key,
        timeout_seconds,
        active_fence,
        invocation_id,
        state,
    ):
        import asyncio

        state["connected"] = True
        await asyncio.sleep(0.2)
        return mcp_client.ServiceReply(success=True, data={"documents": []})

    monkeypatch.setattr(mcp_client, "_call", _slow_call)
    reply = call_tool(
        "http://127.0.0.1:9/mcp",
        "doc_list",
        {},
        ctx,
        key=b"k" * 32,
        timeout_seconds=0.02,
        fence=fence,
        invocation_id="inv-mcp-1",
    )
    assert reply.success is False
    assert reply.error_code == "tool_call_timeout"
    assert fence.is_void("inv-mcp-1")
    assert fence.accept_or_discard("inv-mcp-1", {"late": True}) is None
