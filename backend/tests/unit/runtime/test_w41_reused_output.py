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
    assert _restored_output(_stored_output(output)) == output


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
