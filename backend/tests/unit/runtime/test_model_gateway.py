"""测试 Model Gateway"""

import logging
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from app.core.gateway.deepseek import DeepSeekGateway
from app.core.gateway.local import LocalModelGateway
from app.core.gateway.openai import OpenAIGateway
from app.core.settings import get_settings
from app.modules.runtime.model_governance import model_call_scope
from httpx import Request, Response
from openai import (
    APIConnectionError,
    APITimeoutError,
    AuthenticationError,
    OpenAI,
    RateLimitError,
)


def test_deepseek_failure_type_survives_plain_console_format(caplog):
    gateway = object.__new__(DeepSeekGateway)
    gateway.model_name = "test-model"
    gateway.logger = logging.getLogger("test.deepseek.failure")
    error = APITimeoutError(request=Request("POST", "https://example.invalid"))

    with caplog.at_level(logging.ERROR, logger=gateway.logger.name):
        gateway._log_failure(
            prompt="private-prompt", create_at=time.perf_counter(), exc=error
        )

    rendered = logging.Formatter("%(levelname)s %(message)s").format(caplog.records[-1])
    assert "APITimeoutError" in rendered
    assert "private-prompt" not in rendered
    assert "example.invalid" not in rendered


def test_local_gateway_returns_string():
    """测试 chat 方法返回字符串"""
    gateway = LocalModelGateway()
    result = gateway.chat("测试问题")
    assert isinstance(result, str)
    assert len(result) > 0
    assert "测试问题" in result


def test_local_gateway_tokens():
    """测试 count_tokens 估算"""
    gateway = LocalModelGateway()
    tokens = gateway.count_tokens("hello world")
    assert tokens == 22  # len("hello world") * 2 = 22
    assert isinstance(tokens, int)


def test_deepseek_gateway_sends_expected_request(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "deepseek")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    monkeypatch.setenv("LLM_MODEL", "deepseek-v4-flash")
    monkeypatch.setenv("LLM_TIMEOUT_SECONDS", "5")
    monkeypatch.setenv("LLM_TEMPERATURE", "0.1")
    monkeypatch.setenv("LLM_MAX_OUTPUT_TOKENS", "16")

    get_settings.cache_clear()
    try:
        gateway = DeepSeekGateway()

        response = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content="模拟回答"),
                )
            ],
            usage=SimpleNamespace(prompt_tokens=7, completion_tokens=3),
        )
        create = Mock(return_value=response)
        fake_client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(create=create),
            )
        )

        monkeypatch.setattr(gateway, "client", fake_client)

        result = gateway.chat("用户问题", system_prompt="系统规则")

        assert result == "模拟回答"
        create.assert_called_once_with(
            model="deepseek-v4-flash",
            messages=[
                {"role": "system", "content": "系统规则"},
                {"role": "user", "content": "用户问题"},
            ],
            timeout=5,
            temperature=0.1,
            max_tokens=16,
        )
    finally:
        get_settings.cache_clear()


