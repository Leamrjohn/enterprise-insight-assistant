"""P1a-1 unit tests: error-to-cost taxonomy, gateway single retry, node retry removal, and wall limits."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from app.core.config.catalog import EXAMPLE_VALUES
from app.core.exceptions import PermanentModelError, RetryableModelError
from app.core.gateway.base import ModelGateway
from app.core.gateway.deepseek import DeepSeekGateway, classify_provider_error_code
from app.core.gateway.fallback import FallbackModelGateway
from app.core.gateway.minimax import MiniMaxGateway
from app.core.settings import EXECUTION_LEASE_SECONDS, get_settings
from app.modules.analysis.agent_protocol import AgentInput
from app.modules.analysis.data.data_agent import DataAgent
from app.modules.analysis.planner.planning import PlanningService
from app.modules.reporting.semantic_review_service import SemanticReviewService
from app.modules.runtime.model_governance import model_call_scope
from app.modules.runtime.tool_loop import LoopLimits, _call_model
from app.modules.workflow.audit.model_call import ModelCallRecord
from app.modules.workflow.lifecycle.execution import (
    execution_wall_seconds,
    task_execution_exhaustion_reason,
)
from httpx import Request, Response
from openai import (
    APIConnectionError,
    APITimeoutError,
    BadRequestError,
    InternalServerError,
    RateLimitError,
)


def _request() -> Request:
    return Request("POST", "https://api.deepseek.com/chat/completions")


def _with_cause(outer: Exception, inner: Exception) -> Exception:
    outer.__cause__ = inner
    return outer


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


def _ledger_task(max_calls: int = 4) -> SimpleNamespace:
    return SimpleNamespace(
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
            "max_calls": max_calls,
            "max_calls_per_node": max_calls,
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
# 1. Provider error classification & zero-cost vs unknown settlement
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("exc", "expected_code", "expected_billing", "expected_unknown"),
    [
        (
            RateLimitError(
                "429", response=Response(429, request=_request()), body=None
            ),
            "provider_rate_limited",
            "settled",
            0,
        ),
        (
            _with_cause(
                APIConnectionError(request=_request()),
                httpx.ConnectError("refused"),
            ),
            "provider_connection_failed",
            "settled",
            0,
        ),
        (
            _with_cause(
                APITimeoutError(request=_request()),
                httpx.ConnectTimeout("connect timeout"),
            ),
            "provider_connection_failed",
            "settled",
            0,
        ),
        (
            _with_cause(
                APIConnectionError(request=_request()),
                httpx.ReadError("reset after send"),
            ),
            "provider_connection_interrupted",
            "unknown",
            1,
        ),
        (
            _with_cause(
                APIConnectionError(request=_request()),
                httpx.RemoteProtocolError("peer closed"),
            ),
            "provider_connection_interrupted",
            "unknown",
            1,
        ),
        (
            _with_cause(
                APITimeoutError(request=_request()),
                httpx.ReadTimeout("read timeout"),
            ),
            "provider_timeout",
            "unknown",
            1,
        ),
        (
            InternalServerError(
                "500", response=Response(500, request=_request()), body=None
            ),
            "provider_server_error",
            "unknown",
            1,
        ),
    ],
)
def test_retryable_error_classification_and_billing_settlement(
    monkeypatch: pytest.MonkeyPatch,
    exc: Exception,
    expected_code: str,
    expected_billing: str,
    expected_unknown: int,
) -> None:
    assert classify_provider_error_code(exc) == expected_code

    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-deepseek")
    monkeypatch.setenv("LLM_MODEL", "deepseek-v4-flash")
    get_settings.cache_clear()
    try:
        gateway = DeepSeekGateway(transient_max_retries=0)
        monkeypatch.setattr(
            gateway,
            "client",
            SimpleNamespace(
                chat=SimpleNamespace(
                    completions=SimpleNamespace(create=Mock(side_effect=exc))
                )
            ),
        )
        task = _ledger_task()
        db = _FakeLedgerDb(task)
        with (
            model_call_scope(
                db,  # type: ignore[arg-type]
                task=task,  # type: ignore[arg-type]
                attempt=SimpleNamespace(id=1),  # type: ignore[arg-type]
                node_name="planner",
            ),
            pytest.raises(RetryableModelError),
        ):
            gateway.chat("华东销售额")

        assert len(db.records) == 1
        rec = db.records[0]
        assert rec.error_code == expected_code
        assert rec.billing_status == expected_billing
        assert task.model_budget_usage["unknown_cost_calls"] == expected_unknown
        if expected_billing == "settled":
            assert rec.cost == Decimal(0)
            assert Decimal(task.model_budget_usage["reserved_cost"]) == Decimal(0)
            assert task.model_budget_usage["tokens"] == 0
        else:
            assert rec.cost is None
            assert Decimal(task.model_budget_usage["reserved_cost"]) > Decimal(0)
    finally:
        get_settings.cache_clear()


def test_4xx_invalid_request_settles_at_zero_cost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-deepseek")
    monkeypatch.setenv("LLM_MODEL", "deepseek-v4-flash")
    get_settings.cache_clear()
    try:
        gateway = DeepSeekGateway(transient_max_retries=0)
        bad_req = BadRequestError(
            "bad param", response=Response(400, request=_request()), body=None
        )
        monkeypatch.setattr(
            gateway,
            "client",
            SimpleNamespace(
                chat=SimpleNamespace(
                    completions=SimpleNamespace(create=Mock(side_effect=bad_req))
                )
            ),
        )
        task = _ledger_task()
        db = _FakeLedgerDb(task)
        with (
            model_call_scope(
                db,  # type: ignore[arg-type]
                task=task,  # type: ignore[arg-type]
                attempt=SimpleNamespace(id=1),  # type: ignore[arg-type]
                node_name="planner",
            ),
            pytest.raises(PermanentModelError),
        ):
            gateway.chat("华东销售额")

        assert db.records[0].error_code == "provider_request_invalid"
        assert db.records[0].billing_status == "settled"
        assert db.records[0].cost == Decimal(0)
        assert task.model_budget_usage["unknown_cost_calls"] == 0
        assert Decimal(task.model_budget_usage["reserved_cost"]) == Decimal(0)
    finally:
        get_settings.cache_clear()


# ---------------------------------------------------------------------------
# 2. Gateway single bounded retry + MiniMax fallback with 0 unknown cost
# ---------------------------------------------------------------------------


def test_deepseek_gateway_retries_once_with_backoff_then_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-deepseek")
    monkeypatch.setenv("LLM_MODEL", "deepseek-v4-flash")
    get_settings.cache_clear()
    try:
        sleeps: list[float] = []
        gateway = DeepSeekGateway(
            transient_max_retries=1, retry_backoff_seconds=1.0, sleeper=sleeps.append
        )
        ok_resp = SimpleNamespace(
            model="deepseek-v4-flash",
            choices=[
                SimpleNamespace(
                    finish_reason="stop", message=SimpleNamespace(content="恢复成功")
                )
            ],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
        )
        rate_err = RateLimitError(
            "429", response=Response(429, request=_request()), body=None
        )
        create = Mock(side_effect=[rate_err, ok_resp])
        monkeypatch.setattr(
            gateway,
            "client",
            SimpleNamespace(
                chat=SimpleNamespace(completions=SimpleNamespace(create=create))
            ),
        )
        task = _ledger_task()
        db = _FakeLedgerDb(task)
        with model_call_scope(
            db,  # type: ignore[arg-type]
            task=task,  # type: ignore[arg-type]
            attempt=SimpleNamespace(id=1),  # type: ignore[arg-type]
            node_name="planner",
        ):
            assert gateway.chat("测试重试") == "恢复成功"

        assert create.call_count == 2
        assert sleeps == [1.0]
        assert task.model_budget_usage["unknown_cost_calls"] == 0
        assert [r.billing_status for r in db.records] == ["settled", "settled"]
    finally:
        get_settings.cache_clear()


def test_gateway_retry_then_minimax_fallback_keeps_zero_unknown_cost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-deepseek")
    monkeypatch.setenv("MINIMAX_API_KEY", "test-minimax")
    monkeypatch.setenv("LLM_MODEL", "deepseek-v4-flash")
    monkeypatch.setenv("MINIMAX_MODEL", "MiniMax-M3.1-Flash")
    get_settings.cache_clear()
    try:
        sleeps: list[float] = []
        primary = DeepSeekGateway(
            transient_max_retries=1, retry_backoff_seconds=0.5, sleeper=sleeps.append
        )
        fallback = MiniMaxGateway(
            transient_max_retries=0, retry_backoff_seconds=0.0, sleeper=sleeps.append
        )
        rate_err = RateLimitError(
            "429", response=Response(429, request=_request()), body=None
        )
        monkeypatch.setattr(
            primary,
            "client",
            SimpleNamespace(
                chat=SimpleNamespace(
                    completions=SimpleNamespace(create=Mock(side_effect=rate_err))
                )
            ),
        )
        mm_resp = SimpleNamespace(
            model="MiniMax-M3.1-Flash",
            choices=[
                SimpleNamespace(
                    finish_reason="stop", message=SimpleNamespace(content="备用成功")
                )
            ],
            usage=SimpleNamespace(prompt_tokens=1000, completion_tokens=500),
        )
        monkeypatch.setattr(
            fallback,
            "client",
            SimpleNamespace(
                chat=SimpleNamespace(
                    completions=SimpleNamespace(create=Mock(return_value=mm_resp))
                )
            ),
        )
        task = _ledger_task(max_calls=5)
        db = _FakeLedgerDb(task)
        with model_call_scope(
            db,  # type: ignore[arg-type]
            task=task,  # type: ignore[arg-type]
            attempt=SimpleNamespace(id=1),  # type: ignore[arg-type]
            node_name="planner",
        ):
            answer = FallbackModelGateway(primary=primary, fallback=fallback).chat(
                "查数"
            )

        assert answer == "备用成功"
        assert sleeps == [0.5]
        assert len(db.records) == 3
        assert task.model_budget_usage["unknown_cost_calls"] == 0
        assert Decimal(task.model_budget_usage["cost"]) == Decimal("0.00045")
    finally:
        get_settings.cache_clear()


# ---------------------------------------------------------------------------
# 3. Node-level private RetryableModelError loops are removed
# ---------------------------------------------------------------------------


def test_nodes_do_not_privately_retry_retryable_model_errors() -> None:
    calls: list[str] = []

    class _AlwaysRetryableGateway(ModelGateway):
        def chat(self, prompt, system_prompt=None, *, json_mode=False) -> str:
            calls.append("chat")
            raise RetryableModelError("upstream 429")

        def chat_with_tools(self, messages, tools, *, tool_choice="auto"):
            calls.append("tools")
            raise RetryableModelError("upstream 429")

        def count_tokens(self, text: str) -> int:
            return len(text)

    gw = _AlwaysRetryableGateway()
    sleeps: list[float] = []

    # PlanningService
    with pytest.raises(RetryableModelError):
        PlanningService(gateway=gw, sleeper=sleeps.append).decide("华东销售额")
    assert calls == ["chat"]
    assert sleeps == []

    # SemanticReviewService
    calls.clear()
    with pytest.raises(RetryableModelError):
        SemanticReviewService(gateway=gw, sleeper=sleeps.append).review_evidence(
            question="华东销售额",
            plan={"route": "data_only"},
            data_result={},
            knowledge_result={},
            report={},
        )
    assert calls == ["chat"]
    assert sleeps == []

    # tool_loop._call_model
    calls.clear()
    with pytest.raises(RetryableModelError):
        _call_model(
            gw, [{"role": "user", "content": "q"}], [], LoopLimits(), sleeps.append
        )
    assert calls == ["tools"]
    assert sleeps == []

    # DataAgent
    calls.clear()

    class _RetryableSQLGen:
        def generate(self, *args, **kwargs):
            calls.append("sql_gen")
            raise RetryableModelError("upstream 429")

    out = DataAgent(sql_generator=_RetryableSQLGen()).run(  # type: ignore[arg-type]
        AgentInput(question="华东销售额", user_id=1)
    )
    assert out.success is False
    assert out.error_code == "sql_generation_retryable_error"
    assert calls == ["sql_gen"]


# ---------------------------------------------------------------------------
# 4. Task-level execution limits exclude human review wait time
# ---------------------------------------------------------------------------


def _crashed(started_at: datetime, *, last_beat: float):
    """A crashed attempt, found 15 minutes late: the lease outlives the last beat."""
    beat = started_at + timedelta(seconds=last_beat)
    lease_end = beat + timedelta(seconds=EXECUTION_LEASE_SECONDS)
    return (started_at, beat + timedelta(minutes=15), lease_end, beat, "expired")


class _FakeAttemptsDb:
    def __init__(
        self,
        rows: list[tuple[datetime, datetime | None, datetime, datetime, str]],
    ) -> None:
        self._rows = rows

    def query(self, *args):
        return self

    def filter(self, *args):
        return self

    def all(self):
        return self._rows

    def __iter__(self):
        return iter(())  # no step of the task was interrupted


def test_approved_task_after_long_human_review_wait_is_not_killed_by_wall_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANALYSIS_TASK_MAX_WALL_SECONDS", "300")
    monkeypatch.setenv("ANALYSIS_TASK_MAX_ATTEMPTS", "4")
    get_settings.cache_clear()
    try:
        t0 = datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc)
        # Attempt 1 ran 25 seconds and finished before awaiting_review.
        # Human approved 6 hours later (t0 + 6h).
        now = t0 + timedelta(hours=6)
        db = _FakeAttemptsDb(
            [
                (
                    t0,
                    t0 + timedelta(seconds=25),
                    t0 + timedelta(seconds=120),
                    t0 + timedelta(seconds=25),
                    "completed",
                )
            ]
        )
        assert execution_wall_seconds(db, task_id=1, now=now) == pytest.approx(25.0)  # type: ignore[arg-type]

        # Even without review_publish_only flag, 6h review wait is NOT counted.
        task_requeued = SimpleNamespace(
            id=1,
            attempt_count=1,
            started_at=t0,
            result_data={},
            model_budget_snapshot={},
        )
        assert (
            task_execution_exhaustion_reason(
                db,
                task=task_requeued,
                now=now,  # type: ignore[arg-type]
            )
            is None
        )

        # Approved draft with review_publish_only is never blocked even at max_attempts.
        task_publish_only = SimpleNamespace(
            id=1,
            attempt_count=4,
            started_at=t0,
            result_data={"review_publish_only": True},
        )
        assert (
            task_execution_exhaustion_reason(
                db,
                task=task_publish_only,
                now=now,  # type: ignore[arg-type]
            )
            is None
        )
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize(
    ("last_beat", "counted", "stopped"),
    [
        (0, 40.0, False),
        # Known gap: beats that failed to save leave no trace.  However long the
        # Worker lived on, within its lease or past it, it is charged 140.
        (100, 140.0, False),
        (180, 220.0, False),  # was 300: stopped without a single rerun (#320)
        (259, 299.0, False),
        (260, 300.0, True),  # it may have run this long, so the limit holds
    ],
)
def test_crashed_attempt_is_charged_one_beat_past_its_last_sign_of_life(
    monkeypatch: pytest.MonkeyPatch, last_beat: int, counted: float, stopped: bool
) -> None:
    monkeypatch.setenv("ANALYSIS_TASK_MAX_WALL_SECONDS", "300")
    monkeypatch.setenv("ANALYSIS_TASK_MAX_ATTEMPTS", "4")
    get_settings.cache_clear()
    try:
        t0 = datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc)
        now = t0 + timedelta(minutes=30)
        db = _FakeAttemptsDb([_crashed(t0, last_beat=last_beat)])
        assert execution_wall_seconds(db, task_id=1, now=now) == pytest.approx(counted)  # type: ignore[arg-type]

        task = SimpleNamespace(
            id=1,
            attempt_count=1,
            started_at=t0,
            result_data={},
            model_budget_snapshot={},
        )
        reason = task_execution_exhaustion_reason(db, task=task, now=now)  # type: ignore[arg-type]
        assert (reason is not None and reason[0] == "TaskDeadlineExceeded") is stopped
    finally:
        get_settings.cache_clear()


def test_wall_time_of_a_live_attempt_and_of_one_older_than_heartbeats() -> None:
    t0 = datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc)
    lease_end = t0 + timedelta(seconds=120)

    # Still running: a late beat does not hide time it is spending right now.
    live = _FakeAttemptsDb([(t0, None, lease_end, t0, "running")])
    now = t0 + timedelta(seconds=100)
    assert execution_wall_seconds(live, task_id=1, now=now) == pytest.approx(100.0)  # type: ignore[arg-type]

    # The migration gave old rows its own time as their heartbeat.
    later = t0 + timedelta(days=30)
    old = _FakeAttemptsDb([(t0, later, lease_end, later, "expired")])
    assert execution_wall_seconds(old, task_id=1, now=later) == pytest.approx(120.0)  # type: ignore[arg-type]


def test_task_exhaustion_triggers_on_attempts_or_cumulative_wall_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANALYSIS_TASK_MAX_WALL_SECONDS", "300")
    monkeypatch.setenv("ANALYSIS_TASK_MAX_ATTEMPTS", "4")
    get_settings.cache_clear()
    try:
        t0 = datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc)
        # 1. Attempt cap reached
        db_short = _FakeAttemptsDb(
            [
                (
                    t0,
                    t0 + timedelta(seconds=10),
                    t0 + timedelta(seconds=120),
                    t0 + timedelta(seconds=10),
                    "failed",
                )
            ]
        )
        task_max_attempts = SimpleNamespace(
            id=2,
            attempt_count=4,
            started_at=t0,
            result_data={},
            model_budget_snapshot={},
        )
        reason = task_execution_exhaustion_reason(
            db_short,
            task=task_max_attempts,
            now=t0 + timedelta(seconds=20),  # type: ignore[arg-type]
        )
        assert reason is not None and reason[0] == "TaskAttemptsExhausted"

        # 2. Three crashed attempts of 100s each reach 300s together
        db_long = _FakeAttemptsDb(
            [
                _crashed(t0 + timedelta(minutes=20 * number), last_beat=60)
                for number in range(3)
            ]
        )
        task_wall_exceeded = SimpleNamespace(
            id=3,
            attempt_count=3,
            started_at=t0,
            result_data={},
            model_budget_snapshot={},
        )
        reason2 = task_execution_exhaustion_reason(
            db_long,
            task=task_wall_exceeded,
            now=t0 + timedelta(hours=1),  # type: ignore[arg-type]
        )
        assert reason2 is not None and reason2[0] == "TaskDeadlineExceeded"
    finally:
        get_settings.cache_clear()
