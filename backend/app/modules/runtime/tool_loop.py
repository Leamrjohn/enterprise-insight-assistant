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
from dataclasses import dataclass, field
from typing import Any, Literal, cast
from uuid import uuid4

from app.core.config.snapshot import runtime_settings
from app.core.exceptions import PermanentModelError, RetryableModelError
from app.core.gateway.base import (
    ModelGateway,
    ToolCall,
    ToolCallingUnsupportedError,
)
from app.core.redaction import redact_tool_error, redact_tool_payload
from app.modules.runtime.context.condenser import (
    MIN_COMPACT_TOKENS,
    condense_messages,
)
from app.modules.runtime.context.engine import (
    ContextPolicy,
    count_tokens,
)
from app.modules.runtime.context.policies.tool_loop import TOOL_LOOP
from app.modules.runtime.model_governance import (
    ModelBudgetExceeded,
    ModelCallCancelled,
    model_context_scope,
)
from app.modules.runtime.tool_guard import (
    InvocationFence,
    ToolCallTimeoutError,
    run_with_timeout,
    shared_invocation_fence,
    step_deadline_scope,
)
from app.modules.runtime.tools.definition import SideEffect, ToolDefinition
from app.modules.runtime.tools.errors import (
    FailureCategory,
    Outcome,
    ToolStatus,
    classify_failure_category,
)
from app.modules.runtime.tools.results import (
    READ_RESULT,
    ReadResultArgs,
    ToolResultStore,
    extract_evidence_refs,
)
from celery.exceptions import SoftTimeLimitExceeded
from pydantic import BaseModel, ValidationError

logger = logging.getLogger(__name__)

StopReason = Literal[
    "finished",  # A handler reached a final result.
    "answered_in_text",  # The model stopped calling tools.
    "no_progress",  # The same error came back twice, or repairs ran out.
    "denied",  # Permission problem: never retried, never switched.
    "exhausted",  # A task budget ran out.
    "unavailable",  # A tool's infrastructure is down, retries already spent.
    "limit_reached",  # Round, call or wall-time ceiling.
    "token_budget_exceeded",  # P2a: cumulative token ceiling hit before next call.
    "model_error",  # The model service failed after code-level retries.
    # W0-7: a transient failure the gateway's retries did not clear; the caller
    # keeps what it collected or hands the error to the worker's retry.
    "model_retryable_error",
    "tool_calling_unsupported",  # P2a: gateway does not support native tool calling.
    "context_budget",  # T8: even with handles/condensation the next round would not fit.
    "cancelled",  # P2a: task was cancelled between rounds or tool calls.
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
    status: ToolStatus | None = None
    retryable: bool | None = None
    failure_category: FailureCategory | None = None

    def __post_init__(self) -> None:
        resolved_status = self.status
        if resolved_status is None:
            if self.outcome in ("repairable", "denied", "exhausted", "unavailable"):
                resolved_status = "failed"
            elif self.content.get("status") in ("empty", "insufficient_evidence") or (
                self.content.get("total_rows") == 0 and "evidence_id" in self.content
            ):
                resolved_status = "empty"
            else:
                resolved_status = "ok"
            object.__setattr__(self, "status", resolved_status)
        if resolved_status == "failed":
            if self.failure_category is None:
                category: FailureCategory
                if self.outcome == "denied":
                    category = "permission_or_circuit"
                elif self.outcome == "repairable":
                    category = "invalid_input"
                else:
                    category = classify_failure_category(self.error_code)
                object.__setattr__(self, "failure_category", category)
            if self.retryable is None:
                object.__setattr__(self, "retryable", False)
        elif self.retryable is None:
            object.__setattr__(self, "retryable", False)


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
    # P2a: cumulative token ceiling, optional task wall deadline, and duplicate guard.
    max_total_tokens: int | None = None
    deadline_monotonic: float | None = None
    deduplicate_calls: bool = False
    # A4: optional per-handler wall timeout in the loop (voids late responses).
    tool_timeout_seconds: float | None = None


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
    # P2a: cumulative tokens consumed across rounds and which ceiling stopped the loop.
    total_tokens: int = 0
    limit_detail: str | None = None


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
            {
                "status": "failed",
                "error": "参数不是合法 JSON；原样重试无效，请按字段格式修正参数后再调用。",
                "retryable": False,
                "failure_category": "invalid_input",
            },
            "repairable",
            "tool_arguments_not_json",
            status="failed",
            retryable=False,
            failure_category="invalid_input",
        )
    except ValidationError as error:
        # Only where and why: the values are the model's own text and may be long.
        field_errors = [
            {
                "field": ".".join(map(str, item["loc"])) or "参数",
                "expected": str(item["type"]),
                "message": redact_tool_error(str(item["msg"])),
            }
            for item in error.errors()[:5]
        ]
        problems = [
            f"{err['field']} ({err['expected']}): {err['message']}"
            for err in field_errors
        ]
        return ToolReply(
            {
                "status": "failed",
                "error": "参数不符合约定；原样重试无效，请修正指定字段后再调用。",
                "problems": problems,
                "field_errors": field_errors,
                "retryable": False,
                "failure_category": "invalid_input",
            },
            "repairable",
            "tool_arguments_invalid",
            status="failed",
            retryable=False,
            failure_category="invalid_input",
        )