def test_deepseek_ledger_keeps_cutoff_served_model_and_cache_use(monkeypatch, caplog):
    monkeypatch.setenv("LLM_PROVIDER", "deepseek")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    get_settings.cache_clear()
    try:
        gateway = DeepSeekGateway()
        recorded = {}
        monkeypatch.setattr(
            "app.core.gateway.deepseek.record_model_call",
            lambda _scope, **kwargs: recorded.update(kwargs),
        )
        response = SimpleNamespace(
            model="deepseek-served-version",
            choices=[
                SimpleNamespace(
                    finish_reason="length",
                    message=SimpleNamespace(content='{"private": "cut'),
                )
            ],
            usage=SimpleNamespace(
                prompt_tokens=7,
                completion_tokens=3,
                prompt_cache_hit_tokens=5,
                prompt_cache_miss_tokens=2,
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

        with caplog.at_level(logging.WARNING, logger="app.core.gateway.deepseek"):
            gateway.chat("问题", json_mode=True)

        assert recorded["resource_usage"] == {
            "finish_reason": "length",
            "served_model": "deepseek-served-version",
            "prompt_cache_hit_tokens": 5,
            "prompt_cache_miss_tokens": 2,
        }
        assert "output token limit" in caplog.text
        assert "private" not in caplog.text
    finally:
        get_settings.cache_clear()


def test_deepseek_gateway_requests_json_mode(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "deepseek")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    get_settings.cache_clear()
    try:
        gateway = DeepSeekGateway()
        response = SimpleNamespace(
            choices=[
                SimpleNamespace(message=SimpleNamespace(content='{"answer":"ok"}'))
            ],
            usage=None,
        )
        create = Mock(return_value=response)
        gateway.client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        )

        assert gateway.chat("prompt", json_mode=True) == '{"answer":"ok"}'
        assert create.call_args.kwargs["response_format"] == {"type": "json_object"}
        assert create.call_args.kwargs["extra_body"] == {
            "thinking": {"type": "disabled"}
        }
    finally:
        get_settings.cache_clear()


def test_deepseek_gateway_reserves_system_and_user_prompt_tokens(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "deepseek")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    get_settings.cache_clear()
    try:
        gateway = DeepSeekGateway()
        gateway.count_tokens = len
        gateway.client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(
                    create=Mock(
                        return_value=SimpleNamespace(
                            choices=[
                                SimpleNamespace(
                                    message=SimpleNamespace(content="answer")
                                )
                            ],
                            usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1),
                        )
                    )
                )
            )
        )
        reserved: dict = {}
        monkeypatch.setattr(
            "app.core.gateway.deepseek.reserve_model_call",
            lambda **kwargs: reserved.update(kwargs),
        )

        gateway.chat("user", system_prompt="system")

        assert reserved["estimated_prompt_tokens"] == len("system") + len("user") + 8
        assert reserved["reserved_completion_tokens"] == gateway.max_output_tokens
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize(
    ("gateway_type", "api_key_name"),
    [(DeepSeekGateway, "DEEPSEEK_API_KEY"), (OpenAIGateway, "OPENAI_API_KEY")],
)
def test_governed_gateway_uses_task_frozen_output_limit(
    monkeypatch, gateway_type, api_key_name
):
    monkeypatch.setenv(api_key_name, "test-key")
    monkeypatch.setenv("LLM_MAX_OUTPUT_TOKENS", "16")
    monkeypatch.setenv("LLM_TIMEOUT_SECONDS", "60")
    if gateway_type is OpenAIGateway:
        monkeypatch.setenv("LLM_MODEL", "gpt-4o-mini")
    get_settings.cache_clear()
    try:
        gateway = gateway_type()
        response = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="answer"))],
            usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1),
        )
        create = Mock(return_value=response)
        gateway.client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        )
        reserved: dict = {}
        monkeypatch.setattr(
            f"{gateway.__module__}.reserve_model_call",
            lambda **kwargs: reserved.update(kwargs),
        )
        task = SimpleNamespace(
            model_policy_snapshot={"max_output_tokens": 3, "timeout_seconds": 7}
        )
        with model_call_scope(
            SimpleNamespace(),
            task=task,
            attempt=SimpleNamespace(),
            node_name="planner",
        ):
            assert gateway.chat("prompt") == "answer"

        assert create.call_args.kwargs["max_tokens"] == 3
        assert create.call_args.kwargs["timeout"] == 7
        assert reserved["reserved_completion_tokens"] == 3
        assert reserved["pricing_parameters"]["timeout_seconds"] == 7
    finally:
        get_settings.cache_clear()


