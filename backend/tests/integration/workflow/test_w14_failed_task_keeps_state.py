"""W1-4: a task that ends without a result still keeps the scope the user set."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from datetime import timedelta
from uuid import uuid4

import app.modules.workflow.tasks as analysis_tasks
import pytest
from app.db.session import SessionLocal, set_tenant_scope
from app.modules.conversations.models import Conversation
from app.modules.conversations.state import (
    STATE_SNAPSHOT_KEY,
    empty_state,
    load_state,
    save_state,
)
from app.modules.conversations.state_update import set_subject
from app.modules.identity.models import User
from app.modules.organizations.models import Company
from app.modules.runtime.model_governance import ModelBudgetExceeded
from app.modules.workflow.lifecycle import execution
from app.modules.workflow.lifecycle.execution_attempt import TaskExecutionAttempt
from app.modules.workflow.models import AnalysisTask
from app.modules.workflow.tasks import process_analysis_task
from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import text
from tests.integration.workflow.test_tasks import (
    _delete_created_records,
    create_company_context,
    create_conversation_analysis_task,
)
from tests.integration.workflow.test_w43_lock_order import _wait_until_blocked


class WorkerKilled(BaseException):
    """Not an Exception: like a killed process, no handler of the task runs."""


def _with_region(value: str, message_id: int = 1) -> dict:
    state = empty_state()
    state["constraints"]["region"] = {
        "op": "include",
        "value": value,
        "source_message_id": message_id,
        "quote": f"以后只看{value}",
    }
    return state


EXTRACTED = _with_region("华东")
FAILED = {
    "conversation_state": EXTRACTED,
    "plan": {
        "action": "analyze",
        "route": "data_only",
        "evaluation_scope": {"entities": ["华东"], "period": "2025-08"},
    },
    "terminal_result": {"outcome": "failed", "retryable": False},
    "final_answer": "本次分析暂未完成，请稍后重试。",
}


@pytest.fixture
def frozen_task():
    with _frozen_task() as row:
        yield row


@pytest.fixture
def other_company_task():
    with _frozen_task() as row:
        yield row


@contextmanager
def _frozen_task():
    db = SessionLocal()
    suffix = uuid4().hex
    user = User(name=f"w14-{suffix}", api_key=f"w14-{suffix}")
    db.add(user)
    db.flush()
    company = create_company_context(db, user.id)
    task, _ = create_conversation_analysis_task(
        db, user.id, question="以后只看华东。8月销售额？", company_id=company.id
    )
    task.context_snapshot = {
        STATE_SNAPSHOT_KEY: {"state": empty_state(), "version": 0, "message_id": 1}
    }
    db.commit()
    ids = (task.id, user.id, company.id, task.conversation_id)
    try:
        yield db, task.id
    finally:
        db.rollback()
        db.query(AnalysisTask).filter(AnalysisTask.conversation_id == ids[3]).delete()
        db.query(Conversation).filter(Conversation.id == ids[3]).delete()
        db.commit()
        _delete_created_records(db, None, ids[1])
        with SessionLocal() as cleanup:
            cleanup.query(Company).filter(Company.id == ids[2]).delete()
            cleanup.commit()


def _run(monkeypatch, task_id, error=None, state=EXTRACTED):
    """One attempt whose extraction was checkpointed before it ended."""

    def run(*_a, checkpoint_callback, **_k):
        checkpoint_callback(
            "state_extract_node", "planner_node", {"conversation_state": state}
        )
        if error is not None:
            raise error
        return FAILED

    monkeypatch.setattr(analysis_tasks, "run_analysis", run)
    with suppress(Exception, WorkerKilled):  # a retry, or the error itself
        process_analysis_task.run(task_id=task_id)


def _exhaust(monkeypatch):
    monkeypatch.setattr(
        execution,
        "task_execution_exhaustion_reason",
        lambda *_a, **_k: ("TaskDeadlineExceeded", "累计时间已超上限。"),
    )


def _claim_too_late(monkeypatch, task_id):
    _run(monkeypatch, task_id, ConnectionError("redis down"))
    _exhaust(monkeypatch)
    process_analysis_task.run(task_id=task_id)


def _expire(monkeypatch, *task_ids):
    for task_id in task_ids:
        _run(monkeypatch, task_id, WorkerKilled())
    _exhaust(monkeypatch)
    with SessionLocal() as db:
        for task_id in task_ids:
            attempt = db.query(TaskExecutionAttempt).filter_by(task_id=task_id).one()
            attempt.lease_expires_at -= timedelta(hours=1)
        db.commit()
        execution.recover_expired_executions(db)


def _strand(monkeypatch, task_id):
    _run(monkeypatch, task_id, ConnectionError("redis down"))
    with SessionLocal() as db:
        outcome = execution.settle_stranded_task(
            db,
            task_id=task_id,
            max_redeliveries=0,
            max_stranded=timedelta(minutes=30),
        )
        assert outcome == "exhausted"
        db.commit()


ENDINGS = {
    "graph failed": ("failed", lambda m, t: _run(m, t)),
    "crash": ("failed", lambda m, t: _run(m, t, RuntimeError("boom"))),
    "deadline": ("failed", lambda m, t: _run(m, t, SoftTimeLimitExceeded())),
    "model budget": (
        "incomplete",
        lambda m, t: _run(m, t, ModelBudgetExceeded("spent")),
    ),
    "claimed too late": ("failed", _claim_too_late),
    "lease expired": ("failed", _expire),
    "never delivered": ("failed", _strand),
}


def _stored(db, task_id):
    db.rollback()
    db.expire_all()
    task = db.get(AnalysisTask, task_id)
    set_tenant_scope(db, task.company_id)
    return task, load_state(db, task.conversation_id)


@pytest.mark.parametrize("ending", ENDINGS)
def test_every_ending_without_a_result_keeps_the_extracted_scope(
    monkeypatch, frozen_task, ending
):
    db, task_id = frozen_task
    status, end = ENDINGS[ending]
    end(monkeypatch, task_id)
    task, loaded = _stored(db, task_id)
    assert task.status == status
    # Only what the user said: a failed analysis is no subject to refer back to.
    assert (loaded.version, loaded.state) == (1, EXTRACTED)
    assert loaded.last_task_id == task_id


def test_an_unchanged_state_is_not_written(monkeypatch, frozen_task):
    db, task_id = frozen_task
    _run(monkeypatch, task_id, RuntimeError("boom"), state=empty_state())
    task, loaded = _stored(db, task_id)
    assert (task.status, loaded.version) == ("failed", 0)


def test_the_newer_state_of_another_task_is_kept(monkeypatch, frozen_task):
    db, task_id = frozen_task
    task, _ = _stored(db, task_id)
    assert save_state(
        db,
        conversation_id=task.conversation_id,
        company_id=task.company_id,
        state=_with_region("华南"),
        expected_version=0,
    )
    db.commit()
    _run(monkeypatch, task_id, RuntimeError("boom"))
    task, loaded = _stored(db, task_id)
    assert (task.status, loaded.version) == ("failed", 1)
    assert loaded.state == _with_region("华南")


def test_a_failed_retry_keeps_the_newer_subject(monkeypatch, frozen_task):
    db, task_id = frozen_task
    task, _ = _stored(db, task_id)
    # The original published July; its retry was frozen with August as subject.
    assert save_state(
        db,
        conversation_id=task.conversation_id,
        company_id=task.company_id,
        state=set_subject(empty_state(), ["华东"], "2025-07"),
        expected_version=0,
    )
    before = set_subject(empty_state(), ["华东"], "2025-08")
    task.context_snapshot = {
        STATE_SNAPSHOT_KEY: {"state": before, "version": 1, "message_id": 1}
    }
    db.commit()
    extracted = {**before, "constraints": EXTRACTED["constraints"]}
    _run(monkeypatch, task_id, RuntimeError("boom"), state=extracted)
    _, loaded = _stored(db, task_id)
    assert loaded.version == 2
    assert loaded.state == set_subject(EXTRACTED, ["华东"], "2025-07")


def test_a_state_that_cannot_be_saved_does_not_undo_the_failure(
    monkeypatch, frozen_task
):
    db, task_id = frozen_task

    def broken(db, **_k):
        db.execute(text("select 1/0"))  # aborts the transaction it runs in

    monkeypatch.setattr(execution, "merge_into_saved", broken)
    _run(monkeypatch, task_id, RuntimeError("boom"))
    task, loaded = _stored(db, task_id)
    assert (task.status, loaded.version) == ("failed", 0)


def test_one_recovery_run_keeps_each_companys_own_scope(
    monkeypatch, frozen_task, other_company_task
):
    ours, theirs = frozen_task[1], other_company_task[1]
    _expire(monkeypatch, ours, theirs)
    for db, task_id in (frozen_task, other_company_task):
        task, loaded = _stored(db, task_id)
        assert (task.status, loaded.last_task_id) == ("failed", task_id)
        assert loaded.state == EXTRACTED


def _ask(db, task_id, *, message_id, status):
    """Another question of the same conversation, frozen on the same version."""
    first = db.get(AnalysisTask, task_id)
    task = AnalysisTask(
        user_id=first.user_id,
        company_id=first.company_id,
        conversation_id=first.conversation_id,
        question="后面都看华南",
        status=status,
        stage="queued",
        context_snapshot={
            STATE_SNAPSHOT_KEY: {
                "state": empty_state(),
                "version": 0,
                "message_id": message_id,
            }
        },
    )
    db.add(task)
    db.commit()
    return task


@pytest.mark.parametrize(
    ("message_id", "status", "kept"),
    [
        # Asked later: its answer to "not East any more" must not be refused.
        (2, "queued", "华南"),
        (2, "completed", "华南"),
        # Asked earlier, and saved only when it is approved: the failed task's
        # newer message still counts (#265).
        (0, "awaiting_review", "华东"),
    ],
)
def test_a_failed_task_and_another_task_both_keep_what_was_said(
    monkeypatch, frozen_task, message_id, status, kept
):
    db, task_id = frozen_task
    other = _ask(db, task_id, message_id=message_id, status=status)
    _run(monkeypatch, task_id, RuntimeError("boom"))
    task, loaded = _stored(db, task_id)
    assert (task.status, loaded.state) == ("failed", EXTRACTED)

    said = _with_region("华南", message_id)
    analysis_tasks._save_conversation_state(db, other, said)
    db.commit()
    assert _stored(db, task_id)[1].state["constraints"]["region"]["value"] == kept


def test_a_finished_older_question_does_not_block_the_save(monkeypatch, frozen_task):
    db, task_id = frozen_task
    _ask(db, task_id, message_id=0, status="completed")
    _run(monkeypatch, task_id, RuntimeError("boom"))
    assert _stored(db, task_id)[1].state == EXTRACTED


@pytest.mark.parametrize("has_row", [False, True])
def test_a_publish_that_waits_for_another_one_merges_with_it(frozen_task, has_row):
    """#265: two Workers save at once, with and without a row to lock."""
    db, task_id = frozen_task
    other_id = _ask(db, task_id, message_id=2, status="completed").id
    task, _ = _stored(db, task_id)
    if has_row:
        assert save_state(
            db,
            conversation_id=task.conversation_id,
            company_id=task.company_id,
            state=empty_state(),
            expected_version=0,
        )
        db.commit()

    def publish_other() -> None:
        with SessionLocal() as own:
            other = own.get(AnalysisTask, other_id)
            set_tenant_scope(own, other.company_id)
            analysis_tasks._save_conversation_state(own, other, _with_region("华南", 2))
            own.commit()

    ours = _with_region("华东")
    tier = {**ours["constraints"]["region"], "value": "战略"}
    ours["constraints"]["customer_tier"] = tier
    with ThreadPoolExecutor(1) as pool:
        try:
            analysis_tasks._save_conversation_state(db, task, ours)
            waiting = pool.submit(publish_other)
            _wait_until_blocked(db, "row")
            db.commit()
        finally:
            db.rollback()
        waiting.result(timeout=30)

    constraints = _stored(db, task_id)[1].state["constraints"]
    assert constraints["region"]["value"] == "华南"
    assert constraints["customer_tier"] == tier
