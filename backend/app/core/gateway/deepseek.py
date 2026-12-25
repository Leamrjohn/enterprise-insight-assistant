import json
import time
from collections.abc import Callable
from logging import getLogger
from typing import TypeVar, cast

import httpx
from celery.exceptions import SoftTimeLimitExceeded
from openai import (
    APIConnectionError,
    APITimeoutError,
    AuthenticationError,
    BadRequestError,
    InternalServerError,
    NotFoundError,
    OpenAI,
    PermissionDeniedError,
    RateLimitError,
    UnprocessableEntityError,
)

from app.core.config.model import MAX_LLM_TIMEOUT_SECONDS
from app.core.exceptions import (
    MalformedModelResponseError,
    PermanentModelError,
    RetryableModelError,
)
from app.core.gateway.base import (
    ModelCallRecord,
    ModelGateway,
    ToolCall,
    ToolChatResponse,
    create_completion,
)
from app.core.settings import get_settings
from app.core.tokenizer import count_tokens
from app.core.tracing import traced_model_call
from app.modules.runtime.model_governance import (
    estimate_chat_prompt_tokens,
    fallback_chain_scope,
    frozen_max_output_tokens,
    frozen_timeout_seconds,
    next_fallback_model,
    prompt_provenance,
    record_interrupted_call,
    record_model_call,
    reserve_model_call,
)

_T = TypeVar("_T")


