"""The tool loop's limits hold whatever the model writes."""

import json
from dataclasses import replace

import pytest
from app.core.exceptions import PermanentModelError, RetryableModelError
from app.core.gateway.base import ModelGateway, ToolCall, ToolChatResponse
from app.modules.runtime.context.engine import count_tokens
from app.modules.runtime.context.policies.tool_loop import TOOL_LOOP
from app.modules.runtime.model_governance import (
    ModelBudgetExceeded,
    ModelCallCancelled,
    _context_manifest,
)
from app.modules.runtime.tool_loop import (
    LoopLimits,
    LoopPolicy,
    ToolReply,
    ToolSpec,
    compact_oldest_results,
    run_tool_loop,
)
from app.modules.runtime.tools import catalog
from app.modules.runtime.tools.registry import validate_definitions
from app.modules.runtime.tools.results import READ_RESULT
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


def _call(arguments='{"value": 1}', name="probe", call_id="c1"):
    return ToolChatResponse(None, (ToolCall(call_id, name, arguments),))


class _Scripted(ModelGateway):
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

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


def _run(responses, reply=None, limits=None, clock=None):
    gateway = _Scripted(responses)
    seen = []

    def handler(args):
        seen.append(args)
        return reply(args) if callable(reply) else (reply or ToolReply({"ok": True}))

    kwargs = {"clock": clock} if clock else {}
    result = run_tool_loop(
        gateway,
        system_prompt="s",
        user_prompt="u",
        specs=[SPEC],
        handlers={"probe": handler},
        limits=limits or LoopLimits(backoff_seconds=0),
        sleep=lambda _s: None,
        **kwargs,
    )
    return result, gateway, seen


def _tool_contents(gateway):
    return [
        json.loads(m["content"]) for m in gateway.requests[-1] if m["role"] == "tool"
    ]


def test_the_catalog_tells_the_model_when_to_use_and_when_not():
    function = SPEC.to_openai()["function"]
    assert "何时用" in function["description"]
    assert "何时不用" in function["description"]
    assert "常见错误" in function["description"]
    assert function["parameters"]["properties"]["value"]["type"] == "integer"


def test_a_finishing_handler_ends_the_loop():
    result, gateway, _ = _run([_call()], reply=ToolReply({"done": True}, "finish"))
    assert result.stop_reason == "finished"
    assert len(gateway.requests) == 1


def test_stopping_with_text_is_reported_as_such():
    result, _, _ = _run([_call(), ToolChatResponse("回答")])
    assert result.stop_reason == "answered_in_text"
    assert result.text == "回答"


def test_a_bad_argument_goes_back_to_the_model_without_reaching_the_handler():
    result, gateway, seen = _run([_call('{"value": "x"}'), ToolChatResponse("回答")])
    assert seen == []
    assert result.trace[0]["error_code"] == "tool_arguments_invalid"
    assert "value" in _tool_contents(gateway)[0]["problems"][0]


def test_invalid_json_goes_back_to_the_model():
    result, _, _ = _run([_call("{not json"), ToolChatResponse("回答")])
    assert result.trace[0]["error_code"] == "tool_arguments_not_json"


def test_an_invented_argument_is_refused():
    result, _, seen = _run(
        [_call('{"value": 1, "company_id": 9}'), ToolChatResponse("回答")]
    )
    assert seen == []
    assert result.trace[0]["error_code"] == "tool_arguments_invalid"


def test_an_unknown_tool_is_refused_and_named_alternatives_returned():
    result, gateway, _ = _run([_call(name="drop_table"), ToolChatResponse("回答")])
    assert result.trace[0]["error_code"] == "tool_unknown"
    assert _tool_contents(gateway)[0]["available"] == ["probe"]


def test_the_same_error_twice_is_no_progress():
    reply = ToolReply({"error": "字段不存在"}, "repairable", "sql_validation_error")
    result, _, seen = _run([_call(), _call(), _call()], reply=reply)
    assert result.stop_reason == "no_progress"
    assert len(seen) == 2


def test_different_errors_still_stop_after_the_repair_ceiling():
    count = iter(range(10))

    def reply(_args):
        return ToolReply({"error": f"错误{next(count)}"}, "repairable", "code")

    result, _, seen = _run([_call()] * 5, reply=reply)
    assert result.stop_reason == "no_progress"
    assert len(seen) == 3


def test_a_denial_stops_at_once_and_is_not_retried():
    reply = ToolReply({"error": "无权"}, "denied", "tool_company_scope_denied")
    result, gateway, seen = _run([_call(), _call()], reply=reply)
    assert result.stop_reason == "denied"
    assert len(seen) == 1
    assert len(gateway.requests) == 1


def test_an_exhausted_budget_stops_at_once():
    reply = ToolReply({"error": "用完"}, "exhausted", "tool_budget_exhausted")
    result, _, _ = _run([_call(), _call()], reply=reply)
    assert result.stop_reason == "exhausted"


