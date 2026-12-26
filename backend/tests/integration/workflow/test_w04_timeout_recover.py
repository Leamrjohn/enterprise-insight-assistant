"""W0-4: timeout -> take the kept result back -> publish it, exactly once."""

import signal
import socket
import time
from contextlib import suppress
from datetime import datetime, timedelta
from threading import Thread
from types import SimpleNamespace
from uuid import uuid4

import app.modules.workflow.tasks as analysis_tasks
import pytest
from app.core.gateway import deepseek
from app.core.settings import get_settings
from app.db.clock import database_now
from app.db.session import SessionLocal, set_tenant_scope
from app.modules.conversations.service import _stopped_early
from app.modules.documents.chunks import DocumentChunk
from app.modules.documents.models import Documents
from app.modules.identity.models import User
from app.modules.organizations.models import BusinessDataSource, Company
from app.modules.runtime.model_governance import ModelBudgetExceeded
from app.modules.workflow.audit.events_models import WorkflowEvent
from app.modules.workflow.audit.model_call import ModelCallRecord
from app.modules.workflow.lifecycle.execution import (
    finish_execution,
    recover_expired_executions,
)
from app.modules.workflow.lifecycle.execution_attempt import TaskExecutionAttempt
from app.modules.workflow.models import AnalysisTask, AnalysisTaskDocument
from app.modules.workflow.orchestration import graph
from app.modules.workflow.tasks import process_analysis_task
from celery.exceptions import SoftTimeLimitExceeded
from openai import OpenAI
from pydantic import SecretStr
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
        model_budget_snapshot={
            "max_calls": 10,
            "max_calls_per_node": 4,
            "max_total_tokens": 20000,
            "max_cost": "1",
        },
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


@pytest.mark.parametrize(
    ("layer", "reason"),
    [
        ("task", "model_budget_exhausted"),
        ("company", "company_monthly_budget_exhausted"),
    ],
)
def test_a_later_attempt_publishes_what_an_earlier_one_kept(
    monkeypatch, company_task, layer, reason
):
    _graph(
        monkeypatch,
        _review_then(ConnectionError("redis down"), company_task.kept),
        _stop(ModelBudgetExceeded("spent", layer=layer)),
    )
    with pytest.raises(Exception):  # noqa: B017 - Celery's retry, or the error itself
        process_analysis_task.run(task_id=company_task.id)
    assert _task(company_task).status == "retrying"
    _work(company_task)
    _assert_published_once(company_task, reason)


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


ANALYZE = {"action": "analyze", "route": "hybrid"}
DATA = {
    "plan": ANALYZE,
    "data_result": {
        "status": "ready",
        "evidence": [{"purpose": "销售额", "columns": ["销售额"], "rows": [[100]]}],
    },
}


@pytest.mark.parametrize(
    ("older", "newer"),
    [
        (
            None,
            {
                "plan": ANALYZE,
                "terminal_result": {"outcome": "failed", "reason": "data_denied"},
            },
        ),
        (None, {"plan": {"action": "needs_clarification"}}),
        (DATA, {"plan": ANALYZE, "data_result": None}),
    ],
    ids=["ended-in-failure", "asked-back", "replan-dropped-the-data"],
)
def test_a_later_decision_is_not_hidden_by_an_older_round(
    monkeypatch, company_task, older, newer
):
    def attempt(*, checkpoint_callback, **_kwargs):
        checkpoint_callback("a", "b", older or company_task.kept)
        checkpoint_callback("b", None, newer)
        raise ModelBudgetExceeded("spent")

    _graph(monkeypatch, attempt)
    task = _work(company_task)
    assert task.status == "incomplete"
    assert task.result_data.get("report") is None


def _give_it_a_data_source(ct) -> dict:
    task = _task(ct)
    source = BusinessDataSource(
        company_id=task.company_id,
        name="w04",
        connection_config={"host": "db", "database": "b", "user": "readonly"},
        credential_env_var="BUSINESS_DATABASE_PASSWORD",
    )
    ct.db.add(source)
    ct.db.flush()
    task.data_source_id = source.id
    scope = {"company_id": task.company_id, "data_source_id": source.id}
    ct.db.commit()
    return scope


