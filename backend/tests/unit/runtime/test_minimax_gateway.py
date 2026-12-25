"""Offline unit tests for MiniMaxGateway, FallbackModelGateway, and factory wiring."""

import json
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from app.core.config.catalog import EXAMPLE_VALUES
from app.core.exceptions import PermanentModelError, RetryableModelError
from app.core.gateway.base import ModelGateway, ToolCall, ToolChatResponse
from app.core.gateway.deepseek import DeepSeekGateway
from app.core.gateway.factory import get_model_gateway
from app.core.gateway.fallback import FallbackModelGateway
from app.core.gateway.local import LocalModelGateway
from app.core.gateway.minimax import MiniMaxGateway
from app.core.settings import get_settings
from app.modules.runtime.model_governance import _price_for_call, model_call_scope
from app.modules.workflow.audit.model_call import ModelCallRecord
from httpx import Request, Response
from openai import APITimeoutError, AuthenticationError, RateLimitError


class _StubGateway(ModelGateway):
    def __init__(
        self,
        *,
        chat_result: str | Exception = "ok",
        tool_result: ToolChatResponse | Exception | None = None,
    ) -> None:
        self.chat_result = chat_result
        self.tool_result = tool_result or ToolChatResponse(text="tool-ok")
        self.chat_calls: list[dict] = []
        self.tool_calls: list[dict] = []

    def chat(
        self,
        prompt: str,
        system_prompt: str | None = None,
        *,
        json_mode: bool = False,
        timeout_override: int | None = None,
    ) -> str:
        self.chat_calls.append(
            {
                "prompt": prompt,
                "system_prompt": system_prompt,
                "json_mode": json_mode,
                "timeout_override": timeout_override,
            }
        )
        if isinstance(self.chat_result, Exception):
            raise self.chat_result
        return self.chat_result

    def chat_with_tools(
        self,
        messages: list[dict],
        tools: list[dict],
        *,
        tool_choice: str | dict = "auto",
        timeout_override: int | None = None,
    ) -> ToolChatResponse:
        self.tool_calls.append(
            {
                "messages": messages,
                "tools": tools,
                "tool_choice": tool_choice,
                "timeout_override": timeout_override,
            }
        )
        if isinstance(self.tool_result, Exception):
            raise self.tool_result
        return self.tool_result

    def count_tokens(self, text: str) -> int:
        return len(text)


def test_minimax_gateway_requires_api_key(monkeypatch):
    monkeypatch.setenv("MINIMAX_API_KEY", "")  # unset would fall back to backend/.env
    get_settings.cache_clear()
    try:
        with pytest.raises(PermanentModelError, match="MINIMAX_API_KEY"):
            MiniMaxGateway()
    finally:
        get_settings.cache_clear()


def test_minimax_gateway_sends_reasoning_split_clamps_temperature_and_records_usage(
    monkeypatch,
):
    monkeypatch.setenv("MINIMAX_API_KEY", "test-minimax-key")
    monkeypatch.setenv("MINIMAX_MODEL", "MiniMax-M3.1-Flash")
    monkeypatch.setenv("MINIMAX_REASONING_EFFORT", "low")
    monkeypatch.setenv("LLM_TIMEOUT_SECONDS", "25")
    monkeypatch.setenv("LLM_TEMPERATURE", "0.0")
    monkeypatch.setenv("LLM_MAX_OUTPUT_TOKENS", "128")

    get_settings.cache_clear()
    try:
        gateway = MiniMaxGateway()
        recorded: dict = {}
        monkeypatch.setattr(
            "app.core.gateway.deepseek.record_model_call",
            lambda _scope, **kwargs: recorded.update(kwargs),
        )
        response = SimpleNamespace(
            model="MiniMax-M3.1-Flash",
            choices=[
                SimpleNamespace(
                    finish_reason="stop",
                    message=SimpleNamespace(content='{"ok": true}'),
                )
            ],
            usage=SimpleNamespace(
                prompt_tokens=20,
                completion_tokens=10,
                prompt_tokens_details=SimpleNamespace(cached_tokens=8),
            ),
        )
        create = Mock(return_value=response)
        monkeypatch.setattr(
            gateway,
            "client",
            SimpleNamespace(
                chat=SimpleNamespace(completions=SimpleNamespace(create=create))
            ),
        )

        result = gateway.chat(
            "输出 JSON",
            system_prompt="只输出 JSON",
            json_mode=True,
            timeout_override=12,
        )

        assert result == '{"ok": true}'
        create.assert_called_once_with(
            model="MiniMax-M3.1-Flash",
            messages=[
                {"role": "system", "content": "只输出 JSON"},
                {"role": "user", "content": "输出 JSON"},
            ],
            timeout=12,
            temperature=0.01,
            max_tokens=128,
            extra_body={"reasoning_split": True, "reasoning_effort": "low"},
            response_format={"type": "json_object"},
        )
        assert recorded["provider"] == "minimax"
        assert recorded["model_name"] == "MiniMax-M3.1-Flash"
        assert recorded["resource_usage"]["prompt_cache_hit_tokens"] == 8
    finally:
        get_settings.cache_clear()


