"""W0-4: timeout -> take the kept result back -> publish it, exactly once."""

import signal
import socket
import time
from contextlib import suppress
from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import app.modules.workflow.tasks as analysis_tasks
import pytest
from app.core.gateway.base import create_completion
from app.core.settings import get_settings
from app.db.clock import database_now
from app.db.session import SessionLocal, set_tenant_scope
from app.modules.conversations.service import _stopped_early
from app.modules.documents.chunks import DocumentChunk
from app.modules.documents.models import Documents
from app.modules.identity.models import User
from app.modules.organizations.models import Company
from app.modules.runtime.model_governance import ModelBudgetExceeded
from app.modules.workflow.audit.events_models import WorkflowEvent
from app.modules.workflow.lifecycle.execution import (
    finish_execution,
    recover_expired_executions,
)
from app.modules.workflow.lifecycle.execution_attempt import TaskExecutionAttempt
from app.modules.workflow.models import AnalysisTask, AnalysisTaskDocument
from app.modules.workflow.tasks import process_analysis_task
from celery.exceptions import SoftTimeLimitExceeded
from openai import OpenAI
from sqlalchemy import text


class Killed(BaseException):
    """The hard limit: the process is gone, no handler of the task runs."""


@pytest.fixture
def company_task():
    """A company task whose kept report cites a document: both sit behind RLS,
    so a recovery without the task's tenant scope would find nothing."""
    db = SessionLocal()
    suffix = uuid4().hex
    user = User(name=f"w04-{suffix}", api_key=f"w04-{suffix}")
    company = Company(name=f"w04-{suffix}")
    db.add_all([user, company])
    db.flush()
    set_tenant_scope(db, company.id)
    document = Documents(
        uploaded_by_user_id=user.id,
        company_id=company.id,
        name="回访",
        source="test",
        status="completed",
    )
    db.add(document)
    db.flush()
    chunk = DocumentChunk(
        document_id=document.id,
        company_id=company.id,
        chunk_index=0,
        content="客户减少采购。",
        token_count=3,
    )
    task = AnalysisTask(
        user_id=user.id,
        company_id=company.id,
        question="销售额",
        status="queued",
        stage="queued",
    )
    db.add_all([chunk, task])
    db.flush()
    db.add(AnalysisTaskDocument(task_id=task.id, document_id=document.id))
    db.commit()
    company_id, user_id = company.id, user.id
    try:
        yield SimpleNamespace(db=db, id=task.id, kept=_kept(chunk.id))
    finally:
        db.rollback()
        db.expunge_all()
        for statement in (
            "DELETE FROM analysis_tasks WHERE company_id = :company",
            "DELETE FROM document_chunks WHERE company_id = :company",
            "DELETE FROM documents WHERE company_id = :company",
            "DELETE FROM companies WHERE id = :company",
        ):
            db.execute(text(statement), {"company": company_id})
        db.execute(text("DELETE FROM users WHERE id = :user"), {"user": user_id})
        db.commit()
        db.close()


def _kept(chunk_id: int) -> dict:
    return {
        "plan": {"action": "analyze", "route": "hybrid"},
        "final_answer": "销售额为 100。",
        "review_result": {
            "review_status": "completed",
            "report": {
                "status": "completed",
                "executive_summary": "销售额为 100。",
                "confirmed_facts": [
                    {
                        "fact_id": "fact-1",
                        "statement": "销售额为 100。",
                        "data_evidence_ids": ["data-1"],
                    }
                ],
                "data_evidence": [
                    {
                        "evidence_id": "data-1",
                        "purpose": "销售额",
                        "columns": ["销售额"],
                        "rows": [[100]],
                    }
                ],
                "document_findings": [
                    {
                        "finding_id": "d1",
                        "statement": "客户减少采购。",
                        "citation_chunk_ids": [chunk_id],
                    }
                ],
                "document_citations": [
                    {"chunk_id": chunk_id, "excerpt": "客户减少采购。"}
                ],
            },
        },
    }


def _graph(monkeypatch, *attempts):
    """One callable per attempt; it gets run_analysis's keyword arguments."""
    runs = []

    def run(*_args, **kwargs):
        runs.append(1)
        return attempts[len(runs) - 1](**kwargs)

    monkeypatch.setattr(analysis_tasks, "run_analysis", run)
    return runs


def _review_then(error, state):
    def attempt(*, checkpoint_callback, **_kwargs):
        checkpoint_callback("reviewer_node", "smart_router_node", state)
        raise error

    return attempt


def _stop(error):
    def attempt(**_kwargs):
        raise error

    return attempt


def _work(ct) -> AnalysisTask:
    process_analysis_task.run(task_id=ct.id)
    return _task(ct)


