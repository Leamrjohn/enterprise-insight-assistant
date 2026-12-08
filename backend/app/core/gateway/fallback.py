"""Cross-provider fallback gateway bounded by the execution-lease timeout.

shortcut: P1 上线 LiteLLM Proxy 后删除，改由网关统一管理降级链。
"""

import inspect
import time
from logging import getLogger

from openai import APITimeoutError

from app.core.config.model import MAX_LLM_TIMEOUT_SECONDS
from app.core.exceptions import RetryableModelError
from app.core.gateway.base import ModelGateway, ToolChatResponse


def _supports_timeout_override(method: object) -> bool:
    if not callable(method):
        return False
    try:
        return "timeout_override" in inspect.signature(method).parameters
    except (TypeError, ValueError):
        return False


def _is_timeout_failure(exc: BaseException) -> bool:
    """Timeout already spent the primary budget; only fast failures fall back."""
    return isinstance(exc.__cause__, (APITimeoutError, TimeoutError))


class FallbackModelGateway(ModelGateway):
    """Wrap a primary gateway with a secondary fallback on transient failures.

    Total wall-clock time across primary + fallback stays capped at
    ``max_total_timeout_seconds`` (default: ``MAX_LLM_TIMEOUT_SECONDS`` = 60s)
    so a fallback attempt cannot outlive the Worker execution lease.
    """

    def __init__(
        self,
        *,
        primary: ModelGateway,
        fallback: ModelGateway,
        max_total_timeout_seconds: int = MAX_LLM_TIMEOUT_SECONDS,
    ) -> None:
        self.primary = primary
        self.fallback = fallback
        self.max_total_timeout_seconds = max(1, int(max_total_timeout_seconds))
        self.logger = getLogger(__name__)

    def _remaining_timeout_seconds(self, started_at: float) -> int | None:
        remaining = self.max_total_timeout_seconds - (time.monotonic() - started_at)
        if remaining < 1.0:
            return None
        return int(remaining)

    def chat(
        self,
        prompt: str,
        system_prompt: str | None = None,
        *,
        json_mode: bool = False,
    ) -> str:
        started_at = time.monotonic()
        try:
            return self.primary.chat(
                prompt, system_prompt=system_prompt, json_mode=json_mode
            )
        except RetryableModelError as exc:
            if _is_timeout_failure(exc):
                self.logger.warning(
                    "Primary gateway timed out; skipping fallback to preserve "
                    "execution-lease margin",
                    extra={
                        "primary": type(self.primary).__name__,
                        "fallback": type(self.fallback).__name__,
                        "cause_type": type(exc.__cause__).__name__,
                    },
                )
                raise
            remaining = self._remaining_timeout_seconds(started_at)
            if remaining is None:
                self.logger.warning(
                    "Primary gateway failed transiently and no timeout budget remains "
                    "for fallback",
                    extra={
                        "primary": type(self.primary).__name__,
                        "fallback": type(self.fallback).__name__,
                    },
                )
                raise
            self.logger.warning(
                "Primary gateway failed transiently; switching to fallback gateway",
                extra={
                    "primary": type(self.primary).__name__,
                    "fallback": type(self.fallback).__name__,
                    "fallback_timeout_seconds": remaining,
                    "error_type": type(exc).__name__,
                },
            )
            if _supports_timeout_override(self.fallback.chat):
                return self.fallback.chat(
                    prompt,
                    system_prompt=system_prompt,
                    json_mode=json_mode,
                    timeout_override=remaining,  # type: ignore[call-arg]
                )
            return self.fallback.chat(
                prompt, system_prompt=system_prompt, json_mode=json_mode
            )

    def chat_with_tools(
        self,
        messages: list[dict],
        tools: list[dict],
        *,
        tool_choice: str | dict = "auto",
    ) -> ToolChatResponse:
        started_at = time.monotonic()
        try:
            return self.primary.chat_with_tools(
                messages, tools, tool_choice=tool_choice
            )
        except RetryableModelError as exc:
            if _is_timeout_failure(exc):
                self.logger.warning(
                    "Primary gateway timed out; skipping fallback to preserve "
                    "execution-lease margin",
                    extra={
                        "primary": type(self.primary).__name__,
                        "fallback": type(self.fallback).__name__,
                        "cause_type": type(exc.__cause__).__name__,
                    },
                )
                raise
            remaining = self._remaining_timeout_seconds(started_at)
            if remaining is None:
                self.logger.warning(
                    "Primary tool-calling gateway failed transiently and no timeout "
                    "budget remains for fallback",
                    extra={
                        "primary": type(self.primary).__name__,
                        "fallback": type(self.fallback).__name__,
                    },
                )
                raise
            self.logger.warning(
                "Primary tool-calling gateway failed transiently; switching to "
                "fallback gateway",
                extra={
                    "primary": type(self.primary).__name__,
                    "fallback": type(self.fallback).__name__,
                    "fallback_timeout_seconds": remaining,
                    "error_type": type(exc).__name__,
                },
            )
            if _supports_timeout_override(self.fallback.chat_with_tools):
                return self.fallback.chat_with_tools(
                    messages,
                    tools,
                    tool_choice=tool_choice,
                    timeout_override=remaining,  # type: ignore[call-arg]
                )
            return self.fallback.chat_with_tools(
                messages, tools, tool_choice=tool_choice
            )

    def count_tokens(self, text: str) -> int:
        return self.primary.count_tokens(text)
