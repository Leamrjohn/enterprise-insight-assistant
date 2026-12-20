"""P2a-1 tests: stateless Condenser, evidence-ID invariant, loop hard limits,
duplicate-call refs, unsupported-gateway stop, and ToolRuntime doc scope."""

from __future__ import annotations

import copy
import json
from dataclasses import replace

from app.core.gateway.base import (
    ModelGateway,
    ToolCall,
    ToolCallingUnsupportedError,
    ToolChatResponse,
)
from app.modules.analysis.tool_protocol import Tool, ToolInput, ToolOutput
from app.modules.runtime import tool_runtime as tool_runtime_module
from app.modules.runtime.context.condenser import condense_messages
from app.modules.runtime.context.policies.tool_loop import TOOL_LOOP
from app.modules.runtime.schemas import ToolPolicy
from app.modules.runtime.tool_loop import (
    LoopLimits,
    ToolReply,
    ToolSpec,
    run_tool_loop,
)
from app.modules.runtime.tool_runtime import ToolRuntime, ToolRuntimeContext
from app.modules.runtime.tools.results import (
    ReadResultArgs,
    ToolResultStore,
    evidence_id_tags,
    extract_evidence_refs,
)
from pydantic import BaseModel, ConfigDict


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: int


SPEC = ToolSpec(
    name="probe",
    version="probe/v1",
    purpose="探测",
    when_to_use="需要时",
    when_not_to_use="不需要时",
    example={"value": 1},
    common_errors=("value 必须是整数",),
    input_model=_Args,
)


class _Scripted(ModelGateway):
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests: list[list[dict]] = []

    def chat(self, prompt, system_prompt=None, *, json_mode=False):
        raise AssertionError("not used")

    def chat_with_tools(self, messages, tools, *, tool_choice="auto"):
        self.requests.append([dict(m) for m in messages])
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def count_tokens(self, text):
        return len(text)


# --- 1. Evidence-ID preservation in ToolResultStore & Condenser -----------------


def test_tool_result_store_preserves_chunk_fact_and_evidence_ids_and_pages_evidences():
    store = ToolResultStore()
    payload = {
        "status": "ready",
        "evidence_id": "E2",
        "fact_ids": ["F1", "F2"],
        "evidences": [
            {"chunk_id": 101, "content": "华东区退货规则" * 40},
            {"chunk_id": 202, "content": "华南区退货规则" * 40},
            {"chunk_id": 303, "content": "华北区退货规则" * 40},
            {"chunk_id": 404, "content": "西南区退货规则" * 40},
        ],
    }

    handle = store.put("search_documents", payload)

    assert handle["result_id"] == "R1"
    assert handle["evidence_id"] == "E2"
    assert handle["chunk_ids"] == [101, 202, 303, 404]
    assert handle["fact_ids"] == ["F1", "F2"]
    assert handle["total_items"] == 4
    assert evidence_id_tags(payload) <= evidence_id_tags(handle)

    page, err = store.read(ReadResultArgs(result_id="R1", offset=3, limit=2))
    assert err is None
    assert [item["chunk_id"] for item in page["items"]] == [404]
    assert page["has_more"] is False