def test_deepseek_gateway_records_empty_json_as_retryable_provider_output(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "deepseek")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    get_settings.cache_clear()
    try:
        gateway = DeepSeekGateway(sleeper=lambda _s: None)
        response = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=None))],
            usage=None,
        )
        gateway.client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(create=Mock(return_value=response))
            )
        )
        recorded: list[dict] = []
        monkeypatch.setattr(
            "app.core.gateway.deepseek.record_model_call",
            lambda scope, **kwargs: recorded.append(kwargs),
        )

        from app.core.exceptions import RetryableModelError

        with pytest.raises(RetryableModelError, match="empty JSON response"):
            gateway.chat("prompt", json_mode=True)

        assert len(recorded) == 2
        record_with_approximate_duration = recorded[0] | {
            "duration_ms": pytest.approx(recorded[0]["duration_ms"])
        }
        assert record_with_approximate_duration == {
            "provider": "deepseek",
            "model_name": gateway.model_name,
            "duration_ms": pytest.approx(recorded[0]["duration_ms"]),
            "result_category": "retryable_error",
            "error_code": "provider_empty_json_response",
            "prompt_template_id": recorded[0]["prompt_template_id"],
            "prompt_hash": recorded[0]["prompt_hash"],
            "model_parameters": recorded[0]["model_parameters"],
        }
        assert recorded[0]["prompt_template_id"].startswith("system-sha256:")
        assert len(recorded[0]["prompt_hash"]) == 64
    finally:
        get_settings.cache_clear()


def test_deepseek_gateway_degrades_malformed_provider_response(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "deepseek")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    get_settings.cache_clear()
    try:
        gateway = DeepSeekGateway()
        gateway.client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(create=Mock(return_value=SimpleNamespace()))
            )
        )
        recorded: list[dict] = []
        monkeypatch.setattr(
            "app.core.gateway.deepseek.record_model_call",
            lambda scope, **kwargs: recorded.append(kwargs),
        )

        from app.core.exceptions import RetryableModelError

        with pytest.raises(RetryableModelError, match="malformed response"):
            gateway.chat("prompt")

        assert recorded[0]["result_category"] == "retryable_error"
        assert recorded[0]["error_code"] == "provider_malformed_response"
    finally:
        get_settings.cache_clear()


def test_deepseek_gateway_converts_timeout_to_retryable_error(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "deepseek")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")

    get_settings.cache_clear()
    try:
        gateway = DeepSeekGateway(sleeper=lambda _s: None)
        assert gateway.client.max_retries == 0

        create = Mock(
            side_effect=APITimeoutError(
                request=Request("POST", "https://api.deepseek.com/chat/completions")
            )
        )
        fake_client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(create=create),
            )
        )
        monkeypatch.setattr(gateway, "client", fake_client)

        from app.core.exceptions import RetryableModelError

        with pytest.raises(RetryableModelError, match="temporarily unavailable"):
            gateway.chat("用户问题")

        assert create.call_count == 2
    finally:
        get_settings.cache_clear()