def test_minimax_gateway_supports_tool_calling(monkeypatch):
    monkeypatch.setenv("MINIMAX_API_KEY", "test-minimax-key")
    get_settings.cache_clear()
    try:
        gateway = MiniMaxGateway()
        tool_call = SimpleNamespace(
            id="call_1",
            function=SimpleNamespace(name="sql_query", arguments='{"sql": "SELECT 1"}'),
        )
        response = SimpleNamespace(
            model="MiniMax-M3.1-Flash",
            choices=[
                SimpleNamespace(
                    finish_reason="tool_calls",
                    message=SimpleNamespace(content=None, tool_calls=[tool_call]),
                )
            ],
            usage=SimpleNamespace(prompt_tokens=15, completion_tokens=9),
        )
        create = Mock(return_value=response)
        monkeypatch.setattr(
            gateway,
            "client",
            SimpleNamespace(
                chat=SimpleNamespace(completions=SimpleNamespace(create=create))
            ),
        )

        tools = [{"type": "function", "function": {"name": "sql_query"}}]
        result = gateway.chat_with_tools([{"role": "user", "content": "查数据"}], tools)

        assert result == ToolChatResponse(
            text=None,
            tool_calls=(
                ToolCall(
                    id="call_1", name="sql_query", arguments='{"sql": "SELECT 1"}'
                ),
            ),
        )
        kwargs = create.call_args.kwargs
        assert kwargs["tools"] == tools
        assert kwargs["extra_body"] == {
            "reasoning_split": True,
            "reasoning_effort": "low",
        }
    finally:
        get_settings.cache_clear()


def test_minimax_gateway_maps_transient_and_permanent_errors(monkeypatch):
    monkeypatch.setenv("MINIMAX_API_KEY", "test-minimax-key")
    get_settings.cache_clear()
    try:
        gateway = MiniMaxGateway()
        timeout_err = APITimeoutError(
            request=Request("POST", "https://api.minimaxi.com/v1/chat/completions")
        )
        monkeypatch.setattr(
            gateway,
            "client",
            SimpleNamespace(
                chat=SimpleNamespace(
                    completions=SimpleNamespace(create=Mock(side_effect=timeout_err))
                )
            ),
        )
        with pytest.raises(RetryableModelError):
            gateway.chat("hello")

        auth_err = AuthenticationError(
            message="invalid key",
            response=Response(
                401,
                request=Request("POST", "https://api.minimaxi.com/v1/chat/completions"),
            ),
            body=None,
        )
        monkeypatch.setattr(
            gateway,
            "client",
            SimpleNamespace(
                chat=SimpleNamespace(
                    completions=SimpleNamespace(create=Mock(side_effect=auth_err))
                )
            ),
        )
        with pytest.raises(PermanentModelError):
            gateway.chat("hello")
    finally:
        get_settings.cache_clear()


