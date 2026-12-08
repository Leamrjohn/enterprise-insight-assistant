"""Stateless LiteLLM Proxy gateway (OpenAI-compatible client, no litellm SDK)."""

import time
from collections.abc import Callable
from logging import getLogger

from openai import OpenAI

from app.core.config.model import MAX_LLM_TIMEOUT_SECONDS
from app.core.exceptions import PermanentModelError
from app.core.gateway.base import ToolChatResponse
from app.core.gateway.deepseek import DeepSeekGateway
from app.core.settings import get_settings
from app.core.tracing import traced_model_call


class LiteLLMGateway(DeepSeekGateway):
    """Call a stateless LiteLLM Proxy over the OpenAI-compatible API.

    LiteLLM Proxy owns the model group, fallback chain, cooldown circuit
    breaker, and single retry; this client defaults to ``transient_max_retries=0``
    to avoid stacking retries on top of the proxy, while ``model_governance``
    settles actual billing from ``response.model`` against the frozen price table.
    """

    provider_name: str = "litellm"
    transient_max_retries: int = 0

    def __init__(
        self,
        model_name: str | None = None,
        *,
        transient_max_retries: int = 0,
        retry_backoff_seconds: float = 0.0,
        sleeper: Callable[[float], None] = time.sleep,
    ):
        settings = get_settings()
        api_key = settings.litellm_api_key
        if api_key is None or not api_key.get_secret_value():
            raise PermanentModelError(
                "LITELLM_API_KEY environment variable is not configured"
            )
        self.client = OpenAI(
            api_key=api_key.get_secret_value(),
            base_url=settings.litellm_base_url,
            max_retries=0,
        )
        self.model_name = model_name or settings.litellm_model_group
        # Client timeout covers the proxy's full primary+retry+fallback chain
        # (<= 56s in ops/litellm/config.yaml) without exceeding the 60s lease cap.
        self.timeout_seconds = MAX_LLM_TIMEOUT_SECONDS
        self.temperature = settings.llm_temperature
        self.max_output_tokens = settings.llm_max_output_tokens
        self.transient_max_retries = max(0, int(transient_max_retries))
        self.retry_backoff_seconds = max(0.0, float(retry_backoff_seconds))
        self._sleeper = sleeper
        self.logger = getLogger(__name__)

    def _resolve_timeout_seconds(self, timeout_override: int | None) -> int:
        if timeout_override is not None:
            return max(1, min(MAX_LLM_TIMEOUT_SECONDS, int(timeout_override)))
        return MAX_LLM_TIMEOUT_SECONDS

    def _extra_body(self, *, json_mode: bool, has_tools: bool) -> dict | None:
        # Provider-specific request options (e.g. MiniMax reasoning_split) live
        # in ops/litellm/config.yaml so a single group alias stays portable.
        del json_mode, has_tools
        return None

    @traced_model_call("litellm")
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