def _task(ct) -> AnalysisTask:
    ct.db.rollback()
    ct.db.expire_all()
    return ct.db.get(AnalysisTask, ct.id)


def _assert_published_once(ct, reason: str) -> datetime:
    task = _task(ct)
    assert task.status == "completed" and task.answered_partially
    assert task.result_data["publication"]["reason_code"] == reason
    assert task.result_data["report"]["document_findings"]
    assert _stopped_early(task)  # the user may still ask for a full run
    finished = ct.db.query(WorkflowEvent).filter(
        WorkflowEvent.task_id == ct.id, WorkflowEvent.event_type == "execution_finished"
    )
    assert finished.count() == 1
    return task.completed_at


def _expire_lease(ct, *, ran_seconds: float) -> TaskExecutionAttempt:
    """Its worker died: no renewal since, and the attempt had run this long."""
    _task(ct)
    attempt = (
        ct.db.query(TaskExecutionAttempt)
        .filter(TaskExecutionAttempt.task_id == ct.id)
        .order_by(TaskExecutionAttempt.id.desc())
        .first()
    )
    now = database_now(ct.db)
    attempt.started_at = now - timedelta(seconds=ran_seconds)
    attempt.lease_expires_at = now - timedelta(seconds=1)
    ct.db.commit()
    return attempt


def test_a_later_attempt_publishes_what_an_earlier_one_kept(monkeypatch, company_task):
    _graph(
        monkeypatch,
        _review_then(ConnectionError("redis down"), company_task.kept),
        _stop(ModelBudgetExceeded("spent")),
    )
    with pytest.raises(Exception):  # noqa: B017 - Celery's retry, or the error itself
        process_analysis_task.run(task_id=company_task.id)
    assert _task(company_task).status == "retrying"
    _work(company_task)
    _assert_published_once(company_task, "model_budget_exhausted")


@pytest.mark.parametrize(
    ("error_type", "reason"),
    [
        ("TaskDeadlineExceeded", "task_deadline_exceeded"),
        ("TaskAttemptsExhausted", "task_attempts_exhausted"),
    ],
)
def test_a_task_that_may_not_retry_publishes_what_it_kept(
    monkeypatch, company_task, error_type, reason
):
    _graph(monkeypatch, _review_then(ConnectionError("down"), company_task.kept))
    monkeypatch.setattr(
        analysis_tasks,
        "task_execution_exhaustion_reason",
        lambda *_a, **_k: (error_type, "预算已用完。"),
    )
    _work(company_task)
    _assert_published_once(company_task, reason)


def test_a_graph_that_ended_in_failure_does_not_fall_back_to_an_older_round(
    monkeypatch, company_task
):
    def attempt(*, checkpoint_callback, **_kwargs):
        checkpoint_callback("reviewer_node", "smart_router_node", company_task.kept)
        checkpoint_callback(
            "smart_router_node",
            None,
            {
                "plan": company_task.kept["plan"],
                "terminal_result": {"outcome": "failed", "reason": "data_denied"},
            },
        )
        raise ModelBudgetExceeded("spent")

    _graph(monkeypatch, attempt)
    task = _work(company_task)
    assert task.status == "incomplete"
    assert task.result_data.get("report") is None


def test_a_hard_killed_attempt_is_published_by_the_next_one(monkeypatch, company_task):
    runs = _graph(monkeypatch, _review_then(Killed(), company_task.kept))
    with pytest.raises(Killed):
        process_analysis_task.run(task_id=company_task.id)
    limit = get_settings().analysis_task_max_wall_seconds
    dead = _expire_lease(company_task, ran_seconds=limit + 90)

    assert recover_expired_executions(company_task.db) == [company_task.id]
    assert recover_expired_executions(company_task.db) == []  # one delivery
    _work(company_task)
    published_at = _assert_published_once(company_task, "task_deadline_exceeded")

    # The dead worker comes back late, and the message is delivered again.
    assert not finish_execution(
        company_task.db,
        attempt=dead,
        task_status="completed",
        result_summary="迟到的结果",
        result_data={},
        error_message=None,
    )
    _work(company_task)
    assert published_at == _assert_published_once(
        company_task, "task_deadline_exceeded"
    )
    assert len(runs) == 1  # publishing never ran the graph again


def test_a_dead_task_that_kept_nothing_still_fails(monkeypatch, company_task):
    _graph(monkeypatch, _stop(Killed()))
    with pytest.raises(Killed):
        process_analysis_task.run(task_id=company_task.id)
    limit = get_settings().analysis_task_max_wall_seconds
    _expire_lease(company_task, ran_seconds=limit + 90)
    assert recover_expired_executions(company_task.db) == []
    task = _task(company_task)
    assert (task.status, task.error_type) == ("failed", "TaskDeadlineExceeded")