def test_condenser_is_stateless_and_preserves_all_evidence_ids():
    tight = replace(TOOL_LOOP, budget_tokens=900, output_reserve_tokens=150)
    big_rag = {
        "status": "ready",
        "evidences": [
            {"chunk_id": 11, "content": "企业政策文档正文细节" * 45},
            {"chunk_id": 22, "content": "补充审批流程说明正文" * 45},
        ],
    }
    big_sql = {
        "evidence_id": "E1",
        "fact_ids": ["F7"],
        "columns": ["区域", "销售额"],
        "rows": [[f"区域{i}", "99999.00"] for i in range(40)],
        "total_rows": 40,
    }
    original_messages = [
        {"role": "system", "content": "系统规则"},
        {"role": "user", "content": "分析华东区销售额与退货政策"},
        {
            "role": "assistant",
            "content": "思考" * 80,
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "search_documents", "arguments": "{}"},
                },
                {
                    "id": "c2",
                    "type": "function",
                    "function": {"name": "run_sql", "arguments": "{}"},
                },
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "c1",
            "content": json.dumps(big_rag, ensure_ascii=False),
        },
        {
            "role": "tool",
            "tool_call_id": "c2",
            "content": json.dumps(big_sql, ensure_ascii=False),
        },
        {"role": "assistant", "content": "继续核对"},
    ]
    snapshot = copy.deepcopy(original_messages)

    store = ToolResultStore()
    compacted: set[str] = set()
    condensed = condense_messages(
        original_messages,
        policy=tight,
        store=store,
        compacted=compacted,
        tool_names={"c1": "search_documents", "c2": "run_sql"},
    )

    # Stateless: caller's list and dicts are never mutated.
    assert original_messages == snapshot
    assert condensed.handles_created >= 1
    assert condensed.compacted_call_ids
    expected_tags = {"chunk:11", "chunk:22", "evidence:E1", "fact:F7"}
    assert expected_tags <= condensed.preserved_evidence_ids
    assert any(
        entry.name == "history" and entry.action == "compressed"
        for entry in condensed.manifest.sections
    )