def test_fallback_gateway_switches_on_retryable_error_and_respects_timeout_budget(
    monkeypatch,
):
    ticks = iter([100.0, 128.0])
    monkeypatch.setattr("app.core.gateway.fallback.time.monotonic", lambda: next(ticks))

    primary = _StubGateway(chat_result=RetryableModelError("deepseek down"))
    fallback = _StubGateway(chat_result="minimax-answer")
    gateway = FallbackModelGateway(
        primary=primary, fallback=fallback, max_total_timeout_seconds=60
    )

    assert (
        gateway.chat("问题", system_prompt="规则", json_mode=True) == "minimax-answer"
    )
    assert len(primary.chat_calls) == 1
    assert fallback.chat_calls == [
        {
            "prompt": "问题",
            "system_prompt": "规则",
            "json_mode": True,
            "timeout_override": 32,
        }
    ]


def test_fallback_gateway_skips_fallback_when_lease_timeout_budget_exhausted(
    monkeypatch,
):
    ticks = iter([100.0, 159.5])
    monkeypatch.setattr("app.core.gateway.fallback.time.monotonic", lambda: next(ticks))

    primary = _StubGateway(chat_result=RetryableModelError("primary timed out"))
    fallback = _StubGateway(chat_result="should-not-run")
    gateway = FallbackModelGateway(
        primary=primary, fallback=fallback, max_total_timeout_seconds=60
    )

    with pytest.raises(RetryableModelError, match="primary timed out"):
        gateway.chat("问题")
    assert fallback.chat_calls == []


def test_fallback_gateway_does_not_mask_permanent_error():
    primary = _StubGateway(chat_result=PermanentModelError("bad request"))
    fallback = _StubGateway(chat_result="should-not-run")
    gateway = FallbackModelGateway(primary=primary, fallback=fallback)

    with pytest.raises(PermanentModelError, match="bad request"):
        gateway.chat("问题")
    assert fallback.chat_calls == []


def test_fallback_gateway_falls_back_on_primary_timeout_only_when_requested(
    monkeypatch,
):
    timeout_err = RetryableModelError("primary timed out")
    timeout_err.__cause__ = APITimeoutError(
        request=Request("POST", "https://api.deepseek.com/chat/completions")
    )

    # Default (workflow nodes): primary timeout still skips fallback.
    default_primary = _StubGateway(chat_result=timeout_err)
    default_fallback = _StubGateway(chat_result="should-not-run")
    default_gw = FallbackModelGateway(
        primary=default_primary, fallback=default_fallback
    )
    with pytest.raises(RetryableModelError, match="primary timed out"):
        default_gw.chat("问题")
    assert default_fallback.chat_calls == []

    # Opt-in (W4-4 explanation): primary gets half the bounded timeout and
    # switches to fallback on timeout with the remaining half.
    ticks = iter([100.0, 108.0])
    monkeypatch.setattr("app.core.gateway.fallback.time.monotonic", lambda: next(ticks))
    primary = _StubGateway(chat_result=timeout_err)
    fallback = _StubGateway(chat_result='{"wanted":"查销售","advice":"default"}')
    gateway = FallbackModelGateway(
        primary=primary, fallback=fallback, max_total_timeout_seconds=60
    )

    answer = gateway.chat(
        "问题",
        system_prompt="规则",
        json_mode=True,
        timeout_override=16,
        fallback_on_timeout=True,
        max_retries=0,
    )
    assert answer == '{"wanted":"查销售","advice":"default"}'
    assert primary.chat_calls[0]["timeout_override"] == 8
    assert fallback.chat_calls[0]["timeout_override"] == 8


def test_fallback_gateway_supports_tool_calling_fallback():
    primary = _StubGateway(tool_result=RetryableModelError("rate limited"))
    expected = ToolChatResponse(
        text=None,
        tool_calls=(ToolCall(id="t1", name="rag_search", arguments='{"q": "华东"}'),),
    )
    fallback = _StubGateway(tool_result=expected)
    gateway = FallbackModelGateway(primary=primary, fallback=fallback)

    result = gateway.chat_with_tools([{"role": "user", "content": "查文档"}], [])
    assert result == expected
    assert len(fallback.tool_calls) == 1