def test_rounds_are_capped():
    result, gateway, _ = _run(
        [_call()] * 10, limits=LoopLimits(max_rounds=3, max_tool_calls=99)
    )
    assert result.stop_reason == "limit_reached"
    assert len(gateway.requests) == 3


def test_tool_calls_are_capped_even_when_one_round_asks_for_many():
    many = ToolChatResponse(
        None, tuple(ToolCall(f"c{i}", "probe", '{"value": 1}') for i in range(9))
    )
    result, _, seen = _run([many], limits=LoopLimits(max_tool_calls=4))
    assert result.stop_reason == "limit_reached"
    assert len(seen) == 4


def test_time_is_capped():
    times = iter([0.0, 1.0, 1000.0])
    result, gateway, _ = _run([_call()] * 3, clock=lambda: next(times))
    assert result.stop_reason == "limit_reached"
    assert len(gateway.requests) == 1


def test_a_temporary_model_failure_is_not_retried_inside_tool_loop():
    # P1a / S08-F04: transient retries belong to the gateway, not the loop.
    result, gateway, _ = _run([RetryableModelError("x")])
    # W0-7: stopped, but marked transient so the caller can retry at its layer.
    assert result.stop_reason == "model_retryable_error"
    assert len(gateway.requests) == 1


def test_a_model_failure_that_persists_ends_the_loop():
    result, _, _ = _run([RetryableModelError("x"), RetryableModelError("x")])
    assert result.stop_reason == "model_retryable_error"


def test_a_permanent_model_failure_is_not_retried():
    result, gateway, _ = _run([PermanentModelError("x")])
    assert result.stop_reason == "model_error"
    assert len(gateway.requests) == 1


def test_every_call_in_a_round_gets_its_own_reply():
    both = ToolChatResponse(
        None,
        (
            ToolCall("a", "probe", '{"value": 1}'),
            ToolCall("b", "probe", '{"value": 2}'),
        ),
    )
    _, gateway, seen = _run([both, ToolChatResponse("回答")])
    ids = [m["tool_call_id"] for m in gateway.requests[-1] if m["role"] == "tool"]
    assert ids == ["a", "b"]
    assert [args.value for args in seen] == [1, 2]


def test_read_result_definition_passes_registry_rules():
    assert validate_definitions((*catalog.TOOLS, READ_RESULT)) == []


def test_compact_oldest_results_swaps_in_order_and_keeps_call_ids():
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "q"},
        {"role": "assistant", "tool_calls": [{"id": "c1"}, {"id": "c2"}, {"id": "c3"}]},
        {"role": "tool", "tool_call_id": "c1", "content": '{"tiny": 1}'},
        {
            "role": "tool",
            "tool_call_id": "c2",
            "content": json.dumps({"rows": ["x" * 80]}),
        },
        {
            "role": "tool",
            "tool_call_id": "c3",
            "content": json.dumps({"rows": ["y" * 80]}),
        },
    ]
    compacted: set[str] = set()
    assert (
        compact_oldest_results(
            messages,
            fits=lambda _m: True,
            to_handle=lambda _m: {"r": 1},
            compacted=compacted,
        )
        == []
    )
    changed = compact_oldest_results(
        messages,
        fits=lambda m: "xxx" not in json.dumps(m),
        to_handle=lambda m: None if "tiny" in m["content"] else {"result_id": "R1"},
        compacted=compacted,
    )
    assert changed == ["c2"]
    assert compacted == {"c1", "c2"}
    assert json.loads(messages[4]["content"]) == {"result_id": "R1"}
    assert "y" in messages[5]["content"]  # stopped as soon as fits() turned True


def test_six_rounds_of_large_results_stay_under_budget_via_handles():
    big_rows = [[i, f"客户{i:04d}", "12345.67"] for i in range(400)]
    calls = [_call(f'{{"value": {i}}}', call_id=f"c{i}") for i in range(1, 6)]
    calls.append(
        _call('{"result_id": "R1", "offset": 3, "limit": 2}', "read_result", "c6")
    )
    gateway = _Scripted([*calls, ToolChatResponse("完成")])
    offered_Round1 = []

    orig = gateway.chat_with_tools

    def spy(messages, tools, *, tool_choice="auto"):
        offered_Round1.append([t["function"]["name"] for t in tools])
        return orig(messages, tools, tool_choice=tool_choice)

    gateway.chat_with_tools = spy  # type: ignore[method-assign]
    result = run_tool_loop(
        gateway,
        system_prompt="s",
        user_prompt="u",
        specs=[SPEC],
        handlers={"probe": lambda _a: ToolReply({"rows": big_rows, "total_rows": 400})},
        limits=LoopLimits(max_rounds=7, result_max_tokens=300, backoff_seconds=0),
        sleep=lambda _s: None,
    )
    assert result.stop_reason == "answered_in_text"
    assert result.rounds == 7
    assert result.handles == 5
    assert offered_Round1[0] == ["probe"]  # untouched until a handle exists
    assert "read_result" in offered_Round1[1]
    assert all(
        count_tokens(req) <= TOOL_LOOP.available_tokens for req in gateway.requests
    )
    page = json.loads(gateway.requests[-1][-1]["content"])
    assert page["items"] == big_rows[3:5] and page["has_more"] is True


