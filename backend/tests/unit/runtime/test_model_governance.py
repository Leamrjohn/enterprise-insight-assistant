from datetime import datetime, timezone
from decimal import Decimal

import pytest
from app.core.gateway.local import LocalModelGateway
from app.core.settings import get_settings
from app.modules.runtime import model_governance
from app.modules.runtime.context.policies.unfinished_explanation import (
    UNFINISHED_EXPLANATION,
    UNFINISHED_EXPLANATION_MAX_CALLS,
)
from app.modules.runtime.model_governance import (
    ModelBudgetExceeded,
    estimate_chat_prompt_tokens,
    model_call_scope,
    model_node_scope,
    own_allowance_nodes,
    record_model_call,
    remaining_model_budget,
    reserve_local_resource_call,
    reserve_model_call,
    retry_round_fits,
)
from app.modules.workflow.audit.model_call import ModelCallRecord
from app.modules.workflow.lifecycle.model_budget import configured_model_budget


class FakeDb:
    def __init__(self, task) -> None:
        self.task = task
        self.records = []
        self.commits = 0

    def get(self, model, identity, **kwargs):
        if model is ModelCallRecord:
            return self.records[0] if self.records else None
        return self.task

    def add(self, record) -> None:
        self.records.append(record)

    def commit(self) -> None:
        self.commits += 1

    def refresh(self, value) -> None:
        return None

    def scalar(self, statement):
        return datetime(2040, 1, 1, tzinfo=timezone.utc)


class Task:
    id = 7
    status = "running"

    def __init__(self) -> None:
        self.model_policy_snapshot = {}
        self.model_budget_snapshot = {
            "max_calls": 1,
            "max_calls_per_node": 1,
            "max_total_tokens": 1000,
            "max_cost": "1.00",
            "max_repairs": 2,
        }
        self.model_budget_usage = {
            "calls": 0,
            "tokens": 0,
            "cost": "0.00",
            "calls_by_node": {},
        }


def test_chat_reservation_includes_system_user_and_message_framing() -> None:
    assert estimate_chat_prompt_tokens(len, "user", "system") == 18
    assert estimate_chat_prompt_tokens(len, "user", None) == 8


class Attempt:
    id = 9


@pytest.mark.parametrize("local_resource", [False, True])
def test_cancelled_task_cannot_reserve_another_model_call(local_resource) -> None:
    task = Task()
    task.status = "cancelled"
    db = FakeDb(task)
    with (
        model_call_scope(db, task=task, attempt=Attempt(), node_name="knowledge"),
        pytest.raises(RuntimeError, match="task cancelled"),
    ):
        if local_resource:
            reserve_local_resource_call(
                resource_kind="rerank", model_name="test-model", resource_usage={}
            )
        else:
            reserve_model_call(provider="local", model_name="local-simulator")
    assert db.records == []
    assert db.commits == 0
    assert task.model_budget_usage["calls"] == 0


def test_cancellation_does_not_discard_an_in_flight_call_settlement() -> None:
    task = Task()
    db = FakeDb(task)
    with model_call_scope(db, task=task, attempt=Attempt(), node_name="knowledge"):
        scope = reserve_model_call(provider="local", model_name="local-simulator")
        task.status = "cancelled"
        record_model_call(
            scope,
            provider="local",
            model_name="local-simulator",
            prompt_tokens=4,
            completion_tokens=2,
            result_category="success",
        )
    assert db.records[0].billing_status == "settled"
    assert task.model_budget_usage["tokens"] == 6


def test_fake_tasks_do_not_share_mutable_budget_state() -> None:
    first, second = Task(), Task()
    assert first.model_policy_snapshot is not second.model_policy_snapshot
    assert first.model_budget_snapshot is not second.model_budget_snapshot
    assert first.model_budget_usage is not second.model_budget_usage
    assert (
        first.model_budget_usage["calls_by_node"]
        is not second.model_budget_usage["calls_by_node"]
    )


def test_budget_is_reserved_before_gateway_request_and_audited_without_text() -> None:
    task = Task()
    db = FakeDb(task)
    with model_call_scope(db, task=task, attempt=Attempt(), node_name="planner"):
        result = LocalModelGateway().chat("sensitive customer details")

    assert result
    assert task.model_budget_usage["calls"] == 1
    assert len(db.records) == 1
    record = db.records[0]
    assert record.node_name == "planner"
    assert record.prompt_template_id.startswith("system-sha256:")
    assert len(record.prompt_hash) == 64
    assert record.model_parameters == {"json_mode": False}
    assert not hasattr(record, "prompt")
    assert not hasattr(record, "response")