def _is_pre_send_connection_error(exc: BaseException) -> bool:
    """True only when httpx failed before sending the HTTP request."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, (httpx.ConnectError, httpx.ConnectTimeout)):
            return True
        current = current.__cause__ or current.__context__
    return False


def classify_provider_error_code(exc: BaseException) -> str:
    """Classify retryable provider SDK exceptions for billing and diagnostics.

    Only 429 and pre-send httpx connection failures are guaranteed zero-cost;
    read timeouts, mid-stream disconnects, and 5xx may already have billed.
    """
    if isinstance(exc, RateLimitError):
        return "provider_rate_limited"
    if isinstance(exc, (APITimeoutError, APIConnectionError)):
        if _is_pre_send_connection_error(exc):
            return "provider_connection_failed"
        if isinstance(exc, APITimeoutError):
            return "provider_timeout"
        return "provider_connection_interrupted"
    if isinstance(exc, InternalServerError):
        return "provider_server_error"
    return "provider_temporary_error"


def _response_details(response, usage) -> dict:
    """What the provider says beyond tokens: was it cut off, who answered, cache use."""
    details = {
        "finish_reason": getattr(response.choices[0], "finish_reason", None),
        "served_model": getattr(response, "model", None),
        "prompt_cache_hit_tokens": getattr(usage, "prompt_cache_hit_tokens", None),
        "prompt_cache_miss_tokens": getattr(usage, "prompt_cache_miss_tokens", None),
    }
    return {
        key: value for key, value in details.items() if isinstance(value, (str, int))
    }


class DeepSeekGateway(ModelGateway):
    provider_name: str = "deepseek"
    transient_max_retries: int = 1
    retry_backoff_seconds: float = 1.0
    _sleeper: Callable[[float], None] = staticmethod(time.sleep)

    def __init__(
        self,
        model_name: str | None = None,
        *,
        transient_max_retries: int = 1,
        retry_backoff_seconds: float = 1.0,
        sleeper: Callable[[float], None] = time.sleep,
    ):
        settings = get_settings()
        api_key = settings.deepseek_api_key
        if api_key is None or not api_key.get_secret_value():
            raise PermanentModelError(
                "DEEPSEEK_API_KEY environment variable is not configured"
            )
        self.client = OpenAI(
            api_key=api_key.get_secret_value(),
            base_url=settings.deepseek_base_url,
            max_retries=0,
        )
        self.model_name = model_name or settings.llm_model
        self.timeout_seconds = settings.llm_timeout_seconds
        self.temperature = settings.llm_temperature
        self.max_output_tokens = settings.llm_max_output_tokens
        self.transient_max_retries = max(0, int(transient_max_retries))
        self.retry_backoff_seconds = max(0.0, float(retry_backoff_seconds))
        self._sleeper = sleeper
        self.logger = getLogger(__name__)

    def _call_with_transient_retry(
        self,
        call_fn: Callable[[int | None], _T],
        *,
        timeout_override: int | None,
        max_retries: int | None = None,
    ) -> _T:
        """Bounded single backoff retry in the gateway (total <= MAX_LLM_TIMEOUT_SECONDS)."""
        # shortcut: 读超时重试可能重复计费，等 unknown 费用率上升时改为只重试 429 和发送前连接失败。
        started_at = time.monotonic()
        per_call_timeout = frozen_timeout_seconds(self.timeout_seconds)
        total_budget = min(
            MAX_LLM_TIMEOUT_SECONDS,
            int(timeout_override)
            if timeout_override is not None
            else per_call_timeout * 2,
        )
        retries = (
            self.transient_max_retries
            if max_retries is None
            else max(0, int(max_retries))
        )
        for attempt in range(retries + 1):
            remaining = total_budget - (time.monotonic() - started_at)
            effective_override = (
                timeout_override if attempt == 0 else max(1, int(remaining))
            )
            try:
                return call_fn(effective_override)
            except RetryableModelError:
                if attempt >= retries:
                    raise
                backoff = min(
                    self.retry_backoff_seconds, max(0.0, per_call_timeout / 2.0)
                )
                remaining_after = (
                    total_budget - (time.monotonic() - started_at) - backoff
                )
                if remaining_after < 1.0:
                    raise
                if backoff > 0:
                    self._sleeper(backoff)
        raise AssertionError("unreachable")

    def chat(
        self,
        prompt: str,
        system_prompt: str | None = None,
        *,
        json_mode: bool = False,
        timeout_override: int | None = None,
        max_retries: int | None = None,
    ) -> str:
        with fallback_chain_scope(self.model_name):
            # Without tools _chat_once returns the text.
            return cast(
                str,
                self._call_with_transient_retry(
                    lambda override: self._chat_once(
                        prompt,
                        system_prompt,
                        json_mode=json_mode,
                        timeout_override=override,
                    ),
                    timeout_override=timeout_override,
                    max_retries=max_retries,
                ),
            )

    def chat_with_tools(
        self,
        messages: list[dict],
        tools: list[dict],
        *,
        tool_choice: str | dict = "auto",
        timeout_override: int | None = None,
    ) -> ToolChatResponse:
        # The whole request is the "prompt" for the ledger's estimate and hash.
        prompt = json.dumps({"messages": messages, "tools": tools}, ensure_ascii=False)
        with fallback_chain_scope(self.model_name):
            # With tools _chat_once returns the structured response.
            return cast(
                ToolChatResponse,
                self._call_with_transient_retry(
                    lambda override: self._chat_once(
                        prompt,
                        messages=messages,
                        tools=tools,
                        tool_choice=tool_choice,
                        timeout_override=override,
                    ),
                    timeout_override=timeout_override,
                ),
            )

    def _extra_body(self, *, json_mode: bool, has_tools: bool) -> dict | None:
        if json_mode or has_tools:
            # Structured internal contracts need parsed content, not a
            # reasoning trace. DeepSeek documents this request option for
            # turning off thinking mode.
            return {"thinking": {"type": "disabled"}}
        return None

    def _extract_response_details(self, response, usage) -> dict:
        return _response_details(response, usage)

    @traced_model_call("deepseek")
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

    def _resolve_timeout_seconds(self, timeout_override: int | None) -> int:
        timeout_seconds = frozen_timeout_seconds(self.timeout_seconds)
        if timeout_override is not None:
            timeout_seconds = max(1, min(timeout_seconds, int(timeout_override)))
        return timeout_seconds

    def _chat_once_impl(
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
        create_at = time.perf_counter()
        max_output_tokens = frozen_max_output_tokens(self.max_output_tokens)
        timeout_seconds = self._resolve_timeout_seconds(timeout_override)
        provenance = prompt_provenance(
            prompt,
            system_prompt,
            json_mode=json_mode,
            timeout_seconds=timeout_seconds,
            temperature=self.temperature,
            max_output_tokens=max_output_tokens,
        )
        governance_scope = reserve_model_call(
            provider=self.provider_name,
            model_name=self.model_name,
            estimated_prompt_tokens=estimate_chat_prompt_tokens(
                self.count_tokens, prompt, system_prompt
            ),
            reserved_completion_tokens=max_output_tokens,
            pricing_parameters=provenance["model_parameters"],
            request_parts={
                "prompt": prompt,
                "system_prompt": system_prompt,
                "messages": messages,
                "tools": tools,
            },
            request_identity=[provenance["prompt_hash"], tool_choice],
        )
        if governance_scope is not None and governance_scope.reused_output is not None:
            return governance_scope.reused_output
        try:
            if messages is None:
                request_messages = []
                if system_prompt is not None:
                    request_messages.append(
                        {"role": "system", "content": system_prompt}
                    )
                request_messages.append({"role": "user", "content": prompt})
            else:
                request_messages = messages
            request_kwargs = {
                "model": self.model_name,
                "messages": request_messages,
                "timeout": timeout_seconds,
                "temperature": self.temperature,
                "max_tokens": max_output_tokens,
            }
            if json_mode:
                request_kwargs["response_format"] = {"type": "json_object"}
            if tools is not None:
                request_kwargs["tools"] = tools
                request_kwargs["tool_choice"] = tool_choice
            extra_body = self._extra_body(
                json_mode=json_mode, has_tools=tools is not None
            )
            if extra_body is not None:
                request_kwargs["extra_body"] = extra_body
            response = create_completion(self.client, **request_kwargs)

            try:
                result = response.choices[0].message.content
                usage = response.usage
                tool_calls = (
                    tuple(
                        ToolCall(
                            id=call.id,
                            name=call.function.name,
                            arguments=call.function.arguments,
                        )
                        for call in (response.choices[0].message.tool_calls or [])
                    )
                    if tools is not None
                    else ()
                )
            except (AttributeError, IndexError, TypeError) as exc:
                raise MalformedModelResponseError(
                    "Model returned a malformed response"
                ) from exc
            if result is None or not result.strip():
                if json_mode or (tools is not None and not tool_calls):
                    raise RetryableModelError("Model returned an empty JSON response")
                result = ""
            if usage is not None:
                prompt_tokens = usage.prompt_tokens
                completion_tokens = usage.completion_tokens
            else:
                prompt_tokens = 0
                completion_tokens = 0

            duration_ms = (time.perf_counter() - create_at) * 1000
            record = ModelCallRecord(
                model_name=self.model_name,
                prompt=prompt,
                response=result,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                cost=None,
                duration_ms=round(duration_ms, 2),
            )
            self.logger.info(
                "Model call completed",
                extra={
                    "model": record.model_name,
                    "prompt_tokens": record.prompt_tokens,
                    "completion_tokens": record.completion_tokens,
                    "duration_ms": record.duration_ms,
                    "cost_status": "settled_by_ledger",
                },
            )
            response_details = self._extract_response_details(response, usage)
            if response_details.get("finish_reason") == "length":
                self.logger.warning(
                    "Model output reached the output token limit",
                    extra={
                        "model": record.model_name,
                        "completion_tokens": record.completion_tokens,
                    },
                )
            output = (
                ToolChatResponse(text=result or None, tool_calls=tool_calls)
                if tools is not None
                else result
            )
            record_model_call(
                governance_scope,
                provider=self.provider_name,
                model_name=self.model_name,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                duration_ms=duration_ms,
                result_category="success",
                resource_usage=response_details,
                output=output,
                **provenance,
            )
            return output
        except (
            APIConnectionError,
            APITimeoutError,
            RateLimitError,
            InternalServerError,
        ) as exc:
            # 保留原有失败日志记录代码
            self._log_failure(prompt=prompt, create_at=create_at, exc=exc)
            record_model_call(
                governance_scope,
                provider=self.provider_name,
                model_name=self.model_name,
                duration_ms=(time.perf_counter() - create_at) * 1000,
                result_category="retryable_error",
                error_code=classify_provider_error_code(exc),
                **provenance,
            )
            fallback_model = next_fallback_model(self.model_name)
            if fallback_model is not None:
                failed_model = self.model_name
                self.model_name = fallback_model
                try:
                    return self._chat_once(
                        prompt,
                        system_prompt,
                        json_mode=json_mode,
                        messages=messages,
                        tools=tools,
                        tool_choice=tool_choice,
                        timeout_override=timeout_override,
                    )
                finally:
                    self.model_name = failed_model
            raise RetryableModelError(
                "Model service is temporarily unavailable"
            ) from exc

        except (
            AuthenticationError,
            PermissionDeniedError,
            BadRequestError,
            NotFoundError,
            UnprocessableEntityError,
        ) as exc:
            # 保留原有失败日志记录代码
            self._log_failure(prompt=prompt, create_at=create_at, exc=exc)
            record_model_call(
                governance_scope,
                provider=self.provider_name,
                model_name=self.model_name,
                duration_ms=(time.perf_counter() - create_at) * 1000,
                result_category="permanent_error",
                error_code="provider_request_invalid",
                **provenance,
            )
            raise PermanentModelError("Model request configuration is invalid") from exc

        except RetryableModelError as exc:
            # An empty JSON response is a retryable provider-output failure,
            # not an unexpected local exception.  Preserve the reserved prompt
            # estimate in the ledger and let the caller apply its bounded retry.
            self._log_failure(prompt=prompt, create_at=create_at, exc=exc)
            record_model_call(
                governance_scope,
                provider=self.provider_name,
                model_name=self.model_name,
                duration_ms=(time.perf_counter() - create_at) * 1000,
                result_category="retryable_error",
                error_code=(
                    "provider_malformed_response"
                    if isinstance(exc, MalformedModelResponseError)
                    else "provider_empty_json_response"
                ),
                **provenance,
            )
            raise

        except SoftTimeLimitExceeded:
            record_interrupted_call(
                governance_scope,
                provider=self.provider_name,
                model_name=self.model_name,
                duration_ms=(time.perf_counter() - create_at) * 1000,
                **provenance,
            )
            raise

        except Exception as exc:
            self._log_failure(prompt=prompt, create_at=create_at, exc=exc)
            record_model_call(
                governance_scope,
                provider=self.provider_name,
                model_name=self.model_name,
                duration_ms=(time.perf_counter() - create_at) * 1000,
                result_category="unexpected_error",
                error_code="provider_unexpected_error",
                **provenance,
            )
            raise

    def count_tokens(self, text: str) -> int:
        return count_tokens(text, model_name=self.model_name)

    def _log_failure(
        self,
        *,
        prompt: str,
        create_at: float,
        exc: Exception,
    ) -> None:
        duration_ms = (time.perf_counter() - create_at) * 1000
        record = ModelCallRecord(
            model_name=self.model_name,
            prompt=prompt,
            response=None,
            success=False,
            error_message=str(exc),
            duration_ms=round(duration_ms, 2),
        )
        self.logger.error(
            "Model call failed (%s)",
            type(exc).__name__,
            extra={
                "model": record.model_name,
                "error": record.error_message,
                "duration_ms": record.duration_ms,
                "error_type": type(exc).__name__,
            },
        )