def test_factory_auto_enables_minimax_fallback_when_key_present(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "deepseek")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-deepseek")
    monkeypatch.setenv("MINIMAX_API_KEY", "test-minimax")
    monkeypatch.delenv("LLM_FALLBACK_PROVIDER", raising=False)

    get_settings.cache_clear()
    get_model_gateway.cache_clear()
    try:
        gateway = get_model_gateway()
        assert isinstance(gateway, FallbackModelGateway)
        assert isinstance(gateway.primary, DeepSeekGateway)
        assert isinstance(gateway.fallback, MiniMaxGateway)
        assert gateway.fallback.model_name == "MiniMax-M3.1-Flash"
    finally:
        get_model_gateway.cache_clear()
        get_settings.cache_clear()


def test_factory_respects_fallback_none_and_direct_minimax_and_local(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "deepseek")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-deepseek")
    monkeypatch.setenv("MINIMAX_API_KEY", "test-minimax")
    monkeypatch.setenv("LLM_FALLBACK_PROVIDER", "none")

    get_settings.cache_clear()
    get_model_gateway.cache_clear()
    try:
        assert isinstance(get_model_gateway(), DeepSeekGateway)
    finally:
        get_model_gateway.cache_clear()
        get_settings.cache_clear()

    monkeypatch.setenv("LLM_PROVIDER", "minimax")
    monkeypatch.delenv("LLM_FALLBACK_PROVIDER", raising=False)
    get_settings.cache_clear()
    get_model_gateway.cache_clear()
    try:
        gateway = get_model_gateway()
        assert isinstance(gateway, MiniMaxGateway)
    finally:
        get_model_gateway.cache_clear()
        get_settings.cache_clear()

    monkeypatch.setenv("LLM_PROVIDER", "local")
    get_settings.cache_clear()
    get_model_gateway.cache_clear()
    try:
        assert isinstance(get_model_gateway(), LocalModelGateway)
    finally:
        get_model_gateway.cache_clear()
        get_settings.cache_clear()


def test_example_price_table_prices_minimax_fallback_without_unknown():
    policy = {
        "model_pricing": {
            "version": EXAMPLE_VALUES["MODEL_PRICE_TABLE_VERSION"],
            "entries": json.loads(EXAMPLE_VALUES["MODEL_PRICE_TABLE"]),
        }
    }
    version, price_id, prompt_price, completion_price = _price_for_call(
        policy,
        provider="minimax",
        model_name="MiniMax-M3.1-Flash",
        parameters={},
    )
    assert version == EXAMPLE_VALUES["MODEL_PRICE_TABLE_VERSION"]
    assert price_id == "minimax-m3.1-flash-standard-2026-12"
    assert prompt_price == Decimal("0.00015")
    assert completion_price == Decimal("0.0006")


def test_fallback_gateway_skips_fallback_on_primary_timeout():
    timeout_cause = APITimeoutError(
        request=Request("POST", "https://api.deepseek.com/chat/completions")
    )
    primary_err = RetryableModelError("Model service is temporarily unavailable")
    primary_err.__cause__ = timeout_cause
    primary = _StubGateway(chat_result=primary_err, tool_result=primary_err)
    fallback = _StubGateway(chat_result="should-not-run")
    gateway = FallbackModelGateway(primary=primary, fallback=fallback)

    with pytest.raises(RetryableModelError):
        gateway.chat("问题")
    with pytest.raises(RetryableModelError):
        gateway.chat_with_tools([{"role": "user", "content": "问题"}], [])

    assert fallback.chat_calls == []
    assert fallback.tool_calls == []