def test_budget_exhaustion_stops_before_provider_call() -> None:
    task = Task()
    task.model_budget_usage = {"calls": 1, "calls_by_node": {"planner": 1}}
    db = FakeDb(task)

    with (
        model_call_scope(db, task=task, attempt=Attempt(), node_name="planner"),
        pytest.raises(ModelBudgetExceeded, match="budget exhausted"),
    ):
        reserve_model_call(provider="local", model_name="local-simulator")

    assert db.records == []


def test_prompt_token_and_repair_budgets_are_enforced_before_call() -> None:
    task = Task()
    task.model_budget_snapshot = {
        "max_calls": 3,
        "max_calls_per_node": 3,
        "max_total_tokens": 4,
        "max_cost": "1.00",
        "max_repairs": 0,
    }
    task.model_budget_usage = {"calls": 0, "tokens": 0, "cost": "0", "repairs": 0}
    db = FakeDb(task)

    with model_call_scope(db, task=task, attempt=Attempt(), node_name="data"):
        with pytest.raises(ModelBudgetExceeded, match="token budget"):
            reserve_model_call(
                provider="local",
                model_name="local-simulator",
                estimated_prompt_tokens=5,
            )
        with (
            model_node_scope("data", is_repair=True),
            pytest.raises(ModelBudgetExceeded, match="repair budget"),
        ):
            reserve_model_call(provider="local", model_name="local-simulator")


def test_output_reservation_stops_a_call_before_it_can_exceed_total_budget() -> None:
    task = Task()
    task.model_budget_snapshot = {
        "max_calls": 3,
        "max_calls_per_node": 3,
        "max_total_tokens": 7,
        "max_cost": "1.00",
        "max_repairs": 2,
    }
    task.model_budget_usage = {"calls": 0, "tokens": 0, "cost": "0", "repairs": 0}
    db = FakeDb(task)

    with (
        model_call_scope(db, task=task, attempt=Attempt(), node_name="planner"),
        pytest.raises(ModelBudgetExceeded, match="token budget"),
    ):
        reserve_model_call(
            provider="local",
            model_name="local-simulator",
            estimated_prompt_tokens=3,
            reserved_completion_tokens=5,
        )

    assert task.model_budget_usage["calls"] == 0
    assert task.model_budget_usage["tokens"] == 0


def test_actual_completion_reconciles_the_pre_reserved_output_allowance() -> None:
    task = Task()
    db = FakeDb(task)
    with model_call_scope(db, task=task, attempt=Attempt(), node_name="planner"):
        scope = reserve_model_call(
            provider="local",
            model_name="local-simulator",
            estimated_prompt_tokens=12,
            reserved_completion_tokens=20,
        )
        record_model_call(
            scope,
            provider="local",
            model_name="local-simulator",
            prompt_tokens=10,
            completion_tokens=7,
            result_category="success",
        )

    assert task.model_budget_usage["tokens"] == 17
    assert db.records[0].settled_at == datetime(2040, 1, 1, tzinfo=timezone.utc)


def test_transport_failure_keeps_reserved_prompt_tokens_charged() -> None:
    task = Task()
    db = FakeDb(task)
    with model_call_scope(db, task=task, attempt=Attempt(), node_name="planner"):
        scope = reserve_model_call(
            provider="local", model_name="local-simulator", estimated_prompt_tokens=12
        )
        record_model_call(
            scope,
            provider="local",
            model_name="local-simulator",
            result_category="retryable_error",
            error_code="provider_temporary_error",
        )

    assert task.model_budget_usage["tokens"] == 12


