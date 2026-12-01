"""The loop that lets a model choose tools, with every limit held by code.

The model proposes a call; a handler decides what really happens and how the
outcome counts.  Scope, permissions and SQL validation stay in the handlers and
ToolRuntime, so nothing the model writes can widen them.

T8: before every round the loop measures what it is about to send against its
context policy.  A result over the size limit reaches the model as a handle
(runtime/tools/results.py); near the budget the earliest results become
handles too; still over, the loop stops and sends nothing.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any, Literal, cast

from app.core.config.snapshot import runtime_settings
from app.core.exceptions import PermanentModelError, RetryableModelError
from app.core.gateway.base import ModelGateway, ToolCall
from app.modules.runtime.context.engine import (
    ContextBuild,
    ContextPolicy,
    build_context,
    count_tokens,
)
from app.modules.runtime.context.policies.tool_loop import TOOL_LOOP
from app.modules.runtime.model_governance import (
    ModelBudgetExceeded,
    ModelCallCancelled,
    model_context_scope,
)
from app.modules.runtime.tools.definition import SideEffect, ToolDefinition
from app.modules.runtime.tools.results import (
    READ_RESULT,
    ReadResultArgs,
    ToolResultStore,
)
from pydantic import BaseModel, ValidationError

logger = logging.getLogger(__name__)

Outcome = Literal["ok", "repairable", "denied", "exhausted", "unavailable", "finish"]
StopReason = Literal[
    "finished",  # A handler reached a final result.
    "answered_in_text",  # The model stopped calling tools.
    "no_progress",  # The same error came back twice, or repairs ran out.
    "denied",  # Permission problem: never retried, never switched.
    "exhausted",  # A task budget ran out.
    "unavailable",  # A tool's infrastructure is down, retries already spent.
    "limit_reached",  # Round, call or time ceiling.
    "model_error",  # The model service failed after code-level retries.
    "context_budget",  # T8: even with handles the next round would not fit.
]


@dataclass(frozen=True)
class ToolSpec:
    """One entry of the tool catalog: what the model reads, and its parameter contract."""

    name: str
    version: str
    purpose: str
    when_to_use: str
    when_not_to_use: str
    example: dict
    common_errors: tuple[str, ...]
    input_model: type[BaseModel]
    side_effect: SideEffect = "read"

    @classmethod
    def from_definition(cls, definition: ToolDefinition) -> ToolSpec:
        """T3b-2: the model reads what the registry declares, never a second copy."""
        text = definition.model_text
        if text is None:
            raise ValueError(f"{definition.name} declares no model_text")
        return cls(
            name=definition.name,
            version=definition.contract_version,
            purpose=text.purpose,
            when_to_use=text.when_to_use,
            when_not_to_use=text.when_not_to_use,
            example=text.example,
            common_errors=text.common_errors,
            input_model=definition.input_model,
            side_effect=definition.side_effect,
        )

    def to_openai(self) -> dict:
        description = (
            f"{self.purpose}\n何时用：{self.when_to_use}\n"
            f"何时不用：{self.when_not_to_use}\n"
            f"示例参数：{json.dumps(self.example, ensure_ascii=False)}\n"
            f"常见错误：{'；'.join(self.common_errors)}"
        )
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": description,
                "parameters": self.input_model.model_json_schema(),
            },
        }


@dataclass(frozen=True)
class ToolReply:
    """What a handler decided: what the model sees, and how the outcome counts."""

    content: dict
    outcome: Outcome = "ok"
    error_code: str | None = None


def _setting(name: str) -> Callable[[], Any]:
    return lambda: getattr(runtime_settings(), name)


@dataclass(frozen=True)
class LoopLimits:
    """Defaults come from the TOOL_LOOP_* settings (K1)."""

    max_rounds: int = field(default_factory=_setting("tool_loop_max_rounds"))
    max_tool_calls: int = field(default_factory=_setting("tool_loop_max_tool_calls"))
    max_repairs: int = field(default_factory=_setting("tool_loop_max_repairs"))
    max_seconds: float = field(default_factory=_setting("tool_loop_max_seconds"))
    model_retries: int = field(default_factory=_setting("tool_loop_model_retries"))
    backoff_seconds: float = field(
        default_factory=_setting("tool_loop_backoff_seconds")
    )
    # T8: what one round may send, and how big one result may be before a handle.
    context: ContextPolicy = TOOL_LOOP
    result_max_tokens: int = field(
        default_factory=_setting("tool_loop_result_max_tokens")
    )


@dataclass(frozen=True)
class LoopPolicy:
    """T8: which tools an agent's loop may offer, and the ceilings on that loop."""

    specs: tuple[ToolSpec, ...]
    limits: LoopLimits = field(default_factory=LoopLimits)


@dataclass
class LoopResult:
    stop_reason: StopReason
    text: str | None = None
    rounds: int = 0
    trace: list[dict] = field(default_factory=list)
    # T8: the largest round measured, and how many results became handles.
    max_context_tokens: int = 0
    handles: int = 0