def _call_model(
    gateway: ModelGateway,
    messages: list[dict],
    tools: list[dict],
    limits: LoopLimits,
    sleep: Callable[[float], None],
):
    # P1a / S08-F04: transient provider retries belong to the gateway.
    del limits, sleep
    return gateway.chat_with_tools(messages, tools)


READ_RESULT_SPEC = ToolSpec.from_definition(READ_RESULT)
# Re-exported from condenser.py for callers/tests referencing MIN_COMPACT_TOKENS here.
__all_compact_min__ = MIN_COMPACT_TOKENS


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


def _format_existing_refs(refs: dict[str, Any]) -> str:
    parts: list[str] = []
    if "evidence_id" in refs:
        parts.append(str(refs["evidence_id"]))
    elif "evidence_ids" in refs:
        parts.extend(str(item) for item in refs["evidence_ids"])
    if "result_id" in refs:
        parts.append(str(refs["result_id"]))
    elif "result_ids" in refs:
        parts.extend(str(item) for item in refs["result_ids"])
    if "chunk_ids" in refs:
        parts.append("chunk_id=" + ",".join(str(cid) for cid in refs["chunk_ids"]))
    if "fact_ids" in refs:
        parts.append("fact_id=" + ",".join(str(fid) for fid in refs["fact_ids"]))
    if "write_operation_id" in refs:
        parts.append(f"write_operation_id={refs['write_operation_id']}")
    return " / ".join(parts)


def _duplicate_call_reply(
    tool_name: str, existing_refs: dict[str, Any], *, was_empty: bool = False
) -> ToolReply:
    ref_text = _format_existing_refs(existing_refs)
    if was_empty:
        message = f"相同参数的 {tool_name} 已执行过且该条件下无数据，请勿重复相同查询，请更换条件或基于已有信息作答。"
    elif ref_text:
        message = (
            f"相同参数的 {tool_name} 已执行过，结果已在 {ref_text}，"
            "请直接复用已有结果或更换参数。"
        )
    else:
        message = f"相同参数的 {tool_name} 已执行过，请直接复用已有结果或更换参数。"
    payload: dict[str, Any] = {"error": message}
    if existing_refs:
        payload["existing_refs"] = existing_refs
    return ToolReply(payload, "repairable", "tool_call_duplicate")