def test_condenser_refuses_lossy_handle_that_drops_evidence_ids():
    tight = replace(TOOL_LOOP, budget_tokens=400, output_reserve_tokens=50)
    rag_payload = {
        "status": "ready",
        "evidences": [{"chunk_id": 505, "content": "长文档内容" * 60}],
    }
    messages = [
        {"role": "system", "content": "规则"},
        {"role": "user", "content": "问题"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1"}]},
        {
            "role": "tool",
            "tool_call_id": "c1",
            "content": json.dumps(rag_payload, ensure_ascii=False),
        },
    ]

    condensed = condense_messages(
        messages,
        policy=tight,
        store=ToolResultStore(),
        compacted=set(),
        tool_names={"c1": "search_documents"},
        # Simulate a defective handle builder that strips chunk_id.
        to_handle=lambda _msg: {"result_id": "R1", "note": "stripped"},
    )

    assert condensed.compacted_call_ids == ()
    assert "chunk:505" in condensed.preserved_evidence_ids
    assert json.loads(condensed.messages[3]["content"]) == rag_payload


def test_condenser_shortens_older_assistant_prose_unless_it_holds_evidence_ids():
    tight = replace(TOOL_LOOP, budget_tokens=320, output_reserve_tokens=50)
    messages = [
        {"role": "system", "content": "规则"},
        {"role": "user", "content": "问题"},
        {"role": "assistant", "content": "无编号的长思考过程" * 30},
        {
            "role": "assistant",
            "content": "前面提到很多背景信息" * 15 + " 关键编号 E9 不可丢",
        },
        {"role": "assistant", "content": "最近一条回复"},
        {"role": "user", "content": "追问"},
    ]

    condensed = condense_messages(
        messages,
        policy=tight,
        store=ToolResultStore(),
        compacted=set(),
        tool_names={},
    )

    assert len(condensed.messages[2]["content"]) < len(messages[2]["content"])
    # Prose containing E9 at the tail must not be truncated.
    assert condensed.messages[3]["content"] == messages[3]["content"]
    # Recent turns and user messages stay untouched.
    assert condensed.messages[4]["content"] == "最近一条回复"
    assert condensed.messages[5]["content"] == "追问"


# --- 2. Hard ceilings & duplicate-call refs in run_tool_loop --------------------


def test_loop_enforces_cumulative_token_budget_before_sending():
    gateway = _Scripted(
        [
            ToolChatResponse(None, (ToolCall("c1", "probe", '{"value": 1}'),)),
            ToolChatResponse(None, (ToolCall("c2", "probe", '{"value": 2}'),)),
            ToolChatResponse("不会发到这一轮"),
        ]
    )
    result = run_tool_loop(
        gateway,
        system_prompt="系统规则" * 20,
        user_prompt="用户问题" * 20,
        specs=[SPEC],
        handlers={
            "probe": lambda a: ToolReply({"evidence_id": f"E{a.value}", "ok": True})
        },
        limits=LoopLimits(max_rounds=5, max_total_tokens=220, backoff_seconds=0),
        sleep=lambda _s: None,
    )

    assert result.stop_reason == "token_budget_exceeded"
    assert result.limit_detail == "max_total_tokens"
    assert result.rounds == 1
    assert len(gateway.requests) == 1
    assert result.total_tokens > 0


def test_loop_enforces_deadline_between_tools_in_same_round():
    batch = ToolChatResponse(
        None,
        (
            ToolCall("c1", "probe", '{"value": 1}'),
            ToolCall("c2", "probe", '{"value": 2}'),
        ),
    )
    # t=100 start, t=101 round head, t=102 before tool 1, t=115 before tool 2 (> deadline 110)
    times = iter([100.0, 101.0, 102.0, 115.0])
    seen: list[int] = []
    result = run_tool_loop(
        _Scripted([batch, ToolChatResponse("never")]),
        system_prompt="s",
        user_prompt="u",
        specs=[SPEC],
        handlers={"probe": lambda a: seen.append(a.value) or ToolReply({"ok": True})},
        limits=LoopLimits(
            max_seconds=90.0, deadline_monotonic=110.0, backoff_seconds=0
        ),
        clock=lambda: next(times),
        sleep=lambda _s: None,
    )

    assert result.stop_reason == "limit_reached"
    assert result.limit_detail == "wall_time"
    assert seen == [1]


def test_loop_stops_cleanly_on_cancel_check():
    calls = 0

    def cancelled() -> bool:
        nonlocal calls
        calls += 1
        return calls >= 2

    seen: list[int] = []
    result = run_tool_loop(
        _Scripted(
            [
                ToolChatResponse(None, (ToolCall("c1", "probe", '{"value": 1}'),)),
                ToolChatResponse("never"),
            ]
        ),
        system_prompt="s",
        user_prompt="u",
        specs=[SPEC],
        handlers={"probe": lambda a: seen.append(a.value) or ToolReply({"ok": True})},
        limits=LoopLimits(backoff_seconds=0),
        cancel_check=cancelled,
        sleep=lambda _s: None,
    )

    assert result.stop_reason == "cancelled"
    assert seen == []


def test_loop_distinguishes_tool_calling_unsupported_from_model_error():
    gateway = _Scripted([ToolCallingUnsupportedError("local gateway")])
    result = run_tool_loop(
        gateway,
        system_prompt="s",
        user_prompt="u",
        specs=[SPEC],
        handlers={"probe": lambda _a: ToolReply({"ok": True})},
        limits=LoopLimits(backoff_seconds=0),
    )

    assert result.stop_reason == "tool_calling_unsupported"
    assert result.rounds == 1


def test_duplicate_call_returns_existing_evidence_ref_and_blocks_third_repeat():
    gateway = _Scripted(
        [
            ToolChatResponse(None, (ToolCall("c1", "probe", '{"value": 7}'),)),
            ToolChatResponse(None, (ToolCall("c2", "probe", '{"value": 7}'),)),
            ToolChatResponse("复用 E3 作答"),
        ]
    )
    ran: list[int] = []

    def handler(args: _Args) -> ToolReply:
        ran.append(args.value)
        return ToolReply({"evidence_id": "E3", "rows": [[1]]})

    result = run_tool_loop(
        gateway,
        system_prompt="s",
        user_prompt="u",
        specs=[SPEC],
        handlers={"probe": handler},
        limits=LoopLimits(deduplicate_calls=True, backoff_seconds=0),
        sleep=lambda _s: None,
    )

    assert result.stop_reason == "answered_in_text"
    assert ran == [7]
    assert result.trace[1]["error_code"] == "tool_call_duplicate"
    duplicate_msg = json.loads(gateway.requests[-1][-1]["content"])
    assert "E3" in duplicate_msg["error"]
    assert duplicate_msg["existing_refs"] == {"evidence_id": "E3"}

    # Repeating a third time stops immediately as no_progress without rerunning.
    ran_repeat: list[int] = []
    repeat_result = run_tool_loop(
        _Scripted(
            [
                ToolChatResponse(None, (ToolCall("c1", "probe", '{"value": 7}'),)),
                ToolChatResponse(None, (ToolCall("c2", "probe", '{"value": 7}'),)),
                ToolChatResponse(None, (ToolCall("c3", "probe", '{"value": 7}'),)),
            ]
        ),
        system_prompt="s",
        user_prompt="u",
        specs=[SPEC],
        handlers={
            "probe": lambda a: (
                ran_repeat.append(a.value)
                or ToolReply({"evidence_id": "E3", "chunk_ids": [88]})
            )
        },
        limits=LoopLimits(deduplicate_calls=True, backoff_seconds=0),
        sleep=lambda _s: None,
    )
    assert repeat_result.stop_reason == "no_progress"
    assert ran_repeat == [7]


def test_read_result_is_exempt_from_duplicate_call_blocking():
    big_rows = [[i, f"客户{i:04d}"] for i in range(60)]
    gateway = _Scripted(
        [
            ToolChatResponse(None, (ToolCall("c1", "probe", '{"value": 1}'),)),
            ToolChatResponse(
                None,
                (
                    ToolCall(
                        "c2",
                        "read_result",
                        '{"result_id": "R1", "offset": 0, "limit": 2}',
                    ),
                ),
            ),
            ToolChatResponse(
                None,
                (
                    ToolCall(
                        "c3",
                        "read_result",
                        '{"result_id": "R1", "offset": 0, "limit": 2}',
                    ),
                ),
            ),
            ToolChatResponse("二次翻页正常"),
        ]
    )

    result = run_tool_loop(
        gateway,
        system_prompt="s",
        user_prompt="u",
        specs=[SPEC],
        handlers={"probe": lambda _a: ToolReply({"rows": big_rows, "total_rows": 60})},
        limits=LoopLimits(
            deduplicate_calls=True, result_max_tokens=100, backoff_seconds=0
        ),
        sleep=lambda _s: None,
    )

    assert result.stop_reason == "answered_in_text"
    assert [step["error_code"] for step in result.trace] == [None, None, None]
    last_page = json.loads(gateway.requests[-1][-1]["content"])
    assert last_page["items"] == big_rows[:2]


def test_extract_evidence_refs_finds_nested_direct_tool_refs():
    refs = extract_evidence_refs(
        {
            "result": {
                "evidences": [{"chunk_id": 12}, {"chunk_id": 15}, {"chunk_id": 12}],
                "write_operation_id": 42,
            }
        }
    )
    assert refs == {"chunk_ids": [12, 15], "write_operation_id": 42}


# --- 3. ToolRuntime worker-side frozen document scope for doc_read/diff ---------


class _FakeDocTool(Tool):
    def __init__(self, tool_name: str) -> None:
        self._name = tool_name
        self.calls: list[dict] = []

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return f"fake {self._name}"

    def execute(self, input: ToolInput) -> ToolOutput:
        self.calls.append(dict(input.parameters))
        return ToolOutput(success=True, data={"ok": True})


class _StubTask:
    def __init__(self, *, allowed_tools: list[str]) -> None:
        self.id = 99
        self.status = "running"  # N-2: tools run only for the live execution
        self.active_execution_id = "exec-99"
        self.user_id = 7
        self.company_id = 3
        self.tool_policy_snapshot = ToolPolicy(
            allowed_tools=allowed_tools,
            require_company_scope=True,
            require_frozen_document_scope=True,
        ).model_dump()
        self.tool_budget_snapshot = {"max_calls": 10, "max_calls_per_tool": 5}
        self.tool_budget_usage = {"calls": 0, "calls_by_tool": {}}


class _StubAttempt:
    def __init__(self) -> None:
        self.id = 501
        self.task_id = 99
        self.execution_id = "exec-99"


class _StubDb:
    def __init__(self, task: _StubTask) -> None:
        self.task = task
        self.added: list[object] = []
        self.commits = 0

    def get(self, _model, _pk, **_kwargs):
        return self.task

    def add(self, obj) -> None:
        self.added.append(obj)

    def commit(self) -> None:
        self.commits += 1


def _build_runtime(
    monkeypatch,
    *,
    allowed_document_ids: frozenset[int],
    visible: bool = True,
) -> tuple[ToolRuntime, _StubTask]:
    task = _StubTask(allowed_tools=["doc_read", "doc_version_diff", "doc_list"])
    db = _StubDb(task)
    monkeypatch.setattr(
        tool_runtime_module, "current_member_allowed", lambda *_a, **_k: True
    )
    monkeypatch.setattr(
        tool_runtime_module, "documents_still_visible", lambda *_a, **_k: visible
    )
    monkeypatch.setattr(
        tool_runtime_module, "append_workflow_event", lambda *_a, **_k: None
    )
    monkeypatch.setattr(ToolRuntime, "_on_service", staticmethod(lambda _name: False))
    runtime = ToolRuntime(
        db=db,  # type: ignore[arg-type]
        attempt=_StubAttempt(),  # type: ignore[arg-type]
        context=ToolRuntimeContext(
            task_id=99,
            company_id=3,
            allowed_document_ids=allowed_document_ids,
        ),
    )
    return runtime, task


def test_tool_runtime_denies_doc_read_outside_frozen_document_scope(monkeypatch):
    runtime, task = _build_runtime(
        monkeypatch, allowed_document_ids=frozenset({10, 20})
    )
    tool = _FakeDocTool("doc_read")
    wrapped = runtime.wrap(tool)

    out = wrapped.execute(ToolInput(parameters={"document_id": 999}))

    assert out.success is False
    assert out.error_code == "tool_document_scope_denied"
    assert tool.calls == []
    # Denied before budget stage: zero tool budget consumed.
    assert task.tool_budget_usage["calls"] == 0


def test_tool_runtime_denies_doc_version_diff_when_either_doc_is_out_of_scope(
    monkeypatch,
):
    runtime, task = _build_runtime(
        monkeypatch, allowed_document_ids=frozenset({10, 20})
    )
    tool = _FakeDocTool("doc_version_diff")
    wrapped = runtime.wrap(tool)

    out = wrapped.execute(
        ToolInput(parameters={"document_id": 10, "other_document_id": 999})
    )

    assert out.success is False
    assert out.error_code == "tool_document_scope_denied"
    assert tool.calls == []
    assert task.tool_budget_usage["calls"] == 0


def test_tool_runtime_denies_doc_read_when_frozen_scope_is_empty(monkeypatch):
    runtime, _ = _build_runtime(monkeypatch, allowed_document_ids=frozenset())
    tool = _FakeDocTool("doc_read")
    wrapped = runtime.wrap(tool)

    out = wrapped.execute(ToolInput(parameters={"document_id": 10}))

    assert out.success is False
    assert out.error_code == "tool_document_scope_denied"
    assert tool.calls == []


def test_tool_runtime_denies_doc_read_when_live_visibility_was_revoked(monkeypatch):
    runtime, task = _build_runtime(
        monkeypatch, allowed_document_ids=frozenset({10}), visible=False
    )
    tool = _FakeDocTool("doc_read")
    wrapped = runtime.wrap(tool)

    out = wrapped.execute(ToolInput(parameters={"document_id": 10}))

    assert out.success is False
    assert out.error_code == "tool_document_current_authorization_denied"
    assert tool.calls == []
    assert task.tool_budget_usage["calls"] == 0


def test_tool_runtime_allows_in_scope_and_visible_doc_read(monkeypatch):
    runtime, task = _build_runtime(
        monkeypatch, allowed_document_ids=frozenset({10}), visible=True
    )
    tool = _FakeDocTool("doc_read")
    wrapped = runtime.wrap(tool)

    # _with_evidence validates DocReadOutput; return matching contract fields.
    def _valid_execute(input: ToolInput) -> ToolOutput:
        tool.calls.append(dict(input.parameters))
        return ToolOutput(
            success=True,
            data={
                "document_id": 10,
                "name": "退货政策",
                "content": "正文",
                "offset": 0,
                "next_offset": None,
            },
        )

    tool.execute = _valid_execute  # type: ignore[method-assign]
    out = wrapped.execute(ToolInput(parameters={"document_id": 10}))

    assert out.success is True
    assert len(tool.calls) == 1
    assert task.tool_budget_usage["calls"] == 1