Handler = Callable[[BaseModel], ToolReply]
_STOP_ON_OUTCOME: dict[str, StopReason] = {
    "finish": "finished",
    "denied": "denied",
    "exhausted": "exhausted",
    "unavailable": "unavailable",
}


def _parse_arguments(call: ToolCall, spec: ToolSpec) -> BaseModel | ToolReply:
    try:
        return spec.input_model.model_validate(json.loads(call.arguments or "{}"))
    except json.JSONDecodeError:
        return ToolReply(
            {"error": "参数不是合法 JSON，请重新生成。"},
            "repairable",
            "tool_arguments_not_json",
        )
    except ValidationError as error:
        # Only where and why: the values are the model's own text and may be long.
        problems = [
            f"{'.'.join(map(str, item['loc'])) or '参数'}: {item['msg']}"
            for item in error.errors()[:5]
        ]
        return ToolReply(
            {"error": "参数不符合约定。", "problems": problems},
            "repairable",
            "tool_arguments_invalid",
        )


def _call_model(
    gateway: ModelGateway,
    messages: list[dict],
    tools: list[dict],
    limits: LoopLimits,
    sleep: Callable[[float], None],
):
    for attempt in range(limits.model_retries + 1):
        try:
            return gateway.chat_with_tools(messages, tools)
        except RetryableModelError:
            if attempt == limits.model_retries:
                raise
            sleep(limits.backoff_seconds * (2**attempt))
    raise AssertionError("unreachable")


READ_RESULT_SPEC = ToolSpec.from_definition(READ_RESULT)
# A result this small stays in the conversation: its handle would not be shorter.
MIN_COMPACT_TOKENS = 100


def compact_oldest_results(
    messages: list[dict],
    *,
    fits: Callable[[list[dict]], bool],
    to_handle: Callable[[dict], dict | None],
    compacted: set[str],
) -> list[str]:
    """T8 补全练习：从最早的工具结果开始，逐条换成句柄，直到 fits(messages) 为真。

    输入：
      messages   本轮要发给模型的全部消息（会被原地修改）。
      fits       fits(messages) 为真表示已经低于压缩线，可以停了。
      to_handle  to_handle(message) 把一条工具消息存进句柄库，返回模型以后看到的
                 句柄字典；结果太小、不值得换时返回 None（什么也没存）。
      compacted  已经是句柄、或者已经判断过不值得换的 tool_call_id。
    规则：
      1. 一开始就 fits 时什么都不改，返回 []。
      2. 按消息顺序只看 role == "tool" 且 tool_call_id 不在 compacted 里的消息。
      3. 换法：message["content"] = json.dumps(句柄, ensure_ascii=False)；
         tool_call_id 保持不变（模型接口要求每个工具调用都有配对的结果）。
      4. 不管换没换（to_handle 返回 None 就是没换），都把 tool_call_id 加进 compacted，
         以后不再重复判断。
      5. 每换一条就重新检查 fits，满足就停。
      6. 永远不删消息，不改 system、user、assistant 消息。
    输出：真正换成句柄的 tool_call_id，按换的先后顺序。
    """
    changed: list[str] = []
    for message in messages:
        if fits(messages):
            break
        if message.get("role") != "tool" or message["tool_call_id"] in compacted:
            continue
        compacted.add(message["tool_call_id"])
        handle = to_handle(message)
        if handle is None:
            continue
        message["content"] = json.dumps(handle, ensure_ascii=False)
        changed.append(message["tool_call_id"])
    return changed


def _measure(policy: ContextPolicy, messages: list[dict]) -> ContextBuild:
    return build_context(
        policy,
        {
            "system": messages[0]["content"],
            "user": messages[1]["content"],
            "history": messages[2:],
        },
    )


def _fit(
    policy: ContextPolicy,
    messages: list[dict],
    *,
    store: ToolResultStore,
    compacted: set[str],
    tool_names: dict[str, str],
    on_handle: Callable[[], None],
) -> ContextBuild:
    """Measure the next round; near the budget, earliest results become handles."""
    threshold = policy.available_tokens * runtime_settings().context_compress_at
    initial = _measure(policy, messages)
    if initial.tokens < threshold:
        return initial
    history_before = count_tokens(messages[2:])

    def to_handle(message: dict) -> dict | None:
        if count_tokens(message["content"]) < MIN_COMPACT_TOKENS:
            return None
        name = tool_names.get(message["tool_call_id"], "unknown")
        handle = store.put(name, json.loads(message["content"]))
        on_handle()
        return handle

    changed = compact_oldest_results(
        messages,
        fits=lambda current: _measure(policy, current).tokens < threshold,
        to_handle=to_handle,
        compacted=compacted,
    )
    build = _measure(policy, messages)
    if not changed:
        return build
    sections = tuple(
        replace(
            entry,
            original_tokens=history_before,
            action="compressed",
            reason="near_budget",
        )
        if entry.name == "history"
        else entry
        for entry in build.manifest.sections
    )
    return replace(build, manifest=replace(build.manifest, sections=sections))