def _call_handler(
    handler: Handler,
    parsed: BaseModel,
    name: str,
    *,
    timeout_seconds: float | None = None,
    invocation_id: str | None = None,
    fence: InvocationFence | None = None,
) -> ToolReply:
    try:
        if timeout_seconds is not None and invocation_id is not None:
            return run_with_timeout(
                lambda: handler(parsed),
                timeout_seconds=timeout_seconds,
                invocation_id=invocation_id,
                fence=fence,
            )
        return handler(parsed)
    except (ModelBudgetExceeded, ModelCallCancelled, SoftTimeLimitExceeded):
        raise  # N-7: a task stop or the task deadline is never a tool failure
    except ToolCallTimeoutError:
        return ToolReply(
            {
                "status": "failed",
                "error": "工具调用超时。",
                "retryable": False,
                "failure_category": "transient",
            },
            "unavailable",
            "tool_call_timeout",
            status="failed",
            retryable=False,
            failure_category="transient",
        )
    except Exception:
        logger.exception("Tool loop handler failed", extra={"tool": name})
        return ToolReply(
            {
                "status": "failed",
                "error": "工具执行失败。",
                "retryable": False,
                "failure_category": "transient",
            },
            "unavailable",
            "tool_handler_failed",
            status="failed",
            retryable=False,
            failure_category="transient",
        )


