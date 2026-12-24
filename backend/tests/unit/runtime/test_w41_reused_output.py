"""W4-1: an answer survives storage, and a gateway given one makes no call."""

from types import SimpleNamespace

import pytest
from app.core.gateway import deepseek, openai
from app.core.gateway.base import ToolCall, ToolChatResponse
from app.core.settings import get_settings
from app.modules.runtime.model_governance import _restored_output, _stored_output
from pydantic import SecretStr

CALL = ToolCall(id="c1", name="sql_query", arguments='{"sql": "SELECT 1"}')


@pytest.mark.parametrize(
    "output",
    [
        "回答",
        "",
        ToolChatResponse(text=None, tool_calls=(CALL,)),
        # No tool wanted this round: still a tool response, never a plain string.
        ToolChatResponse(text="做完了", tool_calls=()),
    ],
)
def test_an_output_is_restored_as_it_was(output) -> None:
    stored = _stored_output(output)
    assert stored is not None
    assert _restored_output(stored) == output


@pytest.mark.parametrize("bad", ["\x00", "\ud83d"])
def test_an_output_the_database_refuses_is_not_stored(bad) -> None:
    call = ToolCall(id="c1", name="sql_query", arguments=bad)
    assert _stored_output(f"销售额{bad}") is None
    assert _stored_output(ToolChatResponse(text=None, tool_calls=(call,))) is None
    assert _stored_output("普通表情 😀") is not None


def _refuse(**_kwargs):
    raise AssertionError("the provider must not be called")


@pytest.mark.parametrize(
    ("module", "name"), [(deepseek, "DeepSeekGateway"), (openai, "OpenAIGateway")]
)
def test_a_gateway_returns_the_reused_output_without_a_call(
    monkeypatch, module, name
) -> None:
    settings = get_settings().model_copy(
        update={"deepseek_api_key": SecretStr("t"), "openai_api_key": SecretStr("t")}
    )
    monkeypatch.setattr(module, "get_settings", lambda: settings)
    monkeypatch.setattr(
        module,
        "reserve_model_call",
        # An empty answer is an answer too.
        lambda **_kwargs: SimpleNamespace(reused_output=""),
    )
    gateway = getattr(module, name)("gpt-4o")
    gateway.client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=_refuse))
    )
    assert gateway.chat("问题", "系统") == ""