def _call_handler(handler: Handler, parsed: BaseModel, name: str) -> ToolReply:
    try:
        return handler(parsed)
    except (ModelBudgetExceeded, ModelCallCancelled):
        raise
    except Exception:
        logger.exception("Tool loop handler failed", extra={"tool": name})
        return ToolReply(
            {"error": "工具执行失败。"}, "unavailable", "tool_handler_failed"
        )


def run_tool_loop(
    gateway: ModelGateway,
    *,
    system_prompt: str,
    user_prompt: str,
    specs: list[ToolSpec] | tuple[ToolSpec, ...] = (),
    handlers: dict[str, Handler],
    limits: LoopLimits | None = None,
    policy: LoopPolicy | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> LoopResult:
    """Run until a handler finishes, the model stops, or a code-held limit is hit."""
    chosen_specs = policy.specs if policy is not None else tuple(specs)
    limits = (policy.limits if policy is not None else limits) or LoopLimits()
    by_name = {spec.name: spec for spec in chosen_specs}
    handlers = dict(handlers)  # read_result joins only this run's copy
    tools = [spec.to_openai() for spec in chosen_specs]
    messages: list[dict] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]
    result = LoopResult(stop_reason="limit_reached")
    started = clock()
    calls = 0
    repairs = 0
    seen_errors: set[tuple[str, str | None, str]] = set()
    store = ToolResultStore()
    compacted: set[str] = set()
    tool_names: dict[str, str] = {}

    def read_result(args: BaseModel) -> ToolReply:
        # The loop parsed the call with READ_RESULT's own input model.
        content, code = store.read(cast(ReadResultArgs, args))
        return ToolReply(content, "ok" if code is None else "repairable", code)

    def offer_read_result() -> None:
        # Shown only once a handle exists, so runs without one send what they always did.
        if READ_RESULT_SPEC.name not in by_name:
            by_name[READ_RESULT_SPEC.name] = READ_RESULT_SPEC
            handlers[READ_RESULT_SPEC.name] = read_result
            tools.append(READ_RESULT_SPEC.to_openai())

    while result.rounds < limits.max_rounds:
        if clock() - started > limits.max_seconds:
            return result
        build = _fit(
            limits.context,
            messages,
            store=store,
            compacted=compacted,
            tool_names=tool_names,
            on_handle=offer_read_result,
        )
        result.max_context_tokens = max(result.max_context_tokens, build.tokens)
        result.handles = len(store)
        if not build.fits:
            # Never sent: the caller sees why and takes its own fallback.
            logger.warning(
                "Tool loop context over budget",
                extra={"policy": limits.context.version, "tokens": build.tokens},
            )
            result.stop_reason = "context_budget"
            return result
        result.rounds += 1
        try:
            with model_context_scope(build.manifest):
                response = _call_model(gateway, messages, tools, limits, sleep)
        except (RetryableModelError, PermanentModelError) as error:
            logger.warning(
                "Tool loop model call failed", extra={"error": type(error).__name__}
            )
            result.stop_reason = "model_error"
            return result
        if not response.tool_calls:
            result.stop_reason = "answered_in_text"
            result.text = response.text
            return result
        messages.append(response.assistant_message())
        parallel_batch = len(response.tool_calls) > 1
        round_errors: set[tuple[str, str | None, str]] = set()

        for call in response.tool_calls:
            calls += 1
            tool_names[call.id] = call.name
            spec = by_name.get(call.name)
            if spec is None:
                reply = ToolReply(
                    {"error": "没有这个工具。", "available": sorted(by_name)},
                    "repairable",
                    "tool_unknown",
                )
            elif calls > limits.max_tool_calls:
                return result
            elif parallel_batch and spec.side_effect != "read":
                reply = ToolReply(
                    {"error": "写工具每次只能单独调用一个，请分轮提交。"},
                    "repairable",
                    "tool_parallel_write_not_allowed",
                )
            else:
                parsed = _parse_arguments(call, spec)
                reply = (
                    parsed
                    if isinstance(parsed, ToolReply)
                    else _call_handler(handlers[call.name], parsed, call.name)
                )
            result.trace.append(
                {
                    "tool": call.name,
                    "outcome": reply.outcome,
                    "error_code": reply.error_code,
                }
            )
            shown = reply.content
            if (
                reply.outcome == "ok"
                and call.name != READ_RESULT_SPEC.name
                and count_tokens(reply.content) > limits.result_max_tokens
            ):
                shown = store.put(call.name, reply.content)
                compacted.add(call.id)
                result.handles = len(store)
                offer_read_result()
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call.id,
                    "content": json.dumps(shown, ensure_ascii=False),
                }
            )
            stop = _STOP_ON_OUTCOME.get(reply.outcome)
            if stop is not None:
                result.stop_reason = stop
                return result
            if reply.outcome == "repairable":
                fingerprint = (
                    call.name,
                    reply.error_code,
                    json.dumps(reply.content, ensure_ascii=False, sort_keys=True),
                )
                repairs += 1
                if fingerprint in seen_errors or repairs > limits.max_repairs:
                    result.stop_reason = "no_progress"
                    return result
                round_errors.add(fingerprint)
        seen_errors |= round_errors
    return result