def test_fallback_ledger_records_separate_deepseek_failure_and_minimax_settlement(
    monkeypatch,
):
    monkeypatch.setenv("LLM_PROVIDER", "deepseek")
    monkeypatch.setenv("LLM_MODEL", "deepseek-v4-flash")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-deepseek")
    monkeypatch.setenv("MINIMAX_API_KEY", "test-minimax")
    monkeypatch.setenv("MINIMAX_MODEL", "MiniMax-M3.1-Flash")

    class _FakeDb:
        def __init__(self, task) -> None:
            self.task = task
            self.records: list[ModelCallRecord] = []

        def get(self, model, identity, **kwargs):
            if model is ModelCallRecord:
                for item in self.records:
                    if item.id == identity:
                        return item
                return None
            return self.task

        def add(self, record: ModelCallRecord) -> None:
            record.id = len(self.records) + 1
            self.records.append(record)

        def commit(self) -> None:
            return None

        def refresh(self, _value) -> None:
            return None

        def scalar(self, _statement):
            return datetime(2026, 12, 7, tzinfo=timezone.utc)

    task = SimpleNamespace(
        id=42,
        status="running",
        model_policy_snapshot={
            "primary_model": "deepseek:deepseek-v4-flash",
            "fallback_models": [],
            "timeout_seconds": 30,
            "max_output_tokens": 512,
            "max_attempts": 2,
            "model_pricing": {
                "version": EXAMPLE_VALUES["MODEL_PRICE_TABLE_VERSION"],
                "entries": json.loads(EXAMPLE_VALUES["MODEL_PRICE_TABLE"]),
            },
        },
        model_budget_snapshot={
            "max_calls": 4,
            "max_calls_per_node": 4,
            "max_total_tokens": 10000,
            "max_cost": "1.00",
            "max_repairs": 2,
        },
        model_budget_usage={
            "calls": 0,
            "tokens": 0,
            "cost": "0.00",
            "reserved_cost": "0.00",
            "calls_by_node": {},
        },
    )
    db = _FakeDb(task)
    attempt = SimpleNamespace(id=99)

    get_settings.cache_clear()
    try:
        primary = DeepSeekGateway(sleeper=lambda _s: None)
        fallback = MiniMaxGateway(sleeper=lambda _s: None)
        rate_limit_err = RateLimitError(
            message="too many requests",
            response=Response(
                429,
                request=Request("POST", "https://api.deepseek.com/chat/completions"),
            ),
            body=None,
        )
        monkeypatch.setattr(
            primary,
            "client",
            SimpleNamespace(
                chat=SimpleNamespace(
                    completions=SimpleNamespace(create=Mock(side_effect=rate_limit_err))
                )
            ),
        )
        minimax_response = SimpleNamespace(
            model="MiniMax-M3.1-Flash-2026",
            choices=[
                SimpleNamespace(
                    finish_reason="stop",
                    message=SimpleNamespace(content="降级成功回答"),
                )
            ],
            usage=SimpleNamespace(prompt_tokens=1000, completion_tokens=500),
        )
        monkeypatch.setattr(
            fallback,
            "client",
            SimpleNamespace(
                chat=SimpleNamespace(
                    completions=SimpleNamespace(
                        create=Mock(return_value=minimax_response)
                    )
                )
            ),
        )

        gateway = FallbackModelGateway(primary=primary, fallback=fallback)
        scope = model_call_scope(
            db,  # type: ignore[arg-type]
            task=task,  # type: ignore[arg-type]
            attempt=attempt,  # type: ignore[arg-type]
            node_name="planner",
        )
        with scope:
            answer = gateway.chat("华东 6 月销售额是多少？")

        assert answer == "降级成功回答"
        assert len(db.records) == 3

        first, second, third = db.records
        assert first.provider == "deepseek"
        assert first.model_name == "deepseek-v4-flash"
        assert first.result_category == "retryable_error"
        assert first.error_code == "provider_rate_limited"
        assert first.billing_status == "settled"
        assert first.cost == Decimal(0)

        assert second.provider == "deepseek"
        assert second.result_category == "retryable_error"
        assert second.error_code == "provider_rate_limited"
        assert second.billing_status == "settled"
        assert second.cost == Decimal(0)

        assert third.provider == "minimax"
        assert third.model_name == "MiniMax-M3.1-Flash"
        assert third.result_category == "success"
        assert third.billing_status == "settled"
        assert third.cost == Decimal("0.00045")
        assert third.resource_usage["served_model"] == "MiniMax-M3.1-Flash-2026"
        assert task.model_budget_usage["calls"] == 3
        assert task.model_budget_usage.get("unknown_cost_calls", 0) == 0
        assert Decimal(task.model_budget_usage["cost"]) == Decimal("0.00045")
    finally:
        get_settings.cache_clear()
