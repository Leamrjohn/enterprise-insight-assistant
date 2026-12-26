"""W3-2: main, small and check models; a tier's failure goes to the main model."""

import json
from importlib import import_module
from pkgutil import iter_modules
from types import SimpleNamespace

import pytest
from app.core.config.catalog import EXAMPLE_VALUES
from app.core.config.model import ModelConfig
from app.core.exceptions import RetryableModelError
from app.core.gateway.deepseek import DeepSeekGateway
from app.core.gateway.fallback import FallbackModelGateway
from app.core.gateway.minimax import MiniMaxGateway
from app.core.settings import get_settings
from app.modules.runtime import model_governance, model_tiers
from app.modules.runtime.context import policies
from app.modules.runtime.context.engine import ContextPolicy
from app.modules.runtime.context.policies.planner import PLANNER
from app.modules.runtime.context.policies.review import REVIEW_SQL
from app.modules.runtime.context.policies.state_extract import STATE_EXTRACT
from app.modules.runtime.context.policies.summary import SUMMARY
from app.modules.runtime.context.policies.support import SUPPORT
from app.modules.runtime.model_governance import (
    ModelBudgetExceeded,
    ModelCallCancelled,
    model_call_scope,
    recorded_answer_scope,
    reserve_model_call,
    tier_fallback_scope,
)
from app.modules.runtime.model_tiers import TieredGateway, gateway_for
from celery.exceptions import SoftTimeLimitExceeded
from httpx import Request, Response
from openai import APIStatusError, APITimeoutError, NotFoundError
from tests.unit.runtime.test_p1a_retry_and_cost import _FakeLedgerDb, _ledger_task

MINIMAX = "minimax:MiniMax-M3.1-Flash"
PRICES = {
    "model_price_table_version": EXAMPLE_VALUES["MODEL_PRICE_TABLE_VERSION"],
    "model_price_table": json.loads(EXAMPLE_VALUES["MODEL_PRICE_TABLE"]),
}
REQUEST = Request("POST", "https://example.invalid/chat/completions")


def _status(kind, code: int):
    return kind("failed", response=Response(code, request=REQUEST), body=None)


def _reply(text: str):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=text))],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
    )


class _Client:
    """An OpenAI client that answers, or raises, what it was given."""

    def __init__(self, *outcomes) -> None:
        self.outcomes = list(outcomes)
        self.requests: list[dict] = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **request):
        self.requests.append(request)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return _reply(outcome)


@pytest.fixture
def tiers(monkeypatch):
    """A main DeepSeek gateway and a task that froze MiniMax for both tiers."""
    monkeypatch.setenv("LLM_PROVIDER", "deepseek")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-deepseek")
    monkeypatch.setenv("MINIMAX_API_KEY", "test-minimax")
    monkeypatch.setenv("LLM_MODEL", "deepseek-v4-flash")
    monkeypatch.setenv("LLM_SMALL_MODEL", MINIMAX)
    monkeypatch.setenv("LLM_CHECK_MODEL", MINIMAX)
    for name in ("MODEL_PRICE_TABLE_VERSION", "MODEL_PRICE_TABLE"):
        monkeypatch.setenv(name, EXAMPLE_VALUES[name])
    get_settings.cache_clear()
    model_tiers._tier_gateway.cache_clear()
    model_tiers._paused_until.clear()
    task = _ledger_task()
    task.model_policy_snapshot["tier_models"] = {"small": MINIMAX, "check": MINIMAX}
    task.model_budget_snapshot["state_extract_max_calls"] = 1
    db = _FakeLedgerDb(task)
    main = DeepSeekGateway(sleeper=lambda _s: None)

    def run(tier_client, main_client=None, *, policy=STATE_EXTRACT, gateway=None):
        main.client = main_client or _Client()
        model_tiers._tier_gateway(MINIMAX).client = tier_client
        with model_call_scope(
            db, task=task, attempt=SimpleNamespace(id=1), node_name=policy.node
        ):
            return gateway_for(policy, gateway or main).chat("问", "规", json_mode=True)

    yield SimpleNamespace(run=run, task=task, db=db, main=main)
    get_settings.cache_clear()
    model_tiers._tier_gateway.cache_clear()
    model_tiers._paused_until.clear()


def test_each_policy_names_its_tier() -> None:
    found = {
        value.node: value.tier
        for module in iter_modules(policies.__path__)
        for value in vars(import_module(f"{policies.__name__}.{module.name}")).values()
        if isinstance(value, ContextPolicy)
    }
    not_main = {node: tier for node, tier in found.items() if tier != "main"}

    assert len(found) > len(not_main)
    assert not_main == {
        STATE_EXTRACT.node: "small",
        SUMMARY.node: "small",
        SUPPORT.node: "check",
    }