def test_a_publish_that_keeps_dying_stops_after_a_bounded_number(
    monkeypatch, company_task
):
    _graph(monkeypatch, _review_then(Killed(), company_task.kept))
    monkeypatch.setattr(analysis_tasks, "_save_workflow_result", _stop_any(Killed()))
    settings = get_settings()
    for _ in range(settings.analysis_task_max_attempts + 1):
        with pytest.raises(Killed):
            process_analysis_task.run(task_id=company_task.id)
        _expire_lease(
            company_task, ran_seconds=settings.analysis_task_max_wall_seconds + 90
        )
        recovered = recover_expired_executions(company_task.db)
    assert recovered == []
    task = _task(company_task)
    assert task.status == "failed"
    assert task.attempt_count == settings.analysis_task_max_attempts + 1


def _stop_any(error):
    def call(*_args, **_kwargs):
        raise error

    return call


# -- the real signal, in the places a task spends its time ------------------


def _arm():
    signal.setitimer(signal.ITIMER_REAL, 0.5)


def _in_a_statement(company_task, **kwargs):
    db = kwargs["tool_runtime"]._db
    _arm()
    db.execute(text("SELECT pg_sleep(20)"))


def _holding_the_task_row(company_task, **kwargs):
    # As in reserve_model_call: the row stays locked while the statement waits.
    db = kwargs["tool_runtime"]._db
    db.get(AnalysisTask, company_task.id, with_for_update=True)
    _arm()
    db.execute(text("SELECT pg_sleep(20)"))


def _in_a_model_call(company_task, **kwargs):
    with socket.create_server(("127.0.0.1", 0)) as silent:
        client = OpenAI(
            api_key="test",
            base_url=f"http://127.0.0.1:{silent.getsockname()[1]}",
            max_retries=0,
        )
        _arm()  # building the client is slow; only the request may be cut
        create_completion(client, model="m", messages=[], timeout=20)


def _in_code_that_swallows_it(company_task, **kwargs):
    _arm()
    with suppress(Exception):  # what a careless library does
        time.sleep(20)
    kwargs["cancel_check"]()  # every node and tool round starts with this


@pytest.mark.skipif(
    not hasattr(signal, "setitimer"), reason="Celery's soft limit needs POSIX signals"
)
@pytest.mark.parametrize(
    "work",
    [
        _in_a_statement,
        _holding_the_task_row,
        _in_a_model_call,
        _in_code_that_swallows_it,
    ],
)
def test_timeout_takes_the_kept_result_back_and_publishes_it_once(
    monkeypatch, company_task, work
):
    def on_time(_signum, _frame):
        raise SoftTimeLimitExceeded()

    def attempt(*, checkpoint_callback, **kwargs):
        checkpoint_callback("reviewer_node", "smart_router_node", company_task.kept)
        if work is _in_code_that_swallows_it:
            real = time.monotonic
            late = get_settings().analysis_task_max_wall_seconds + 60
            monkeypatch.setattr(analysis_tasks, "monotonic", lambda: real() + late)
        work(company_task, **kwargs)
        raise AssertionError("the time limit was swallowed")

    runs = _graph(monkeypatch, attempt)
    previous = signal.signal(signal.SIGALRM, on_time)
    started = time.monotonic()
    try:
        _work(company_task)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
    assert time.monotonic() - started < 10  # not held up by the cut statement
    published_at = _assert_published_once(company_task, "task_deadline_exceeded")

    _work(company_task)  # the same message again
    assert published_at == _assert_published_once(
        company_task, "task_deadline_exceeded"
    )
    assert len(runs) == 1


@pytest.mark.skipif(
    not hasattr(signal, "setitimer"), reason="Celery's soft limit needs POSIX signals"
)
def test_timeout_while_saving_an_optional_part_still_publishes(
    monkeypatch, company_task
):
    def on_time(_signum, _frame):
        raise SoftTimeLimitExceeded()

    real = analysis_tasks.persist_report_memory
    calls = []

    def slow_once(db, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            _arm()
            db.execute(text("SELECT pg_sleep(20)"))
        return real(db, **kwargs)

    def attempt(*, checkpoint_callback, **_kwargs):
        checkpoint_callback("reviewer_node", None, company_task.kept)
        return company_task.kept

    _graph(monkeypatch, attempt)
    monkeypatch.setattr(analysis_tasks, "persist_report_memory", slow_once)
    previous = signal.signal(signal.SIGALRM, on_time)
    try:
        _work(company_task)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
    _assert_published_once(company_task, "task_deadline_exceeded")
