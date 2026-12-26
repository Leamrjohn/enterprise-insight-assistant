"""#329, #374: whoever locks a task and its execution locks the task first."""

import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from app.core.settings import get_settings
from app.db.clock import database_now
from app.db.session import SessionLocal
from app.modules.runtime import model_governance
from app.modules.runtime.model_governance import model_call_scope, reserve_model_call
from app.modules.workflow.audit.model_call import ModelCallRecord
from app.modules.workflow.lifecycle.execution import (
    checkpoint_stage,
    claim_execution,
    recover_expired_executions,
    renew_execution_lease,
)
from app.modules.workflow.lifecycle.execution_attempt import TaskExecutionAttempt
from app.modules.workflow.models import AnalysisTask
from app.modules.workflow.repository import cancel_task, lock_for_cancel
from sqlalchemy import text
from tests.integration.workflow.test_w04_timeout_recover import (
    company_task,  # noqa: F401
)

WAITING = {
    "advisory": "SELECT count(*) FROM pg_locks WHERE NOT granted AND "
    "locktype = 'advisory' AND classid = :ns AND objid = :key",
    "row": "SELECT count(*) FROM pg_locks WHERE NOT granted AND "
    "locktype IN ('transactionid', 'tuple')",
}


def _wait_until_blocked(db, kind: str, params: dict | None = None) -> None:
    deadline = time.monotonic() + 10
    while not db.scalar(text(WAITING[kind]), params or {}):
        assert time.monotonic() < deadline, f"nothing waits for the {kind} lock"
        time.sleep(0.05)


@pytest.fixture
def attempt(company_task):  # noqa: F811
    claimed = claim_execution(
        company_task.db, task_id=company_task.id, celery_task_id="c", worker_id="w"
    )
    assert claimed is not None
    company_task.db.commit()
    return claimed.attempt


def _heartbeat(attempt) -> bool:
    with SessionLocal() as db:
        return renew_execution_lease(
            db, task_id=attempt.task_id, execution_id=attempt.execution_id
        )


def _recover(attempt) -> bool:
    with SessionLocal() as db:
        return attempt.task_id in recover_expired_executions(db)


def _enter_stage(attempt) -> bool:
    with SessionLocal() as db:
        own = db.get(TaskExecutionAttempt, attempt.id)
        return checkpoint_stage(
            db, attempt=own, stage="planning", completed_node="planner_node"
        )


def _end_lease(db, attempt) -> None:
    attempt.lease_expires_at = database_now(db) - timedelta(seconds=1)
    db.commit()


@pytest.mark.parametrize("layered", [True, False])
def test_heartbeat_while_a_call_waits_for_its_budget_lock(
    company_task,  # noqa: F811
    attempt,
    monkeypatch,
    layered,
) -> None:
    settings = get_settings().model_copy(update={"model_spend_layers_enabled": layered})
    monkeypatch.setattr(model_governance, "get_settings", lambda: settings)
    company_id = company_task.db.get(AnalysisTask, company_task.id).company_id
    company_task.db.commit()
    budget_lock = {
        "ns": model_governance._MONTHLY_BUDGET_LOCK_NAMESPACE,
        "key": model_governance._PLATFORM_LOCK_KEY if layered else company_id,
    }

    def call() -> None:
        with SessionLocal() as db:
            task = db.get(AnalysisTask, company_task.id)
            own = db.get(TaskExecutionAttempt, attempt.id)
            with model_call_scope(db, task=task, attempt=own, node_name="planner"):
                reserve_model_call(provider="deepseek", model_name="m")

    with SessionLocal() as other, ThreadPoolExecutor(2) as pool:
        # Another call holds the budget lock.
        other.execute(text("SELECT pg_advisory_xact_lock(:ns, :key)"), budget_lock)
        try:
            reserved = pool.submit(call)
            _wait_until_blocked(other, "advisory", budget_lock)
            renewed = pool.submit(_heartbeat, attempt)
            _wait_until_blocked(other, "row")
        finally:
            other.rollback()
        reserved.result(timeout=30)
        assert renewed.result(timeout=30) is True
    calls = company_task.db.query(ModelCallRecord).filter_by(task_id=company_task.id)
    assert calls.count() == 1


@pytest.mark.parametrize("contender", [_heartbeat, _recover, _enter_stage])
def test_cancel_wins_over_whoever_waits_for_its_task(
    company_task,  # noqa: F811
    attempt,
    contender,
) -> None:
    db = company_task.db
    if contender is _recover:
        _end_lease(db, attempt)
    task = db.get(AnalysisTask, company_task.id)

    with ThreadPoolExecutor(1) as pool:
        try:
            assert lock_for_cancel(db, task) is None
            waiting = pool.submit(contender, attempt)
            _wait_until_blocked(db, "row")
            cancel_task(db, task)
            db.commit()
        finally:
            db.rollback()
        assert waiting.result(timeout=30) is False

    db.refresh(task)
    db.refresh(attempt)
    assert (task.status, attempt.status) == ("cancelled", "cancelled")


@pytest.mark.parametrize("contender", [_heartbeat, _recover])
def test_a_foreign_key_check_does_not_hold_up_the_lease(
    company_task,  # noqa: F811
    attempt,
    contender,
) -> None:
    """Inserting a call, an event or a checkpoint takes this lock on the execution,
    in some cases before the one on the task."""
    if contender is _recover:
        _end_lease(company_task.db, attempt)

    with ThreadPoolExecutor(1) as pool, SessionLocal() as other:
        other.query(TaskExecutionAttempt.id).filter_by(id=attempt.id).with_for_update(
            read=True, key_share=True
        ).one()
        assert pool.submit(contender, attempt).result(timeout=10) is True