def test_paid_call_has_one_pre_request_id_and_settles_from_frozen_price() -> None:
    task = Task()
    task.model_policy_snapshot = {
        "model_pricing": {
            "version": "prices-2026-10-10",
            "entries": [
                {
                    "price_id": "openai-gpt-json",
                    "provider": "openai",
                    "model_name": "gpt-test",
                    "parameters": {"json_mode": True},
                    "prompt_per_1k": "0.01",
                    "completion_per_1k": "0.02",
                },
                {
                    "price_id": "deepseek-chat",
                    "provider": "deepseek",
                    "model_name": "deepseek-test",
                    "parameters": {},
                    "prompt_per_1k": "0.03",
                    "completion_per_1k": "0.04",
                },
            ],
        }
    }
    db = FakeDb(task)

    with model_call_scope(db, task=task, attempt=Attempt(), node_name="planner"):
        scope = reserve_model_call(
            provider="openai",
            model_name="gpt-test",
            estimated_prompt_tokens=20,
            reserved_completion_tokens=30,
            pricing_parameters={"json_mode": True},
        )
        assert scope is not None
        assert scope.model_call_id
        assert len(db.records) == 1
        assert db.records[0].billing_status == "reserved"
        assert db.records[0].pricing_key == "openai-gpt-json"
        assert isinstance(db.records[0].reserved_cost, Decimal)
        assert db.records[0].reserved_cost == Decimal("0.0008")
        record_model_call(
            scope,
            provider="openai",
            model_name="gpt-test",
            prompt_tokens=10,
            completion_tokens=5,
            result_category="success",
            model_parameters={"json_mode": True},
        )
        record_model_call(
            scope,
            provider="openai",
            model_name="gpt-test",
            prompt_tokens=10,
            completion_tokens=5,
            result_category="success",
            model_parameters={"json_mode": True},
        )

    record = db.records[0]
    assert len(db.records) == 1
    assert record.billing_status == "settled"
    assert isinstance(record.cost, Decimal)
    assert str(record.cost) == "0.00020"
    assert task.model_budget_usage["tokens"] == 15
    assert task.model_budget_usage["cost"] == "0.00020"
    assert task.model_budget_usage["reserved_cost"] == "0"


def test_timeout_is_unknown_not_a_zero_cost_settlement() -> None:
    task = Task()
    task.model_policy_snapshot = {
        "model_pricing": {
            "version": "prices-2026-10-10",
            "entries": [
                {
                    "price_id": "deepseek-chat",
                    "provider": "deepseek",
                    "model_name": "deepseek-test",
                    "parameters": {},
                    "prompt_per_1k": "0.03",
                    "completion_per_1k": "0.04",
                }
            ],
        }
    }
    db = FakeDb(task)

    with model_call_scope(db, task=task, attempt=Attempt(), node_name="planner"):
        scope = reserve_model_call(
            provider="deepseek",
            model_name="deepseek-test",
            estimated_prompt_tokens=20,
            reserved_completion_tokens=30,
        )
        record_model_call(
            scope,
            provider="deepseek",
            model_name="deepseek-test",
            result_category="retryable_error",
            error_code="provider_timeout",
        )

    record = db.records[0]
    assert record.billing_status == "unknown"
    assert record.cost is None
    assert task.model_budget_usage["tokens"] == 50
    assert task.model_budget_usage["cost"] == "0.00"
    assert task.model_budget_usage["reserved_cost"] == "0.0018"
    assert task.model_budget_usage["unknown_cost_calls"] == 1


def test_local_rerank_resource_has_a_durable_non_monetary_settlement() -> None:
    task = Task()
    db = FakeDb(task)

    with model_call_scope(db, task=task, attempt=Attempt(), node_name="knowledge"):
        scope = reserve_local_resource_call(
            resource_kind="rerank",
            model_name="local-reranker",
            resource_usage={"candidate_count": 10, "question_characters": 12},
        )
        record_model_call(
            scope,
            provider="local",
            model_name="local-reranker",
            duration_ms=17.4,
            result_category="success",
            resource_usage={"candidate_count": 10, "question_characters": 12},
        )

    record = db.records[0]
    assert record.model_call_id
    assert record.charge_kind == "local_resource"
    assert record.billing_status == "settled"
    assert record.cost == 0
    assert record.resource_usage == {"candidate_count": 10, "question_characters": 12}
    assert task.model_budget_usage["calls"] == 0


def test_an_own_allowance_call_keeps_its_request_fingerprint(monkeypatch) -> None:
    """Issue #324: the allowance's budget key once took the fingerprint's place."""
    monkeypatch.setattr(
        model_governance, "_idempotency_key", lambda *_a, **_k: "fingerprint"
    )
    monkeypatch.setattr(
        model_governance, "_interrupted_run_answer", lambda _scope, _key: None
    )
    task = Task()
    task.model_budget_snapshot["semantic_review_max_calls"] = 1
    db = FakeDb(task)
    with model_call_scope(
        db, task=task, attempt=Attempt(), node_name="semantic_review"
    ):
        reserve_model_call(provider="local", model_name="m")
        with pytest.raises(ModelBudgetExceeded, match="semantic review budget"):
            reserve_model_call(provider="local", model_name="m")
    assert [record.idempotency_key for record in db.records] == ["fingerprint"]