def test_deepseek_gateway_times_out_against_a_slow_local_http_server(monkeypatch):
    class SlowHandler(BaseHTTPRequestHandler):
        request_started_at: float | None = None

        def do_POST(self) -> None:
            type(self).request_started_at = time.monotonic()
            time.sleep(1.5)
            payload = b'{"choices":[{"message":{"content":"late"}}]}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            try:
                self.wfile.write(payload)
            except OSError:
                pass

        def log_message(self, format: str, *args: object) -> None:
            return None

    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    monkeypatch.setenv("LLM_TIMEOUT_SECONDS", "60")
    get_settings.cache_clear()
    server = ThreadingHTTPServer(("127.0.0.1", 0), SlowHandler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        gateway = DeepSeekGateway()
        gateway.client = OpenAI(
            api_key="test-key",
            base_url=f"http://127.0.0.1:{server.server_port}/v1",
            max_retries=0,
        )
        recorded: list[dict] = []
        monkeypatch.setattr(
            "app.core.gateway.deepseek.reserve_model_call", lambda **_kwargs: None
        )
        monkeypatch.setattr(
            "app.core.gateway.deepseek.record_model_call",
            lambda _scope, **kwargs: recorded.append(kwargs),
        )
        task = SimpleNamespace(model_policy_snapshot={"timeout_seconds": 1})

        started = time.monotonic()
        with model_call_scope(
            SimpleNamespace(), task=task, attempt=SimpleNamespace(), node_name="planner"
        ):
            from app.core.exceptions import RetryableModelError

            with pytest.raises(RetryableModelError, match="temporarily unavailable"):
                gateway.chat("slow request")

        assert SlowHandler.request_started_at is not None
        assert 0.8 <= time.monotonic() - SlowHandler.request_started_at < 1.3
        assert time.monotonic() - started < 2.5
        assert recorded[0]["error_code"] == "provider_timeout"
        assert recorded[0]["model_parameters"]["timeout_seconds"] == 1
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        get_settings.cache_clear()


@pytest.mark.parametrize("fault", ["connection", "rate_limit"])
def test_deepseek_gateway_converts_transient_provider_faults_to_retryable_error(
    monkeypatch, fault
):
    monkeypatch.setenv("LLM_PROVIDER", "deepseek")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    get_settings.cache_clear()
    try:
        gateway = DeepSeekGateway(sleeper=lambda _s: None)
        request = Request("POST", "https://api.deepseek.com/chat/completions")
        if fault == "connection":
            error = APIConnectionError(request=request)
        else:
            error = RateLimitError(
                "rate limited", response=Response(429, request=request), body=None
            )
        create = Mock(side_effect=error)
        gateway.client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        )

        from app.core.exceptions import RetryableModelError

        with pytest.raises(RetryableModelError, match="temporarily unavailable"):
            gateway.chat("用户问题")

        assert create.call_count == 2
    finally:
        get_settings.cache_clear()


def test_deepseek_gateway_uses_frozen_fallback_only_after_temporary_error(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "deepseek")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    get_settings.cache_clear()
    try:
        gateway = DeepSeekGateway()
        timeout = APITimeoutError(
            request=Request("POST", "https://api.deepseek.com/chat/completions")
        )
        response = SimpleNamespace(
            choices=[
                SimpleNamespace(message=SimpleNamespace(content="fallback answer"))
            ],
            usage=SimpleNamespace(prompt_tokens=2, completion_tokens=1),
        )
        create = Mock(side_effect=[timeout, response])
        gateway.client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        )

        task = SimpleNamespace(
            id=99,
            status="running",
            model_policy_snapshot={
                "fallback_models": ["deepseek-fallback"],
                "max_attempts": 2,
            },
            model_budget_snapshot={
                "max_calls": 3,
                "max_calls_per_node": 3,
                "max_total_tokens": 3000,
                "max_cost": "1.00",
                "max_repairs": 1,
            },
            model_budget_usage={
                "calls": 0,
                "tokens": 0,
                "cost": "0",
                "calls_by_node": {},
            },
        )

        class Db:
            def get(self, *args, **kwargs):
                return task

            def commit(self):
                return None

            def refresh(self, value):
                return None

            def add(self, value):
                return None

            def scalar(self, statement):
                return datetime(2040, 1, 1, tzinfo=timezone.utc)

        with model_call_scope(
            Db(), task=task, attempt=SimpleNamespace(id=5), node_name="planner"
        ):
            assert gateway.chat("question") == "fallback answer"

        assert create.call_count == 2
        assert create.call_args_list[0].kwargs["model"] == gateway.model_name
        assert create.call_args_list[1].kwargs["model"] == "deepseek-fallback"
    finally:
        get_settings.cache_clear()


