"""P1b unit & Postgres tests: stateless LiteLLMGateway, actual-model pricing, and monthly tenant budget."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml
from app.core.config.catalog import EXAMPLE_VALUES
from app.core.exceptions import PermanentModelError
from app.core.gateway.factory import get_model_gateway
from app.core.gateway.litellm import LiteLLMGateway
from app.core.settings import get_settings
from app.modules.organizations.models import Company
from app.modules.runtime.model_governance import (
    ModelBudgetExceeded,
    model_call_scope,
    reserve_model_call,
)
from app.modules.workflow.audit.model_call import ModelCallRecord
from app.modules.workflow.lifecycle.execution import claim_execution
from app.modules.workflow.models import AnalysisTask

REPO_ROOT = Path(__file__).resolve().parents[4]


class _FakeLedgerDb:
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


def _frozen_task() -> SimpleNamespace:
    return SimpleNamespace(
        id=101,
        company_id=None,
        status="running",
        model_policy_snapshot={
            "primary_model": "litellm:analysis-default",
            "fallback_models": [],
            "timeout_seconds": 30,
            "max_output_tokens": 512,
            "max_attempts": 1,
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
            "unknown_cost_calls": 0,
            "calls_by_node": {},
        },
    )


# ---------------------------------------------------------------------------
# 1. LiteLLMGateway config, factory wiring, and ops/litellm/config.yaml
# ---------------------------------------------------------------------------


def test_litellm_gateway_requires_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LITELLM_API_KEY", "")  # unset would fall back to backend/.env
    get_settings.cache_clear()
    try:
        with pytest.raises(PermanentModelError, match="LITELLM_API_KEY"):
            LiteLLMGateway()
    finally:
        get_settings.cache_clear()


def test_factory_returns_litellm_gateway_directly_without_fallback_wrapper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "litellm")
    monkeypatch.setenv("LITELLM_API_KEY", "sk-test-litellm")
    monkeypatch.setenv("LITELLM_BASE_URL", "http://litellm:4000/v1")
    monkeypatch.setenv("LITELLM_MODEL_GROUP", "analysis-default")
    monkeypatch.setenv("MINIMAX_API_KEY", "test-minimax")
    get_settings.cache_clear()
    get_model_gateway.cache_clear()
    try:
        gw = get_model_gateway()
        assert isinstance(gw, LiteLLMGateway)
        assert gw.provider_name == "litellm"
        assert gw.model_name == "analysis-default"
        assert gw.transient_max_retries == 0
    finally:
        get_model_gateway.cache_clear()
        get_settings.cache_clear()


def test_litellm_config_yaml_defines_stateless_fallback_and_60s_cap() -> None:
    config = yaml.safe_load(
        (REPO_ROOT / "ops" / "litellm" / "config.yaml").read_text(encoding="utf-8")
    )
    by_name = {
        entry["model_name"]: entry["litellm_params"] for entry in config["model_list"]
    }
    assert by_name["analysis-default"]["model"] == "deepseek/deepseek-v4-flash"
    assert by_name["analysis-fallback"]["model"] == "openai/MiniMax-M3.1-Flash"
    router = config["router_settings"]
    assert router["allowed_fails"] >= 1
    assert router["cooldown_time"] >= 30
    fallback = by_name["analysis-fallback"]
    # router num_retries also applies to the fallback unless it sets its own (drill: 74s).
    fallback_retries = fallback.get("num_retries", router["num_retries"])
    assert fallback_retries == 0
    worst_case_seconds = (
        by_name["analysis-default"]["timeout"] * (1 + router["num_retries"])
        + router["retry_after"]
        + fallback["timeout"] * (1 + fallback_retries)
    )
    assert worst_case_seconds < config["litellm_settings"]["request_timeout"] < 60
    assert config["general_settings"]["store_model_in_db"] is False


# ---------------------------------------------------------------------------
# 2. Actual executed response.model pricing & unlisted model -> unknown
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("served_model", "expected_provider", "expected_model", "expected_cost"),
    [
        (
            "deepseek/deepseek-v4-flash",
            "deepseek",
            "deepseek-v4-flash",
            Decimal("0.0009"),
        ),
        (
            "MiniMax-M3.1-Flash-2026",
            "minimax",
            "MiniMax-M3.1-Flash",
            Decimal("0.00045"),
        ),
    ],
)
def test_litellm_settles_at_actual_executed_model_price(
    monkeypatch: pytest.MonkeyPatch,
    served_model: str,
    expected_provider: str,
    expected_model: str,
    expected_cost: Decimal,
) -> None:
    monkeypatch.setenv("LITELLM_API_KEY", "sk-test-litellm")
    monkeypatch.setenv("LITELLM_MODEL_GROUP", "analysis-default")
    get_settings.cache_clear()
    try:
        gw = LiteLLMGateway()
        response = SimpleNamespace(
            model=served_model,
            choices=[
                SimpleNamespace(
                    finish_reason="stop",
                    message=SimpleNamespace(content="回答"),
                )
            ],
            usage=SimpleNamespace(prompt_tokens=1000, completion_tokens=500),
        )
        create = Mock(return_value=response)
        monkeypatch.setattr(
            gw,
            "client",
            SimpleNamespace(
                chat=SimpleNamespace(completions=SimpleNamespace(create=create))
            ),
        )
        task = _frozen_task()
        db = _FakeLedgerDb(task)
        with model_call_scope(
            db,  # type: ignore[arg-type]
            task=task,  # type: ignore[arg-type]
            attempt=SimpleNamespace(id=1),  # type: ignore[arg-type]
            node_name="planner",
        ):
            assert gw.chat("华东销售额") == "回答"

        # No DeepSeek-only extra_body is sent through LiteLLM group requests, and
        # client timeout stays at MAX_LLM_TIMEOUT_SECONDS (60s) even when the
        # task snapshot carries 30s, so Proxy's primary+retry+fallback (<=56s) completes.
        assert "extra_body" not in create.call_args.kwargs
        assert create.call_args.kwargs["timeout"] == 60
        rec = db.records[0]
        assert rec.provider == expected_provider
        assert rec.model_name == expected_model
        assert rec.billing_status == "settled"
        assert rec.cost == expected_cost
        assert task.model_budget_usage["unknown_cost_calls"] == 0
        assert Decimal(task.model_budget_usage["cost"]) == expected_cost
        assert Decimal(task.model_budget_usage["reserved_cost"]) == Decimal(0)
    finally:
        get_settings.cache_clear()


def test_litellm_unlisted_response_model_stays_unknown_never_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LITELLM_API_KEY", "sk-test-litellm")
    monkeypatch.setenv("LITELLM_MODEL_GROUP", "analysis-default")
    get_settings.cache_clear()
    try:
        gw = LiteLLMGateway()
        response = SimpleNamespace(
            model="mystery-vendor/unpriced-model-99",
            choices=[
                SimpleNamespace(
                    finish_reason="stop",
                    message=SimpleNamespace(content="回答"),
                )
            ],
            usage=SimpleNamespace(prompt_tokens=1000, completion_tokens=500),
        )
        monkeypatch.setattr(
            gw,
            "client",
            SimpleNamespace(
                chat=SimpleNamespace(
                    completions=SimpleNamespace(create=Mock(return_value=response))
                )
            ),
        )
        task = _frozen_task()
        db = _FakeLedgerDb(task)
        with model_call_scope(
            db,  # type: ignore[arg-type]
            task=task,  # type: ignore[arg-type]
            attempt=SimpleNamespace(id=1),  # type: ignore[arg-type]
            node_name="planner",
        ):
            assert gw.chat("华东销售额") == "回答"

        rec = db.records[0]
        assert rec.model_name == "mystery-vendor/unpriced-model-99"
        assert rec.billing_status == "unknown"
        assert rec.cost is None
        assert task.model_budget_usage["unknown_cost_calls"] == 1
        assert Decimal(task.model_budget_usage["reserved_cost"]) > Decimal(0)
    finally:
        get_settings.cache_clear()


# ---------------------------------------------------------------------------
# 3. Platform-DB per-company monthly budget enforcement (real Postgres)
# ---------------------------------------------------------------------------


def test_company_monthly_budget_blocks_overspend_and_isolates_companies_and_months(
    db_session, test_user, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COMPANY_MONTHLY_MODEL_MAX_COST", "0.05")
    get_settings.cache_clear()
    try:
        company_a = Company(name="P1b Company A")
        company_b = Company(name="P1b Company B")
        db_session.add_all([company_a, company_b])
        db_session.flush()

        pricing_snapshot = {
            "primary_model": "deepseek:deepseek-v4-flash",
            "fallback_models": [],
            "timeout_seconds": 30,
            "max_output_tokens": 512,
            "max_attempts": 1,
            "model_pricing": {
                "version": EXAMPLE_VALUES["MODEL_PRICE_TABLE_VERSION"],
                "entries": json.loads(EXAMPLE_VALUES["MODEL_PRICE_TABLE"]),
            },
        }
        budget_snapshot = {
            "max_calls": 10,
            "max_calls_per_node": 10,
            "max_total_tokens": 50000,
            "max_cost": "1.00",
            "max_repairs": 2,
        }

        def _make_task(company_id: int) -> AnalysisTask:
            t = AnalysisTask(
                user_id=test_user.id,
                company_id=company_id,
                question="月度预算测试",
                status="queued",
                stage="queued",
                model_policy_snapshot=pricing_snapshot,
                model_budget_snapshot=budget_snapshot,
                model_budget_usage={
                    "calls": 0,
                    "tokens": 0,
                    "cost": "0.00",
                    "reserved_cost": "0.00",
                    "unknown_cost_calls": 0,
                    "calls_by_node": {},
                },
            )
            db_session.add(t)
            db_session.flush()
            return t

        task_a = _make_task(company_a.id)
        task_b = _make_task(company_b.id)
        exec_a = claim_execution(
            db_session, task_id=task_a.id, celery_task_id="ca", worker_id="w1"
        )
        exec_b = claim_execution(
            db_session, task_id=task_b.id, celery_task_id="cb", worker_id="w1"
        )
        assert exec_a is not None and exec_b is not None

        now = datetime.now(timezone.utc)
        last_month = now.replace(day=1) - timedelta(days=2)

        # Previous month's $10 spend for Company A must NOT block current month.
        db_session.add(
            ModelCallRecord(
                task_id=task_a.id,
                execution_attempt_id=exec_a.attempt.id,
                node_name="planner",
                provider="deepseek",
                model_name="deepseek-v4-flash",
                billing_status="settled",
                cost=Decimal("10.00"),
                result_category="success",
                created_at=last_month,
            )
        )
        # Current month $0.0499 spend for Company A (limit is $0.05).
        db_session.add(
            ModelCallRecord(
                task_id=task_a.id,
                execution_attempt_id=exec_a.attempt.id,
                node_name="planner",
                provider="deepseek",
                model_name="deepseek-v4-flash",
                billing_status="settled",
                cost=Decimal("0.0499"),
                result_category="success",
                created_at=now,
            )
        )
        db_session.commit()

        # Company A's next call (~$0.0006 reservation) exceeds $0.05 -> blocked!
        with (
            model_call_scope(
                db_session,
                task=task_a,
                attempt=exec_a.attempt,
                node_name="planner",
            ),
            pytest.raises(
                ModelBudgetExceeded, match="company monthly model cost budget exhausted"
            ),
        ):
            reserve_model_call(
                provider="deepseek",
                model_name="deepseek-v4-flash",
                estimated_prompt_tokens=100,
                reserved_completion_tokens=500,
            )

        # Company B has $0 spend this month -> allowed!
        with model_call_scope(
            db_session,
            task=task_b,
            attempt=exec_b.attempt,
            node_name="planner",
        ):
            reserved = reserve_model_call(
                provider="deepseek",
                model_name="deepseek-v4-flash",
                estimated_prompt_tokens=100,
                reserved_completion_tokens=500,
            )
            assert reserved is not None
    finally:
        get_settings.cache_clear()