def test_checks_see_no_history_and_no_memory() -> None:
    for policy in (SUPPORT, REVIEW_SQL):
        assert not [n for n in policy.sections if "history" in n or "memor" in n]


def test_the_tier_model_answers_and_the_ledger_says_so(tiers) -> None:
    tier, main = _Client('{"a":1}'), _Client()

    assert tiers.run(tier, main) == '{"a":1}'
    assert main.requests == []
    [record] = tiers.db.records
    assert (record.provider, record.billing_status) == ("minimax", "settled")


@pytest.mark.parametrize(
    "failure",
    [
        APITimeoutError(request=REQUEST),
        _status(NotFoundError, 404),
        _status(APIStatusError, 402),  # the gateway passes this one on unwrapped
        UnicodeEncodeError("ascii", "密钥", 0, 2, "ordinal not in range"),
        "```json {}```",
    ],
    ids=["timeout", "unknown model", "no balance", "unsendable key", "not json"],
)
def test_any_tier_failure_goes_to_the_main_model_once(tiers, failure) -> None:
    tier, main = _Client(failure), _Client("{}", "{}")

    assert tiers.run(tier, main) == "{}"
    # One extraction is allowed; the redo is the one call over it.
    assert [r.provider for r in tiers.db.records] == ["minimax", "deepseek"]
    assert tier.requests[0]["timeout"] == model_tiers.TIER_TIMEOUT_SECONDS

    # The failing model is left alone for a while, so no later answer pays for it.
    tiers.task.model_budget_usage["calls_by_node"] = {}
    assert tiers.run(tier, _Client("{}")) == "{}"
    assert len(tier.requests) == 1


@pytest.mark.parametrize(
    "stop",
    [
        SoftTimeLimitExceeded(),
        ModelCallCancelled("cancelled"),
        ModelBudgetExceeded("spent"),
    ],
)
def test_what_must_end_the_call_is_not_redone(tiers, stop) -> None:
    main = _Client()
    with pytest.raises(type(stop)):
        tiers.run(_Client(stop), main)
    assert main.requests == []
    assert model_tiers._paused_until == {}


def test_the_main_model_gets_only_the_time_that_is_left(tiers, monkeypatch) -> None:
    clock = [1000.0]
    monkeypatch.setattr(model_tiers.time, "monotonic", lambda: clock[0])

    class Slow(_Client):
        def _create(self, **request):
            clock[0] += self.seconds
            return super()._create(**request)

    slow = Slow(APITimeoutError(request=REQUEST))
    slow.seconds = 45
    main = _Client("{}")
    tiers.run(slow, main)
    assert main.requests[0]["timeout"] == 15

    model_tiers._paused_until.clear()
    tiers.task.model_budget_usage["calls_by_node"] = {}
    slow = Slow(APITimeoutError(request=REQUEST))
    slow.seconds = 60
    main = _Client("{}")
    with pytest.raises(RetryableModelError):
        tiers.run(slow, main)
    assert main.requests == []


def test_a_redelivered_call_cannot_use_the_extra_try(tiers) -> None:
    def reserve() -> None:
        reserve_model_call(provider="deepseek", model_name="deepseek-v4-flash")

    with model_call_scope(
        tiers.db,
        task=tiers.task,
        attempt=SimpleNamespace(id=1),
        node_name=STATE_EXTRACT.node,
    ):
        reserve()  # the tier's model, then the worker dies
        with pytest.raises(ModelBudgetExceeded):
            reserve()
        with tier_fallback_scope():
            reserve()
            with pytest.raises(ModelBudgetExceeded):
                reserve()
        # A task without the allowance still never extracts.
        del tiers.task.model_budget_snapshot["state_extract_max_calls"]
        tiers.task.model_budget_usage["calls_by_node"] = {}
        with tier_fallback_scope(), pytest.raises(ModelBudgetExceeded):
            reserve()


@pytest.fixture
def rerun(tiers, monkeypatch):
    """The rerun of a crashed step: it may look up the answers in the ledger."""
    tiers.task.company_id = None
    monkeypatch.setattr(
        model_governance,
        "_idempotency_key",
        lambda _scope, *, provider, **_request: provider,
    )
    monkeypatch.setattr(
        model_governance,
        "_interrupted_run_answer",
        lambda _scope, key: next(
            (
                record
                for record in tiers.db.records
                if (record.idempotency_key, record.result_category) == (key, "success")
            ),
            None,
        ),
    )
    monkeypatch.setattr(
        model_governance, "append_workflow_event", lambda *_args, **_event: None
    )

    def run(tier, main):
        model_tiers._paused_until.clear()  # a new process knows of no pause
        return tiers.run(tier, main)

    return run