def test_deepseek_gateway_converts_auth_error_to_permanent_error(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "deepseek")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")

    get_settings.cache_clear()
    try:
        gateway = DeepSeekGateway()
        request = Request("POST", "https://api.deepseek.com/chat/completions")
        response = Response(401, request=request)
        create = Mock(
            side_effect=AuthenticationError(
                "invalid API key",
                response=response,
                body=None,
            )
        )
        fake_client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(create=create),
            )
        )
        monkeypatch.setattr(gateway, "client", fake_client)

        from app.core.exceptions import PermanentModelError

        with pytest.raises(PermanentModelError, match="configuration is invalid"):
            gateway.chat("用户问题")

        create.assert_called_once()
    finally:
        get_settings.cache_clear()


def test_create_completion_redacts_messages_immutably_and_logs_count(
    monkeypatch, caplog
):
    import json

    from app.core import redaction
    from app.core.gateway.base import create_completion
    from app.core.logging import JsonFormatter

    monkeypatch.setattr(logging.getLogger("app.core.gateway.base"), "disabled", False)

    fake_sk = "sk-" + "a1b2c3d4e5f60718293a4b5c6d7e8f90"
    fake_jwt = (
        "eyJ"
        + "hbGciOiJIUzI1NiJ9."
        + "eyJzdWIiOiIxMjM0NTY3ODkwIn0."
        + "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
    )
    original_messages = [
        {"role": "system", "content": "规则：postgresql://app:Pa55word@db:5432/x"},
        {
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": f"营收 13800000000 元，产品 SK-1001，密钥是{fake_sk}",
                }
            ],
        },
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {
                        "name": "query",
                        "arguments": '{"token": "' + "abcdefgh" + '12345678"}',
                    },
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": f"Bearer {fake_jwt}"},
    ]
    snapshot = json.loads(json.dumps(original_messages, ensure_ascii=False))

    create = Mock(return_value="ok")
    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )

    with caplog.at_level(logging.INFO, logger="app.core.gateway.base"):
        result = create_completion(client, model="m", messages=original_messages)

    assert result == "ok"
    assert original_messages == snapshot
    sent = create.call_args.kwargs["messages"]
    assert (
        sent[0]["content"] == f"规则：postgresql://app:{redaction.REDACTED}@db:5432/x"
    )
    assert (
        sent[1]["content"][0]["text"]
        == f"营收 13800000000 元，产品 SK-1001，密钥是{redaction.REDACTED}"
    )
    assert (
        sent[2]["tool_calls"][0]["function"]["arguments"]
        == f'{{"token": "{redaction.REDACTED}"}}'
    )
    assert fake_jwt not in sent[3]["content"]
    assert redaction.REDACTED in sent[3]["content"]

    formatted = [json.loads(JsonFormatter().format(rec)) for rec in caplog.records]
    assert len(formatted) == 1
    assert "4" in formatted[0]["message"]
    assert fake_sk not in formatted[0]["message"]
    assert "Pa55word" not in formatted[0]["message"]


def test_create_completion_passes_clean_business_messages_verbatim(monkeypatch, caplog):
    from app.core.gateway.base import create_completion

    monkeypatch.setattr(logging.getLogger("app.core.gateway.base"), "disabled", False)

    messages = [
        {"role": "system", "content": "只依据证据回答，营收目标1200万元。"},
        {
            "role": "user",
            "content": (
                '<evidence chunk_id="1">\n'
                "营收 13800000000 元，产品 SK-1001，"
                "订单 20251227000123456，单次 token：128000\n"
                "</evidence>"
            ),
        },
    ]
    create = Mock(return_value="ok")
    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )

    with caplog.at_level(logging.INFO, logger="app.core.gateway.base"):
        create_completion(client, model="m", messages=messages)

    assert create.call_args.kwargs["messages"] is messages
    assert caplog.records == []