def test_unfinished_explanation_allowance_is_isolated_from_shared_work_tokens() -> None:
    """Issue #325: explanation reserves its own call + token pool without inflating
    work max_total_tokens, remaining_model_budget or retry_round_fits."""
    settings = get_settings()
    off_budget = configured_model_budget(settings, unfinished_explanation=False)
    on_budget = configured_model_budget(settings, unfinished_explanation=True)

    assert "unfinished_explanation_max_calls" not in off_budget
    assert "unfinished_explanation_max_tokens" not in off_budget
    assert on_budget["max_calls"] == off_budget["max_calls"]
    assert on_budget["max_total_tokens"] == off_budget["max_total_tokens"]
    assert (
        on_budget["unfinished_explanation_max_calls"]
        == UNFINISHED_EXPLANATION_MAX_CALLS
    )
    assert on_budget["unfinished_explanation_max_tokens"] == (
        UNFINISHED_EXPLANATION_MAX_CALLS
        * (UNFINISHED_EXPLANATION.budget_tokens + settings.llm_max_output_tokens)
    )
    assert UNFINISHED_EXPLANATION.node in own_allowance_nodes(on_budget)

    task = Task()
    task.active_execution_id = 9  # type: ignore[attr-defined]
    attempt = Attempt()
    attempt.execution_id = 9  # type: ignore[attr-defined]
    task.model_policy_snapshot = {
        "model_pricing": {
            "version": "prices-test",
            "entries": [
                {
                    "price_id": "deepseek-m",
                    "provider": "deepseek",
                    "model_name": "m",
                    "parameters": {},
                    "prompt_per_1k": "0.01",
                    "completion_per_1k": "0.02",
                },
                {
                    "price_id": "minimax-m2",
                    "provider": "minimax",
                    "model_name": "m2",
                    "parameters": {},
                    "prompt_per_1k": "0.01",
                    "completion_per_1k": "0.02",
                },
            ],
        }
    }
    task.model_budget_snapshot = {
        "max_calls": 2,
        "max_calls_per_node": 2,
        "max_total_tokens": 100,
        "max_cost": "1.00",
        "max_repairs": 0,
        "unfinished_explanation_max_calls": 2,
        "unfinished_explanation_max_tokens": 400,
    }
    db = FakeDb(task)
    db.add = lambda record: (  # type: ignore[method-assign]
        setattr(record, "id", len(db.records) + 1),
        db.records.append(record),
    )
    db.get = lambda model, identity, **kw: (  # type: ignore[method-assign]
        db.records[-1] if model is ModelCallRecord else task
    )

    with model_call_scope(db, task=task, attempt=attempt, node_name="planner"):
        # Work path sees only max_total_tokens=100, never explanation's 400.
        assert remaining_model_budget() == (2, 100)
        assert not retry_round_fits({"planner": 1}, 101)
        scope = reserve_model_call(
            provider="deepseek",
            model_name="m",
            estimated_prompt_tokens=60,
            reserved_completion_tokens=40,
        )
        record_model_call(
            scope,
            provider="deepseek",
            model_name="m",
            prompt_tokens=70,
            completion_tokens=30,
            result_category="success",
        )
        assert remaining_model_budget() == (1, 0)
        assert not retry_round_fits({"planner": 1}, 1)
        with pytest.raises(ModelBudgetExceeded, match="model token budget exhausted"):
            reserve_model_call(
                provider="deepseek",
                model_name="m",
                estimated_prompt_tokens=1,
            )

        # Even with 0 work tokens left, unfinished_explanation uses its own pool
        # across a timed-out primary call + a settled fallback call.
        with model_node_scope(UNFINISHED_EXPLANATION.node):
            primary_scope = reserve_model_call(
                provider="deepseek",
                model_name="m",
                estimated_prompt_tokens=100,
                reserved_completion_tokens=80,
            )
            record_model_call(
                primary_scope,
                provider="deepseek",
                model_name="m",
                result_category="retryable_error",
                error_code="provider_timeout",
            )
            fallback_scope = reserve_model_call(
                provider="minimax",
                model_name="m2",
                estimated_prompt_tokens=100,
                reserved_completion_tokens=80,
            )
            record_model_call(
                fallback_scope,
                provider="minimax",
                model_name="m2",
                prompt_tokens=90,
                completion_tokens=30,
                result_category="success",
            )
            with pytest.raises(
                ModelBudgetExceeded, match="unfinished explanation budget exhausted"
            ):
                reserve_model_call(
                    provider="minimax", model_name="m2", estimated_prompt_tokens=1
                )

        # Shared work tokens are still 100/100; total audit tokens reflect all 400.
        assert remaining_model_budget() == (1, 0)
        assert not retry_round_fits({"planner": 1}, 1)
        assert task.model_budget_usage["tokens"] == 400
        assert task.model_budget_usage["tokens_by_node"] == {
            UNFINISHED_EXPLANATION.node: 300
        }