def test_a_kept_report_that_cannot_be_published_still_ends_the_task(
    monkeypatch, company_task
):
    _give_it_a_data_source(company_task)

    def broken(_db, **_scope):
        raise ValueError("bug")

    monkeypatch.setattr(analysis_tasks, "open_suspicions", broken)
    _graph(monkeypatch, _review_then(ModelBudgetExceeded("spent"), company_task.kept))
    task = _work(company_task)
    assert task.status == "incomplete"
    assert task.result_data.get("report") is None
    assert _stopped_early(task)


MARK = {
    "table": "orders",
    "key_column": "id",
    "key_value": "1",
    "column": "amount",
    "note": "多一个零",
}
# The second one: a fix corrected the value, but the kept result still has the old one.
MARKS_THEN_AND_NOW = pytest.mark.parametrize(
    ("then", "now"), [([], [MARK]), ([MARK], [])], ids=["made-since", "cleared-since"]
)


def _marked_report(monkeypatch, ct, *, reviewed, then, now) -> dict:
    """A formal report read the marked table; ``then``: marks at its checkpoint."""
    asked_for = _give_it_a_data_source(ct)

    def marks(_db, **scope):
        assert scope == asked_for
        return now

    monkeypatch.setattr(analysis_tasks, "open_suspicions", marks)
    evidence = {**DATA["data_result"]["evidence"][0], "sql": "SELECT 1 FROM orders"}
    return {
        **(ct.kept if reviewed else {}),
        "plan": {**ANALYZE, "requested_output_mode": "report"},
        "data_result": {"status": "ready", "evidence": [evidence]},
        "suspected_data": then,
    }


def _assert_held_for_the_mark(task) -> None:
    assert task.status == "awaiting_review"
    publication = task.result_data["publication"]
    assert publication["reason_code"] == "suspected_data_formal_report"
    assert "多一个零" in str(task.result_data["report_draft"]["limitations"])


@MARKS_THEN_AND_NOW
@pytest.mark.parametrize("reviewed", [True, False], ids=["reviewed", "data-only"])
def test_a_mark_changed_since_the_checkpoint_holds_the_kept_report(
    monkeypatch, company_task, reviewed, then, now
):
    state = _marked_report(
        monkeypatch, company_task, reviewed=reviewed, then=then, now=now
    )
    _graph(monkeypatch, _review_then(ModelBudgetExceeded("spent"), state))
    _assert_held_for_the_mark(_work(company_task))


def test_no_records_from_a_marked_table_hold_the_kept_report(monkeypatch, company_task):
    # #361: the real Reviewer writes this report, and the review request is stored.
    state = _marked_report(
        monkeypatch, company_task, reviewed=False, then=[], now=[MARK]
    )
    (evidence,) = state["data_result"]["evidence"]
    state["data_result"] = {
        "status": "insufficient_evidence",
        "error_code": "no_matching_records",
        "error": "没有匹配的经营记录。",
        "candidate": {**evidence, "rows": []},
    }
    _graph(monkeypatch, _review_then(ModelBudgetExceeded("spent"), state))
    _assert_held_for_the_mark(_work(company_task))


@MARKS_THEN_AND_NOW
def test_a_mark_changed_since_a_failed_save_holds_the_report_saved_again(
    monkeypatch, company_task, then, now
):
    # #259: the graph finished and only saving failed; the retry must not go by
    # the marks of the first attempt alone.
    state = _marked_report(monkeypatch, company_task, reviewed=True, then=then, now=now)

    def finish(*, checkpoint_callback, **_kwargs):
        checkpoint_callback("reviewer_node", None, state)
        return state

    runs = _graph(monkeypatch, finish)
    with monkeypatch.context() as broken:
        broken.setattr(
            analysis_tasks, "_save_workflow_result", _stop_any(ConnectionError("down"))
        )
        with pytest.raises(Exception):  # noqa: B017 - Celery's retry, or the error itself
            process_analysis_task.run(task_id=company_task.id)
    assert _task(company_task).status == "retrying"
    _assert_held_for_the_mark(_work(company_task))
    assert len(runs) == 1  # saved again, not analysed again