@pytest.mark.parametrize(
    ("gateway_cls_name", "env_key", "extra_env", "test_tools"),
    [
        ("DeepSeekGateway", "DEEPSEEK_API_KEY", {}, True),
        ("OpenAIGateway", "OPENAI_API_KEY", {"LLM_MODEL": "gpt-4o-mini"}, False),
        ("MiniMaxGateway", "MINIMAX_API_KEY", {}, True),
        ("LiteLLMGateway", "LITELLM_API_KEY", {}, True),
    ],
)
def test_all_external_gateways_redact_outbound_secrets_without_touching_business_data(
    monkeypatch, gateway_cls_name, env_key, extra_env, test_tools
):
    import sys

    from app.core import redaction
    from app.core.gateway.litellm import LiteLLMGateway
    from app.core.gateway.minimax import MiniMaxGateway

    monkeypatch.setattr(redaction, "_known_secrets", ())
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    if logging.lastResort is not None:
        monkeypatch.setattr(
            logging.lastResort, "formatter", logging.lastResort.formatter
        )
    monkeypatch.setenv(env_key, "gw-secret-value-123")
    for k, v in extra_env.items():
        monkeypatch.setenv(k, v)
    get_settings.cache_clear()
    try:
        gateways = {
            "DeepSeekGateway": DeepSeekGateway,
            "OpenAIGateway": OpenAIGateway,
            "MiniMaxGateway": MiniMaxGateway,
            "LiteLLMGateway": LiteLLMGateway,
        }
        gateway = gateways[gateway_cls_name]()
        response = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    finish_reason="stop",
                    message=SimpleNamespace(content="ok", tool_calls=[]),
                )
            ],
            usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1),
        )
        create = Mock(return_value=response)
        gateway.client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        )

        fake_sk = "sk-" + "a1b2c3d4e5f60718293a4b5c6d7e8f90"
        gateway.chat(
            f"营收 13800000000 元，SK-1001，密钥是{fake_sk}",
            system_prompt="连接串 redis://:r3dis@cache:6379/0",
        )
        chat_msgs = create.call_args.kwargs["messages"]
        assert "r3dis" not in chat_msgs[0]["content"]
        assert fake_sk not in chat_msgs[1]["content"]
        assert "13800000000 元" in chat_msgs[1]["content"]
        assert "SK-1001" in chat_msgs[1]["content"]

        if test_tools:
            create.reset_mock()
            gateway.chat_with_tools(
                messages=[
                    {"role": "user", "content": "查一下"},
                    {
                        "role": "tool",
                        "tool_call_id": "1",
                        "content": "token="
                        + "abcdefgh"
                        + "12345678 订单 20251227000123456",
                    },
                ],
                tools=[],
            )
            tool_msgs = create.call_args.kwargs["messages"]
            assert "abcdefgh12345678" not in tool_msgs[1]["content"]
            assert redaction.REDACTED in tool_msgs[1]["content"]
            assert "20251227000123456" in tool_msgs[1]["content"]
    finally:
        get_settings.cache_clear()


def test_extract_response_details_handles_missing_zero_and_invalid_values():
    from app.core.gateway.base import extract_response_details

    # Missing finish_reason / model / usage / empty choices yields {} (no None keys).
    assert extract_response_details(SimpleNamespace(choices=[]), None) == {}
    assert (
        extract_response_details(
            SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))]
            ),
            SimpleNamespace(prompt_tokens=10, completion_tokens=2),
        )
        == {}
    )

    # Zero prompt_cache_hit_tokens is preserved (never falls back via `or`).
    details_zero = extract_response_details(
        SimpleNamespace(
            model="  gpt-4o-mini-2024-07-18  ",
            choices=[SimpleNamespace(finish_reason="stop")],
        ),
        SimpleNamespace(
            prompt_tokens=20,
            prompt_cache_hit_tokens=0,
            prompt_tokens_details=SimpleNamespace(cached_tokens=12),
        ),
    )
    assert details_zero == {
        "finish_reason": "stop",
        "served_model": "gpt-4o-mini-2024-07-18",
        "prompt_cache_hit_tokens": 0,
    }
    assert "prompt_cache_miss_tokens" not in details_zero

    # None prompt_cache_hit_tokens falls back to prompt_tokens_details.cached_tokens.
    details_fallback = extract_response_details(
        SimpleNamespace(model="MiniMax-M3.1-Flash", choices=[]),
        SimpleNamespace(
            prompt_tokens=15,
            prompt_cache_hit_tokens=None,
            prompt_tokens_details=SimpleNamespace(cached_tokens=9),
        ),
    )
    assert details_fallback == {
        "served_model": "MiniMax-M3.1-Flash",
        "prompt_cache_hit_tokens": 9,
    }

    # Booleans, blank strings, and negative ints are rejected.
    details_invalid = extract_response_details(
        SimpleNamespace(
            model="   ",
            choices=[SimpleNamespace(finish_reason=True)],
        ),
        SimpleNamespace(
            prompt_cache_hit_tokens=True,
            prompt_cache_miss_tokens=-3,
        ),
    )
    assert details_invalid == {}


