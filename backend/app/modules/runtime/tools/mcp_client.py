"""M1: call one tool on the agent-tools service with a signed runtime context.

Every way the service can fail to answer becomes mcp_transport_unavailable
within the timeout, so the breaker and the loop see one clear infra_error.
"""

import asyncio
import json
from dataclasses import asdict, dataclass
from typing import Any

from app.core.redaction import redact_tool_error
from app.modules.runtime.tool_guard import InvocationFence, shared_invocation_fence
from app.modules.runtime.tools.context import RuntimeContext, sign
from app.modules.runtime.tools.wire import decode
from celery.exceptions import SoftTimeLimitExceeded
from mcp import Client
from mcp.server import MCPServer
from mcp_types import TextContent


@dataclass(frozen=True)
class ServiceReply:
    """What the service answered; each tool adapter turns it into its own output."""

    success: bool
    data: Any = None
    error_code: str | None = None
    # M3: what a SQL repair needs; the tool already kept other companies out of it.
    error: str | None = None
    repairable: bool = False
    model_feedback: str | None = None
    retry_after_seconds: float | None = None


_UNAVAILABLE = ServiceReply(success=False, error_code="mcp_transport_unavailable")
_MALFORMED = ServiceReply(success=False, error_code="mcp_response_malformed")
_TIMEOUT = ServiceReply(
    success=False,
    error_code="tool_call_timeout",
    error="工具调用超时。",
    repairable=False,
)


def _parse_retry_after(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        return float(value)
    if isinstance(value, str):
        try:
            parsed = float(value.strip())
            if parsed > 0:
                return parsed
        except ValueError:
            return None
    return None


def call_tool(
    server: str | MCPServer,
    name: str,
    arguments: dict[str, Any],
    context: RuntimeContext,
    *,
    key: bytes,
    timeout_seconds: float,
    fence: InvocationFence | None = None,
    invocation_id: str | None = None,
) -> ServiceReply:
    """server is the service URL, or an in-process MCPServer in tests."""
    active_fence = fence if fence is not None else shared_invocation_fence()
    logical_id = getattr(context, "logical_call_id", None) or "no-context"
    call_id = invocation_id or f"{logical_id}:{name}"
    state = {"connected": False}
    try:
        reply = asyncio.run(
            asyncio.wait_for(
                _call(
                    server,
                    name,
                    arguments,
                    context,
                    key,
                    timeout_seconds,
                    active_fence,
                    call_id,
                    state,
                ),
                timeout=timeout_seconds,
            )
        )
        accepted = active_fence.accept_or_discard(call_id, reply)
        return accepted if accepted is not None else _TIMEOUT
    except SoftTimeLimitExceeded:
        active_fence.mark_void(call_id, reason="soft_time_limit")
        raise  # the task's time is up: no outage to back off and retry
    except TimeoutError:
        if state["connected"]:
            active_fence.mark_void(call_id, reason="timeout")
            return _TIMEOUT
        return _UNAVAILABLE
    except Exception as error:
        # The client's task groups wrap what is raised inside them.
        subgroup = getattr(error, "subgroup", None)
        if subgroup is not None and subgroup(SoftTimeLimitExceeded):
            active_fence.mark_void(call_id, reason="soft_time_limit")
            raise SoftTimeLimitExceeded() from error
        if isinstance(error, asyncio.TimeoutError) or (
            subgroup is not None and subgroup(TimeoutError)
        ):
            if state["connected"]:
                active_fence.mark_void(call_id, reason="timeout")
                return _TIMEOUT
            return _UNAVAILABLE
        return _UNAVAILABLE


async def _call(
    server: str | MCPServer,
    name: str,
    arguments: dict[str, Any],
    context: RuntimeContext,
    key: bytes,
    timeout_seconds: float,
    fence: InvocationFence,
    invocation_id: str,
    state: dict[str, bool],
) -> ServiceReply:
    async with Client(
        server, raise_exceptions=False, read_timeout_seconds=timeout_seconds
    ) as client:
        state["connected"] = True
        result = await client.call_tool(
            name,
            {
                "arguments": arguments,
                "context": asdict(context),
                "signature": sign(context, key),
            },
        )
    if fence.is_void(invocation_id):
        fence.accept_or_discard(invocation_id, result)
        return _TIMEOUT
    if result.is_error or len(result.content) != 1:
        return _UNAVAILABLE
    content = result.content[0]
    if not isinstance(content, TextContent):
        return _MALFORMED
    try:
        payload = json.loads(content.text)
    except json.JSONDecodeError:
        return _MALFORMED
    if not isinstance(payload, dict) or not isinstance(payload.get("success"), bool):
        return _MALFORMED
    if payload["success"]:
        try:
            return ServiceReply(success=True, data=decode(payload.get("data")))
        except (KeyError, TypeError, ValueError):
            return _MALFORMED
    code = payload.get("error_code")
    error = payload.get("error")
    feedback = payload.get("model_feedback")
    if (
        not isinstance(code, str)
        or not isinstance(error, str | None)
        or not isinstance(feedback, str | None)
    ):
        return _MALFORMED
    return ServiceReply(
        success=False,
        error_code=code,
        error=redact_tool_error(error) if error is not None else None,
        repairable=payload.get("repairable") is True,
        model_feedback=(redact_tool_error(feedback) if feedback is not None else None),
        retry_after_seconds=_parse_retry_after(
            payload.get("retry_after_seconds", payload.get("retry_after"))
        ),
    )