def test_a_mark_cleared_before_a_resume_holds_the_report_on_the_old_data(
    monkeypatch, company_task
):
    # #370: the data was read, the run broke off, and a fix corrected the value.
    # The resumed graph goes on with the data it had; only its nodes are faked.
    state = _marked_report(
        monkeypatch, company_task, reviewed=True, then=[MARK], now=[]
    )
    review = {key: state.pop(key) for key in ("final_answer", "review_result")}

    def break_off(*, stage_callback, checkpoint_callback, **_kwargs):
        checkpoint_callback("data_node", "reviewer_node", state)
        # As run_node does: a retry resumes at the node entered last.
        stage_callback("composing_report", "reviewer_node")
        raise ConnectionError("down")

    resumed_at = []

    class _Nodes:
        def invoke(self, resumed, _config):
            resumed_at.append(resumed["resume_next_node"])
            return {**resumed, **review}

    monkeypatch.setattr(graph, "workflow", _Nodes())
    _graph(
        monkeypatch,
        break_off,
        lambda **kwargs: graph.run_analysis("销售额", 1, **kwargs),
    )
    with pytest.raises(Exception):  # noqa: B017 - Celery's retry, or the error itself
        process_analysis_task.run(task_id=company_task.id)
    assert _task(company_task).status == "retrying"
    task = _work(company_task)
    assert resumed_at == ["reviewer_node"]
    _assert_held_for_the_mark(task)


def test_a_hard_kill_keeps_the_data_of_a_mixed_question_too(monkeypatch, company_task):
    # W0-5's kept data, found by the attempt that only publishes.
    _graph(monkeypatch, _review_then(Killed(), DATA))
    with pytest.raises(Killed):
        process_analysis_task.run(task_id=company_task.id)
    limit = get_settings().analysis_task_max_wall_seconds
    _expire_lease(company_task, ran_seconds=limit + 90)
    assert recover_expired_executions(company_task.db) == [company_task.id]
    task = _work(company_task)
    assert task.status == "completed" and task.answered_partially
    assert task.result_data["report"]["confirmed_facts"]
    assert task.result_data["publication"]["reason_code"] == "task_deadline_exceeded"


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


def _in_a_statement(company_task, monkeypatch, **kwargs):
    db = kwargs["tool_runtime"]._db
    _arm()
    db.execute(text("SELECT pg_sleep(20)"))


def _holding_the_task_row(company_task, monkeypatch, **kwargs):
    # As in reserve_model_call: the row stays locked while the statement waits.
    db = kwargs["tool_runtime"]._db
    db.get(AnalysisTask, company_task.id, with_for_update=True)
    _arm()
    db.execute(text("SELECT pg_sleep(20)"))


def _gateway(monkeypatch):
    settings = get_settings().model_copy(update={"deepseek_api_key": SecretStr("t")})
    monkeypatch.setattr(deepseek, "get_settings", lambda: settings)
    return deepseek.DeepSeekGateway(sleeper=lambda _s: None)


def _in_a_model_call(company_task, monkeypatch, **kwargs):
    gateway = _gateway(monkeypatch)
    with socket.create_server(("127.0.0.1", 0)) as silent:
        gateway.client = OpenAI(
            api_key="test",
            base_url=f"http://127.0.0.1:{silent.getsockname()[1]}",
            max_retries=0,
        )
        held = []

        def arm_on_arrival():
            held.append(silent.accept()[0])
            _arm()

        # Building the client is slow and may collect garbage; Python drops an
        # error raised in a callback of that.  Only the waiting request may be cut.
        Thread(target=arm_on_arrival, daemon=True).start()
        try:
            gateway.chat("q")
        finally:
            for connection in held:
                connection.close()


def _in_the_model_ledger(company_task, monkeypatch, **kwargs):
    # The answer is there; the limit cuts the statement that records its cost.
    gateway = _gateway(monkeypatch)
    message = SimpleNamespace(content="答", tool_calls=None)
    reply = SimpleNamespace(
        choices=[SimpleNamespace(message=message, finish_reason="stop")], usage=None
    )
    gateway.client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **_k: reply))
    )

    def slow_record(scope, **_call):
        _arm()
        scope.db.execute(text("SELECT pg_sleep(20)"))

    monkeypatch.setattr(deepseek, "record_model_call", slow_record)
    gateway.chat("q")


def _in_code_that_swallows_it(company_task, monkeypatch, **kwargs):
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
        _in_the_model_ledger,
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
        work(company_task, monkeypatch, **kwargs)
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
    open_calls = company_task.db.query(ModelCallRecord).filter(
        ModelCallRecord.task_id == company_task.id,
        ModelCallRecord.billing_status == "reserved",
    )
    assert open_calls.count() == 0  # the cut call is settled, not left open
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