def test_openai_and_litellm_gateways_forward_served_model_and_cached_tokens(
    monkeypatch, caplog
):
    from app.core.gateway.litellm import LiteLLMGateway

    monkeypatch.setenv("OPENAI_API_KEY", "test-openai-key")
    monkeypatch.setenv("LITELLM_API_KEY", "test-litellm-key")
    monkeypatch.setenv("LLM_MODEL", "gpt-4o-mini")
    get_settings.cache_clear()
    try:
        # OpenAI gateway records served_model, cached_tokens, and logs length cutoff.
        openai_gw = OpenAIGateway()
        recorded_openai: dict = {}
        monkeypatch.setattr(
            "app.core.gateway.openai.record_model_call",
            lambda _scope, **kwargs: recorded_openai.update(kwargs),
        )
        openai_response = SimpleNamespace(
            model="gpt-4o-mini-2024-07-18",
            choices=[
                SimpleNamespace(
                    finish_reason="length",
                    message=SimpleNamespace(content="truncated"),
                )
            ],
            usage=SimpleNamespace(
                prompt_tokens=12,
                completion_tokens=4,
                prompt_tokens_details=SimpleNamespace(cached_tokens=6),
            ),
        )
        openai_gw.client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(create=Mock(return_value=openai_response))
            )
        )
        with caplog.at_level(logging.WARNING, logger="app.core.gateway.openai"):
            assert openai_gw.chat("question") == "truncated"
        assert recorded_openai["resource_usage"] == {
            "finish_reason": "length",
            "served_model": "gpt-4o-mini-2024-07-18",
            "prompt_cache_hit_tokens": 6,
        }
        assert "output token limit" in caplog.text

        # LiteLLM gateway calling MiniMax preserves cached_tokens and served_model.
        litellm_gw = LiteLLMGateway()
        recorded_litellm: dict = {}
        monkeypatch.setattr(
            "app.core.gateway.deepseek.record_model_call",
            lambda _scope, **kwargs: recorded_litellm.update(kwargs),
        )
        litellm_response = SimpleNamespace(
            model="MiniMax-M3.1-Flash-2026",
            choices=[
                SimpleNamespace(
                    finish_reason="stop",
                    message=SimpleNamespace(content="ok"),
                )
            ],
            usage=SimpleNamespace(
                prompt_tokens=20,
                completion_tokens=5,
                prompt_tokens_details=SimpleNamespace(cached_tokens=10),
            ),
        )
        litellm_gw.client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(create=Mock(return_value=litellm_response))
            )
        )
        assert litellm_gw.chat("question") == "ok"
        assert recorded_litellm["resource_usage"] == {
            "finish_reason": "stop",
            "served_model": "MiniMax-M3.1-Flash-2026",
            "prompt_cache_hit_tokens": 10,
        }
    finally:
        get_settings.cache_clear()