def test_near_budget_loop_compacts_older_results_and_records_manifest():
    tight = replace(TOOL_LOOP, budget_tokens=1500, output_reserve_tokens=200)
    medium = {"rows": [[i, "华东渠道订单明细记录文本"] for i in range(35)]}
    manifests = []

    class _ManifestSpy(_Scripted):
        def chat_with_tools(self, messages, tools, *, tool_choice="auto"):
            manifests.append(_context_manifest.get())
            return super().chat_with_tools(messages, tools, tool_choice=tool_choice)

    gw = _ManifestSpy(
        [*(_call(call_id=f"c{i}") for i in range(5)), ToolChatResponse("ok")]
    )
    result = run_tool_loop(
        gw,
        system_prompt="规则",
        user_prompt="问题",
        specs=[SPEC],
        handlers={"probe": lambda _a: ToolReply(medium)},
        limits=LoopLimits(context=tight, result_max_tokens=5000, backoff_seconds=0),
        sleep=lambda _s: None,
    )
    assert result.stop_reason == "answered_in_text"
    assert result.handles >= 1
    assert all(m is not None and m.policy == "tool_loop/1" for m in manifests)
    assert any(
        e.action == "compressed" and e.reason == "near_budget"
        for m in manifests
        if m
        for e in m.sections
        if e.name == "history"
    )


def test_over_budget_context_stops_with_zero_silent_sends():
    tiny = replace(TOOL_LOOP, budget_tokens=200, output_reserve_tokens=150)
    gateway = _Scripted([ToolChatResponse("never")])
    result = run_tool_loop(
        gateway,
        system_prompt="规" * 200,
        user_prompt="问" * 200,
        specs=[SPEC],
        handlers={"probe": lambda _a: ToolReply({"ok": True})},
        limits=LoopLimits(context=tiny, backoff_seconds=0),
    )
    assert result.stop_reason == "context_budget"
    assert gateway.requests == []


def test_handles_cannot_be_read_across_loop_runs():
    big = {"rows": [[i, "机密数据" * 30] for i in range(30)]}
    _run(
        [_call(), ToolChatResponse("done")],
        reply=ToolReply(big),
        limits=LoopLimits(result_max_tokens=100, backoff_seconds=0),
    )
    # Task B tries to read R1 after forcing read_result open with its own handle,
    # and before any handle exists (unknown tool).
    r_before, _, _ = _run(
        [_call('{"result_id": "R1"}', "read_result"), ToolChatResponse("done")]
    )
    assert r_before.trace[0]["error_code"] == "tool_unknown"
    r_other, gw_other, _ = _run(
        [
            _call(call_id="b1"),
            _call('{"result_id": "R2"}', "read_result", "b2"),
            ToolChatResponse("done"),
        ],
        reply=ToolReply({"rows": [["任务B"] * 40]}),
        limits=LoopLimits(result_max_tokens=50, backoff_seconds=0),
    )
    assert r_other.trace[1]["error_code"] == "result_unknown"
    assert "机密数据" not in json.dumps(gw_other.requests, ensure_ascii=False)


def test_parallel_write_calls_are_refused_without_running():
    write_spec = replace(SPEC, name="save", side_effect="write")
    ran = []
    batch = ToolChatResponse(
        None,
        (ToolCall("a", "probe", '{"value": 1}'), ToolCall("b", "save", '{"value": 2}')),
    )
    gw = _Scripted([batch, ToolChatResponse("ok")])
    res = run_tool_loop(
        gw,
        system_prompt="s",
        user_prompt="u",
        policy=LoopPolicy(
            specs=(SPEC, write_spec), limits=LoopLimits(backoff_seconds=0)
        ),
        handlers={
            "probe": lambda a: ran.append(("r", a.value)) or ToolReply({"ok": 1}),
            "save": lambda a: ran.append(("w", a.value)) or ToolReply({"ok": 2}),
        },
        sleep=lambda _s: None,
    )
    assert ran == [("r", 1)]
    assert res.trace[1]["error_code"] == "tool_parallel_write_not_allowed"


@pytest.mark.parametrize(
    "stop_exc", [ModelBudgetExceeded("b"), ModelCallCancelled("c")]
)
def test_handler_crash_becomes_unavailable_while_task_stop_propagates(stop_exc):
    res, _, _ = _run(
        [_call()], reply=lambda _a: (_ for _ in ()).throw(RuntimeError("boom"))
    )
    assert res.stop_reason == "unavailable"
    assert res.trace[0]["error_code"] == "tool_handler_failed"
    with pytest.raises(type(stop_exc)):
        _run([_call()], reply=lambda _a: (_ for _ in ()).throw(stop_exc))
