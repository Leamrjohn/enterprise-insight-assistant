"""#313: an optional call inside a node is sized by this task's own calls, if larger."""

import pytest
from app.core.settings import get_settings
from app.modules.analysis.agent_protocol import AgentInput, AgentOutput
from app.modules.analysis.data import data_agent
from app.modules.runtime import model_governance
from app.modules.runtime.model_governance import CallSizes, extra_calls_fit

ROUND = {"data": 2, "reviewer": 1}
OUTPUT = 1024


@pytest.fixture
def asked(monkeypatch):
    """What extra_calls_fit asks the budget for, given the task's calls so far."""

    def run(sizes: dict[str, CallSizes], *, on: bool = True) -> int:
        seen = []
        settings = get_settings().model_copy(
            update={
                "retry_estimate_from_usage_enabled": on,
                "llm_max_output_tokens": OUTPUT,
            }
        )
        monkeypatch.setattr(model_governance, "runtime_settings", lambda: settings)
        monkeypatch.setattr(model_governance, "get_settings", lambda: settings)
        monkeypatch.setattr(model_governance, "task_call_sizes", lambda: sizes)
        monkeypatch.setattr(
            model_governance,
            "retry_round_fits",
            lambda needed, tokens: seen.append((needed, tokens)),
        )
        extra_calls_fit(ROUND, 8_000)
        [(needed, tokens)] = seen
        assert needed == ROUND
        return tokens

    return run


def test_off_asks_for_the_fixed_number(asked) -> None:
    assert asked({"data": CallSizes(1, 9000, 0)}, on=False) == 8_000


def test_large_calls_need_more_and_an_unseen_node_takes_the_table(asked) -> None:
    assert asked({"data": CallSizes(1, 6000, 0)}) == 2 * 6000 + 3200 + OUTPUT


def test_small_calls_never_need_less_than_the_fixed_number(asked) -> None:
    small = {"data": CallSizes(1, 500, 0), "reviewer": CallSizes(1, 500, 0)}
    assert asked(small) == 8_000


def test_the_last_call_must_fit_as_reserved(asked) -> None:
    assert asked({"data": CallSizes(1, 6000, 2000)}) == 2 * 6000 + 3200 + 2000


@pytest.mark.parametrize(
    "route, needs",
    [
        ("data_only", (ROUND, 8_000)),
        ("hybrid", ({**ROUND, "knowledge": 2}, 12_600)),
    ],
)
def test_without_budget_the_columns_are_not_rewritten(monkeypatch, route, needs):
    asked = []
    monkeypatch.setattr(
        data_agent, "extra_calls_fit", lambda *needed: asked.append(needed)
    )
    first = AgentOutput(success=False, error_code="invalid_result_shape")
    kept = data_agent.DataAgent()._repair_columns(
        AgentInput(question="销售额", user_id=1, context={"plan": {"route": route}}),
        first,
        None,  # type: ignore[arg-type]
    )
    assert kept is first and asked == [needs]