def test_a_rerun_takes_the_answer_the_main_model_was_paid_for(tiers, rerun) -> None:
    """Issue #331: the tier's call is spent, but the main model had answered."""
    tiers.run(_Client(APITimeoutError(request=REQUEST)), _Client('{"a":1}'))
    spent = dict(tiers.task.model_budget_usage)

    tier, main = _Client(), _Client()
    assert rerun(tier, main) == '{"a":1}'
    assert tier.requests == main.requests == []
    assert len(tiers.db.records) == 2
    assert tiers.task.model_budget_usage == spent
    assert model_tiers._paused_until == {}  # the tier's model did not fail


def test_a_refused_tier_never_buys_an_answer_from_the_main_model(
    tiers, rerun, monkeypatch
) -> None:
    # Only the tier's own estimate is over the limit: the main model could pay.
    monkeypatch.setattr(
        model_tiers._tier_gateway(MINIMAX), "count_tokens", lambda _text: 10**6
    )
    tier, main = _Client(), _Client("{}")
    with pytest.raises(ModelBudgetExceeded, match="token budget exhausted"):
        rerun(tier, main)
    assert tier.requests == main.requests == []
    assert tiers.db.records == []


def test_only_a_recorded_answer_means_no_call_even_outside_a_task(tiers) -> None:
    tiers.main.client = _Client("{}")
    with recorded_answer_scope(), pytest.raises(ModelBudgetExceeded):
        tiers.main.chat("问")
    assert tiers.main.client.requests == []


def _chosen(tiers, policy=SUPPORT, main=None):
    main = main or tiers.main
    with model_call_scope(
        tiers.db, task=tiers.task, attempt=SimpleNamespace(id=1), node_name="n"
    ):
        return gateway_for(policy, main), main


def test_the_main_model_stays_wherever_no_tier_applies(tiers, monkeypatch) -> None:
    chosen, _ = _chosen(tiers)
    assert isinstance(chosen, TieredGateway)
    # Under a fallback pair the redo goes to its primary, which takes a time limit.
    pair = FallbackModelGateway(primary=tiers.main, fallback=MiniMaxGateway())
    chosen, _ = _chosen(tiers, main=pair)
    assert isinstance(chosen, TieredGateway) and chosen.main is tiers.main

    assert gateway_for(SUPPORT, tiers.main) is tiers.main  # no task
    chosen, main = _chosen(tiers, policy=PLANNER)
    assert chosen is main
    # The simulator, OpenAI and replays take no time limit per call.
    chosen, main = _chosen(tiers, main=SimpleNamespace(chat=None))
    assert chosen is main

    monkeypatch.setattr(get_settings(), "minimax_api_key", None)
    model_tiers._tier_gateway.cache_clear()
    chosen, main = _chosen(tiers)
    assert chosen is main


def test_only_what_the_task_froze_and_the_setting_still_names(
    tiers, monkeypatch
) -> None:
    monkeypatch.setattr(get_settings(), "llm_check_model", "")
    chosen, main = _chosen(tiers)
    assert chosen is main
    monkeypatch.setattr(get_settings(), "llm_check_model", MINIMAX)
    del tiers.task.model_policy_snapshot["tier_models"]
    chosen, main = _chosen(tiers)
    assert chosen is main


@pytest.mark.parametrize(
    "values",
    [
        {"llm_small_model": "MiniMax-M3.1-Flash"},
        {"llm_small_model": "openai:gpt"},
        {"llm_small_model": "minimax:"},
        {"llm_small_model": "minimax:unpriced"},
        {"llm_small_model": MINIMAX, "model_price_table": []},
        {"llm_check_model": "deepseek:deepseek-v4-flash"},
        {
            "llm_provider": "litellm",
            "llm_check_model": "litellm:analysis-default",
        },
    ],
)
def test_a_wrong_tier_model_stops_the_start(values) -> None:
    with pytest.raises(ValueError, match="LLM_(SMALL|CHECK)_MODEL"):
        ModelConfig(**{**PRICES, **values})


def test_tier_models_are_off_by_default_and_accept_proxy_groups() -> None:
    assert ModelConfig().tier_models() == {}
    config = ModelConfig(
        llm_provider="litellm", llm_check_model="litellm:analysis-fallback"
    )
    assert config.tier_models() == {"check": "litellm:analysis-fallback"}
