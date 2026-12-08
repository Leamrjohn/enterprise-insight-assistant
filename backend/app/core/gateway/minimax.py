"""MiniMax OpenAI-compatible gateway (supports direct use and fallback)."""

import time
from collections.abc import Callable
from logging import getLogger
from typing import Any

from openai import OpenAI

from app.core.exceptions import PermanentModelError
from app.core.gateway.base import ToolChatResponse
from app.core.gateway.deepseek import DeepSeekGateway
from app.core.settings import get_settings
from app.core.tracing import traced_model_call


def _clamped_temperature(temperature: float) -> float:
    """MiniMax rejects temperature <= 0; clamp safely into (0, 1]."""
    return max(0.01, min(float(temperature), 1.0))


class MiniMaxGateway(DeepSeekGateway):
    """MiniMax gateway via OpenAI-compatible Chat Completions API.

    Reuses ``DeepSeekGateway``'s ledger, error taxonomy, and tool-calling flow
    without introducing a new ``app.core -> app.modules`` import boundary.
    """

    provider_name: str = "minimax"

    def __init__(
        self,
        model_name: str | None = None,
        *,
        transient_max_retries: int = 1,
        retry_backoff_seconds: float = 1.0,
        sleeper: Callable[[float], None] = time.sleep,
    ):
        settings = get_settings()
        api_key = settings.minimax_api_key
        if api_key is None or not api_key.get_secret_value():
            raise PermanentModelError(
                "MINIMAX_API_KEY environment variable is not configured"
            )
        self.client = OpenAI(
            api_key=api_key.get_secret_value(),
            base_url=settings.minimax_base_url,
            max_retries=0,
        )
        self.model_name = model_name or settings.minimax_model
        self.timeout_seconds = settings.llm_timeout_seconds
        self.temperature = _clamped_temperature(settings.llm_temperature)
        self.max_output_tokens = settings.llm_max_output_tokens
        self.reasoning_effort = settings.minimax_reasoning_effort
        self.transient_max_retries = max(0, int(transient_max_retries))
        self.retry_backoff_seconds = max(0.0, float(retry_backoff_seconds))
        self._sleeper = sleeper
        self.logger = getLogger(__name__)

    def _extra_body(self, *, json_mode: bool, has_tools: bool) -> dict | None:
        # Keep reasoning out of message.content so JSON contracts and tool
        # responses stay clean while bounding thinking latency/tokens.
        return {
            "reasoning_split": True,
            "reasoning_effort": self.reasoning_effort,
        }

    def _extract_response_details(self, response: Any, usage: Any) -> dict:
        prompt_details = getattr(usage, "prompt_tokens_details", None)
        cached_tokens = getattr(prompt_details, "cached_tokens", None)
        if cached_tokens is None:
            cached_tokens = getattr(usage, "prompt_cache_hit_tokens", None)
        details = {
            "finish_reason": getattr(response.choices[0], "finish_reason", None),
            "served_model": getattr(response, "model", None),
            "prompt_cache_hit_tokens": cached_tokens,
        }
        return {
            key: value
            for key, value in details.items()
            if isinstance(value, (str, int))
        }

    @traced_model_call("minimax")
    def _chat_once(
        self,
        prompt: str,
        system_prompt: str | None = None,
        *,
        json_mode: bool = False,
        messages: list[dict] | None = None,
        tools: list[dict] | None = None,
        tool_choice: str | dict = "auto",
        timeout_override: int | None = None,
    ) -> str | ToolChatResponse:
        return self._chat_once_impl(
            prompt,
            system_prompt,
            json_mode=json_mode,
            messages=messages,
            tools=tools,
            tool_choice=tool_choice,
            timeout_override=timeout_override,
        )
