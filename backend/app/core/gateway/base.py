"""Model Gateway - AI 模型调用网关

职责：
1. 统一模型调用接口（业务代码不直接依赖具体模型 SDK）
2. 记录 Token 使用和成本
3. 统一超时、重试和错误处理
4. 控制发送给模型的数据（脱敏、权限检查）
"""

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from celery.exceptions import SoftTimeLimitExceeded
from openai import APIConnectionError, OpenAI

from app.core.exceptions import PermanentModelError
from app.core.redaction import redact_outbound_secrets_with_count

_logger = logging.getLogger(__name__)


def _redact_content(content: Any) -> tuple[Any, int]:
    if isinstance(content, str):
        return redact_outbound_secrets_with_count(content)
    if not isinstance(content, list):
        return content, 0
    total = 0
    new_parts: list[Any] | None = None
    for index, part in enumerate(content):
        if (
            isinstance(part, dict)
            and part.get("type") == "text"
            and isinstance(part.get("text"), str)
        ):
            masked_text, n = redact_outbound_secrets_with_count(part["text"])
            if n:
                if new_parts is None:
                    new_parts = list(content)
                new_parts[index] = {**part, "text": masked_text}
                total += n
    return (new_parts if new_parts is not None else content), total


def _redact_tool_calls(tool_calls: Any) -> tuple[Any, int]:
    if not isinstance(tool_calls, list):
        return tool_calls, 0
    total = 0
    new_calls: list[Any] | None = None
    for index, call in enumerate(tool_calls):
        if not isinstance(call, dict):
            continue
        func = call.get("function")
        if isinstance(func, dict) and isinstance(func.get("arguments"), str):
            masked_args, n = redact_outbound_secrets_with_count(func["arguments"])
            if n:
                if new_calls is None:
                    new_calls = list(tool_calls)
                new_calls[index] = {
                    **call,
                    "function": {**func, "arguments": masked_args},
                }
                total += n
    return (new_calls if new_calls is not None else tool_calls), total


def _redact_messages(messages: list[Any]) -> tuple[list[Any], int]:
    total = 0
    new_messages: list[Any] | None = None
    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            continue
        new_content, n_content = _redact_content(message.get("content"))
        new_calls, n_calls = _redact_tool_calls(message.get("tool_calls"))
        if n_content or n_calls:
            if new_messages is None:
                new_messages = list(messages)
            copied = dict(message)
            if n_content:
                copied["content"] = new_content
            if n_calls:
                copied["tool_calls"] = new_calls
            new_messages[index] = copied
            total += n_content + n_calls
    return (new_messages if new_messages is not None else messages), total


def create_completion(client: OpenAI, **request: Any) -> Any:
    """W0-4: the SDK reports whatever interrupts a request, the task's time limit
    included, as a connection error; give the limit back instead of retrying."""
    messages = request.get("messages")
    if isinstance(messages, list):
        redacted_messages, redacted_count = _redact_messages(messages)
        if redacted_count:
            request = {**request, "messages": redacted_messages}
            _logger.info(
                "Redacted %d outbound secret(s) from model request",
                redacted_count,
            )
    try:
        return client.chat.completions.create(**request)
    except APIConnectionError as error:
        if isinstance(error.__cause__, SoftTimeLimitExceeded):
            raise error.__cause__ from None
        raise


def _valid_non_negative_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def extract_response_details(response: Any, usage: Any) -> dict[str, str | int]:
    """Safely extract served_model, finish_reason, and cache token counts.

    Only non-empty strings and non-bool non-negative ints are kept; missing
    fields are omitted rather than stored as None or coerced to 0, and
    prompt_cache_miss_tokens is never inferred by subtraction.
    """
    choices = getattr(response, "choices", None)
    try:
        choice = choices[0] if choices else None
    except (IndexError, KeyError, TypeError):
        choice = None
    raw_finish_reason = (
        getattr(choice, "finish_reason", None) if choice is not None else None
    )
    raw_served_model = getattr(response, "model", None)

    raw_cache_hit = (
        getattr(usage, "prompt_cache_hit_tokens", None) if usage is not None else None
    )
    if raw_cache_hit is None and usage is not None:
        prompt_details = getattr(usage, "prompt_tokens_details", None)
        raw_cache_hit = (
            getattr(prompt_details, "cached_tokens", None)
            if prompt_details is not None
            else None
        )
    raw_cache_miss = (
        getattr(usage, "prompt_cache_miss_tokens", None) if usage is not None else None
    )

    details: dict[str, str | int] = {}
    for key, value in (
        ("finish_reason", raw_finish_reason),
        ("served_model", raw_served_model),
    ):
        if isinstance(value, str):
            stripped = value.strip()
            if stripped:
                details[key] = stripped
    for key, value in (
        ("prompt_cache_hit_tokens", raw_cache_hit),
        ("prompt_cache_miss_tokens", raw_cache_miss),
    ):
        valid = _valid_non_negative_int(value)
        if valid is not None:
            details[key] = valid
    return details


@dataclass
class ModelCallRecord:
    """一次模型调用的完整记录"""

    model_name: str
    prompt: str
    response: str | None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost: float | None = None
    success: bool = True
    error_message: str | None = None
    duration_ms: float = 0.0
    timestamp: datetime = field(default_factory=datetime.now)


@dataclass(frozen=True)
class ToolCall:
    """模型想调用的一个工具；arguments 是模型写的原始 JSON 文本，尚未校验。"""

    id: str
    name: str
    arguments: str


@dataclass(frozen=True)
class ToolChatResponse:
    """一轮工具对话的回复：要么有工具调用，要么是模型的文字回答。"""

    text: str | None
    tool_calls: tuple[ToolCall, ...] = ()

    def assistant_message(self) -> dict:
        """这轮回复放回对话历史时的格式，下一轮模型靠它对应工具结果。"""
        message: dict = {"role": "assistant", "content": self.text or ""}
        if self.tool_calls:
            message["tool_calls"] = [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {"name": call.name, "arguments": call.arguments},
                }
                for call in self.tool_calls
            ]
        return message


class ToolCallingUnsupportedError(PermanentModelError):
    """当前网关没有实现原生工具调用。"""


class ModelGateway(ABC):
    """模型网关抽象类 - 所有模型提供者都要实现这个接口"""

    @abstractmethod
    def chat(
        self,
        prompt: str,
        system_prompt: str | None = None,
        *,
        json_mode: bool = False,
    ) -> str:
        """发送对话请求；json_mode 要求模型返回一个 JSON 对象。"""
        ...

    def chat_with_tools(
        self,
        messages: list[dict],
        tools: list[dict],
        *,
        tool_choice: str | dict = "auto",
    ) -> ToolChatResponse:
        """原生工具调用；没有实现的网关明确拒绝，由调用方退回固定路线。"""
        raise ToolCallingUnsupportedError(
            f"{type(self).__name__} does not support tool calling"
        )

    @abstractmethod
    def count_tokens(self, text: str) -> int:
        """计算一段文本的 Token 数量"""
        ...