def _prepare_reply_payload(reply: ToolReply) -> dict[str, Any]:
    """Ensure explicit status/retryability on empty & failed replies and redact errors."""
    if reply.status == "failed":
        payload = redact_tool_payload(dict(reply.content))
        payload["status"] = "failed"
        payload.setdefault("retryable", bool(reply.retryable))
        if reply.failure_category is not None:
            payload.setdefault("failure_category", reply.failure_category)
        if reply.error_code is not None:
            payload.setdefault("error_code", reply.error_code)
        return payload
    if reply.status == "empty":
        payload = dict(reply.content)
        payload["status"] = "empty"
        payload.setdefault("note", "该条件下无数据，请勿重复相同查询。")
        return payload
    return reply.content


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
    cancel_check: Callable[[], bool] | None = None,
    on_text: Callable[[str], str | None] | None = None,
    fence: InvocationFence | None = None,
) -> LoopResult:
    """Run until a handler finishes, the model stops, or a code-held limit is hit.

    ``on_text`` may answer a reply without tool calls with a request to go on.
    """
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
    deadline = started + limits.max_seconds
    if limits.deadline_monotonic is not None:
        deadline = min(deadline, limits.deadline_monotonic)
    calls = 0
    repairs = 0
    seen_errors: set[tuple[str, str | None, str]] = set()
    seen_calls: dict[tuple[str, str], tuple[dict[str, Any], bool]] = {}
    store = ToolResultStore()
    compacted: set[str] = set()
    tool_names: dict[str, str] = {}
    active_fence = fence if fence is not None else shared_invocation_fence()
    draft: str | None = None  # a text reply whose follow-up has no answer yet

    def stop_with(reason: StopReason, detail: str | None = None) -> LoopResult:
        # A follow-up nobody answered changes nothing: the text was the end.
        result.stop_reason = reason if draft is None else "answered_in_text"
        result.limit_detail = detail if draft is None else None
        result.text = draft
        return result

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
        if cancel_check is not None and cancel_check():
            result.stop_reason = "cancelled"
            return result
        if clock() > deadline:
            return stop_with("limit_reached", "wall_time")
        condensed = condense_messages(
            messages,
            policy=limits.context,
            store=store,
            compacted=compacted,
            tool_names=tool_names,
            on_handle=offer_read_result,
        )
        messages = list(condensed.messages)
        result.max_context_tokens = max(result.max_context_tokens, condensed.tokens)
        result.handles = len(store)
        if not condensed.fits:
            # Never sent: the caller sees why and takes its own fallback.
            logger.warning(
                "Tool loop context over budget",
                extra={"policy": limits.context.version, "tokens": condensed.tokens},
            )
            return stop_with("context_budget")
        if (
            limits.max_total_tokens is not None
            and result.total_tokens + condensed.tokens > limits.max_total_tokens
        ):
            logger.warning(
                "Tool loop cumulative token budget exceeded",
                extra={
                    "total_tokens": result.total_tokens,
                    "next_tokens": condensed.tokens,
                    "max_total_tokens": limits.max_total_tokens,
                },
            )
            return stop_with("token_budget_exceeded", "max_total_tokens")
        result.rounds += 1
        try:
            with model_context_scope(condensed.manifest):
                response = _call_model(gateway, messages, tools, limits, sleep)
        except ToolCallingUnsupportedError:
            logger.info("Gateway does not support tool calling; stopping loop")
            return stop_with("tool_calling_unsupported")
        except ModelBudgetExceeded:
            if draft is None:
                raise
            return stop_with("answered_in_text")
        except (RetryableModelError, PermanentModelError) as error:
            logger.warning(
                "Tool loop model call failed", extra={"error": type(error).__name__}
            )
            return stop_with(
                "model_retryable_error"
                if isinstance(error, RetryableModelError)
                else "model_error"
            )
        draft = None
        assistant_message = response.assistant_message()
        result.total_tokens += condensed.tokens + count_tokens(assistant_message)
        if not response.tool_calls:
            if on_text and response.text and result.rounds < limits.max_rounds:
                request = on_text(response.text)
                if request is not None:
                    draft = response.text
                    messages += [
                        assistant_message,
                        {"role": "user", "content": request},
                    ]
                    continue
            result.stop_reason = "answered_in_text"
            result.text = response.text
            return result
        messages.append(assistant_message)
        parallel_batch = len(response.tool_calls) > 1
        round_errors: set[tuple[str, str | None, str]] = set()

        for index, call in enumerate(response.tool_calls):
            if cancel_check is not None and cancel_check():
                result.stop_reason = "cancelled"
                return result
            if (index > 0 or limits.deadline_monotonic is not None) and (
                clock() > deadline
            ):
                result.limit_detail = "wall_time"
                return result
            calls += 1
            tool_names[call.id] = call.name
            spec = by_name.get(call.name)
            call_key: tuple[str, str] | None = None
            if spec is None:
                reply = ToolReply(
                    {"error": "没有这个工具。", "available": sorted(by_name)},
                    "repairable",
                    "tool_unknown",
                )
            elif calls > limits.max_tool_calls:
                result.limit_detail = "max_tool_calls"
                return result
            elif parallel_batch and spec.side_effect != "read":
                reply = ToolReply(
                    {"error": "写工具每次只能单独调用一个，请分轮提交。"},
                    "repairable",
                    "tool_parallel_write_not_allowed",
                )
            else:
                parsed = _parse_arguments(call, spec)
                if isinstance(parsed, ToolReply):
                    reply = parsed
                else:
                    if limits.deduplicate_calls and call.name != READ_RESULT_SPEC.name:
                        call_key = (
                            call.name,
                            json.dumps(
                                parsed.model_dump(mode="json"),
                                ensure_ascii=False,
                                sort_keys=True,
                            ),
                        )
                    if call_key is not None and call_key in seen_calls:
                        prev_refs, prev_empty = seen_calls[call_key]
                        reply = _duplicate_call_reply(
                            call.name, prev_refs, was_empty=prev_empty
                        )
                    else:
                        with step_deadline_scope(deadline, clock=clock):
                            reply = _call_handler(
                                handlers[call.name],
                                parsed,
                                call.name,
                                timeout_seconds=limits.tool_timeout_seconds,
                                invocation_id=str(uuid4()),
                                fence=active_fence,
                            )
            trace_entry: dict[str, Any] = {
                "tool": call.name,
                "outcome": reply.outcome,
                "status": reply.status,
                "error_code": reply.error_code,
            }
            if reply.status == "failed":
                trace_entry["retryable"] = bool(reply.retryable)
                if reply.failure_category is not None:
                    trace_entry["failure_category"] = reply.failure_category
            result.trace.append(trace_entry)
            shown = _prepare_reply_payload(reply)
            if (
                reply.outcome == "ok"
                and reply.status != "failed"
                and call.name != READ_RESULT_SPEC.name
                and count_tokens(shown) > limits.result_max_tokens
            ):
                shown = store.put(call.name, shown)
                compacted.add(call.id)
                result.handles = len(store)
                offer_read_result()
            if call_key is not None and reply.outcome == "ok":
                refs = {
                    **extract_evidence_refs(reply.content),
                    **extract_evidence_refs(shown),
                }
                seen_calls[call_key] = (refs, reply.status == "empty")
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
    result.limit_detail = "max_rounds"
    return result
