"""W4-3: a call waiting for the platform lock and its task's heartbeat both finish."""

import time
from concurrent.futures import ThreadPoolExecutor

from app.core.settings import get_settings
from app.db.session import SessionLocal
from app.modules.runtime import model_governance
from app.modules.runtime.model_governance import model_call_scope, reserve_model_call
from app.modules.workflow.audit.model_call import ModelCallRecord
from app.modules.workflow.lifecycle.execution import (
    claim_execution,
    renew_execution_lease,
)
from app.modules.workflow.lifecycle.execution_attempt import TaskExecutionAttempt
from app.modules.workflow.models import AnalysisTask
from sqlalchemy import text
from tests.integration.workflow.test_w04_timeout_recover import (
    company_task,  # noqa: F401
)

PLATFORM_LOCK = {
    "ns": model_governance._MONTHLY_BUDGET_LOCK_NAMESPACE,
    "key": model_governance._PLATFORM_LOCK_KEY,
}
WAITING = {
    "advisory": "SELECT count(*) FROM pg_locks WHERE NOT granted AND "
    "locktype = 'advisory' AND classid = :ns AND objid = :key",
    "row": "SELECT count(*) FROM pg_locks WHERE NOT granted AND "
    "locktype IN ('transactionid', 'tuple')",
}


def _wait_until_blocked(db, kind: str) -> None:
    params = PLATFORM_LOCK if kind == "advisory" else {}
    deadline = time.monotonic() + 10
    while not db.scalar(text(WAITING[kind]), params):
        assert time.monotonic() < deadline, f"nothing waits for the {kind} lock"
        time.sleep(0.05)


def test_heartbeat_during_the_platform_wait_does_not_deadlock(
    company_task,  # noqa: F811
    monkeypatch,
) -> None:
    settings = get_settings().model_copy(update={"model_spend_layers_enabled": True})
    monkeypatch.setattr(model_governance, "get_settings", lambda: settings)
    claimed = claim_execution(
        company_task.db, task_id=company_task.id, celery_task_id="c", worker_id="w"
    )
    assert claimed is not None
    attempt_id, execution_id = claimed.attempt.id, claimed.attempt.execution_id
    company_task.db.commit()

    def call() -> None:
        with SessionLocal() as db:
            task = db.get(AnalysisTask, company_task.id)
            attempt = db.get(TaskExecutionAttempt, attempt_id)
            with model_call_scope(db, task=task, attempt=attempt, node_name="planner"):
                reserve_model_call(provider="deepseek", model_name="m")

    def heartbeat() -> bool:
        with SessionLocal() as db:
            return renew_execution_lease(
                db, task_id=company_task.id, execution_id=execution_id
            )

    with SessionLocal() as other, ThreadPoolExecutor(2) as pool:
        # Another company's call holds the platform lock.
        other.execute(text("SELECT pg_advisory_xact_lock(:ns, :key)"), PLATFORM_LOCK)
        try:
            reserved = pool.submit(call)
            _wait_until_blocked(other, "advisory")
            renewed = pool.submit(heartbeat)
            _wait_until_blocked(other, "row")
        finally:
            other.rollback()
        reserved.result(timeout=30)
        assert renewed.result(timeout=30) is True
    company_task.db.rollback()
    calls = company_task.db.query(ModelCallRecord).filter_by(task_id=company_task.id)
    assert calls.count() == 1
