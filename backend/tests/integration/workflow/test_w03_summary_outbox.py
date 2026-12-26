"""W0-3: the summary after a publish goes through the outbox, so a crash or a
broker failure after the commit neither touches the result nor loses the job."""

from datetime import timedelta
from types import SimpleNamespace

import app.modules.workflow.tasks as analysis_tasks
import pytest
from app.core.settings import get_settings
from app.db.clock import database_now
from app.modules.conversations.models import Conversation
from app.modules.observability.metrics_exporter import QUERIES
from app.modules.workflow import outbox_tasks, summary_tasks
from app.modules.workflow.delivery.outbox_models import AnalysisTaskOutboxEvent
from app.modules.workflow.lifecycle.execution import claim_execution
from app.modules.workflow.models import AnalysisTask
from sqlalchemy import text
from tests.integration.workflow.test_summary_task import BUDGET
from tests.integration.workflow.test_w01_w06_worker_stops import task_row  # noqa: F401
from tests.integration.workflow.test_w04_stop_keeps_result import KEPT, REPORT

SUMMARY_REQUESTED = "conversation.summary_requested"


@pytest.fixture
def published(monkeypatch, task_row):  # noqa: F811
    """Runs the real worker on a conversation task while the broker is down."""
    db, task_id = task_row
    monkeypatch.setattr(get_settings(), "conversation_summary_mode", "shadow")
    monkeypatch.setattr(analysis_tasks, "run_analysis", lambda *_a, **_k: KEPT)
    # These tests replace run_summary; building a real gateway needs a model key.
    monkeypatch.setattr(summary_tasks, "get_model_gateway", lambda: None)
    task = db.get(AnalysisTask, task_id)
    conversation = Conversation(user_id=task.user_id)
    db.add(conversation)
    db.flush()
    task.conversation_id = conversation.id
    task.model_budget_snapshot = BUDGET
    db.commit()

    def broker_down(**_kwargs):
        raise ConnectionError("broker down")

    monkeypatch.setattr(summary_tasks.summarize_conversation, "delay", broker_down)

    def run() -> AnalysisTask:
        analysis_tasks.process_analysis_task.run(task_id=task_id)
        db.expire_all()
        return db.get(AnalysisTask, task_id)

    try:
        yield db, run
    finally:
        db.rollback()
        db.get(AnalysisTask, task_id).conversation_id = None
        db.delete(db.get(Conversation, conversation.id))
        db.commit()


def _event(db, task) -> AnalysisTaskOutboxEvent | None:
    db.expire_all()
    return (
        db.query(AnalysisTaskOutboxEvent)
        .filter_by(task_id=task.id, event_type=SUMMARY_REQUESTED)
        .one_or_none()
    )


def _broker_up(monkeypatch) -> list[int]:
    sent: list[int] = []

    def delay(*, task_id):
        sent.append(task_id)
        return SimpleNamespace(id=f"summary-{len(sent)}")

    monkeypatch.setattr(summary_tasks.summarize_conversation, "delay", delay)
    return sent


def _deliver(task_id: int, sent: list[int]) -> int:
    """One Beat round; other tests' leftover events do not count."""
    before = sent.count(task_id)
    outbox_tasks.publish_pending_analysis_task_events()
    return sent.count(task_id) - before


def _lease_ends(db, event) -> None:
    event.publish_lease_expires_at = database_now(db) - timedelta(seconds=1)
    db.commit()


def test_a_summary_the_broker_refused_is_delivered_later(published, monkeypatch):
    db, run = published
    task = run()
    assert task.status == "completed"
    assert _event(db, task).status == "pending"

    outbox_tasks.publish_pending_analysis_task_events()  # the broker is still down
    event = _event(db, task)
    assert (event.status, event.last_error) == ("pending", "broker_publish_failed")

    celery_task_id = task.celery_task_id
    sent = _broker_up(monkeypatch)
    assert _deliver(task.id, sent) == 1
    assert _event(db, task).status == "broker_accepted"
    # The task's own delivery record is not the summary's.
    assert db.get(AnalysisTask, task.id).celery_task_id == celery_task_id


def test_an_approved_draft_requests_its_summary_when_it_publishes(
    published,
    task_row,  # noqa: F811
):
    db, run = published
    task = db.get(AnalysisTask, task_row[1])
    task.result_data = {"review_publish_only": True, "report_draft": REPORT}
    db.commit()

    task = run()
    assert task.result_data["publication"]["reason_code"] == "human_review_approved"
    assert _event(db, task).status == "pending"


def test_a_summary_event_that_cannot_be_written_leaves_the_publication(
    published, monkeypatch
):
    db, run = published

    def broken(db, **_kwargs):
        db.add(AnalysisTaskOutboxEvent(task_id=None, event_type="x", payload={}))
        db.flush()

    monkeypatch.setattr(analysis_tasks, "create_conversation_summary_event", broken)
    task = run()
    assert task.status == "completed"
    assert task.result_data["report"]["confirmed_facts"]
    assert _event(db, task) is None


@pytest.mark.parametrize(
    "write",
    [
        "create_conversation_summary_event",
        "persist_report_memory",  # #242
        "append_workflow_event",  # #242: the plan rule shadow
    ],
)
def test_a_lost_connection_in_an_optional_step_is_retried(
    published,
    task_row,  # noqa: F811
    monkeypatch,
    write,
):
    db, run = published

    def lost(db, *, event_type="plan_rule_shadow", **_kwargs):
        if event_type == "plan_rule_shadow":
            db.execute(text("select pg_terminate_backend(pg_backend_pid())"))

    monkeypatch.setattr(analysis_tasks, write, lost)
    with pytest.raises(analysis_tasks.RetryableAnalysisTaskError):
        run()
    db.expire_all()
    assert db.get(AnalysisTask, task_row[1]).status == "retrying"


def test_an_open_summary_is_not_reported_as_a_stuck_request(published):
    db, run = published

    def counts():
        return [(row[0], row[1]) for row in db.execute(QUERIES["outbox_unclaimed"])]

    before = counts()
    task = run()
    assert _event(db, task).status == "pending"
    assert counts() == before


def test_a_publication_that_rolls_back_leaves_no_summary_event(
    published,
    task_row,  # noqa: F811
    monkeypatch,
):
    db, run = published
    real = analysis_tasks._queue_summary

    def fails_after_the_event(*args):
        real(*args)
        raise ValueError("publish broken")

    monkeypatch.setattr(analysis_tasks, "_queue_summary", fails_after_the_event)
    with pytest.raises(ValueError):
        run()
    db.expire_all()
    task = db.get(AnalysisTask, task_row[1])
    assert task.status == "failed"
    assert _event(db, task) is None


def test_a_redelivered_task_message_does_not_close_the_summary_event(published):
    db, run = published
    task = run()
    assert (
        claim_execution(db, task_id=task.id, celery_task_id="again", worker_id="w2")
        is None
    )
    assert _event(db, task).status == "pending"


def test_a_summary_that_crashes_runs_again_after_its_lease(published, monkeypatch):
    db, run = published
    task = run()
    sent = _broker_up(monkeypatch)
    assert _deliver(task.id, sent) == 1

    def crash(*_args):
        raise RuntimeError("database gone")

    monkeypatch.setattr(summary_tasks, "run_summary", crash)
    with pytest.raises(RuntimeError):
        summary_tasks.summarize_conversation.run(task_id=task.id)
    assert _deliver(task.id, sent) == 0  # still leased

    # A second message inside the lease does not run the summary twice.
    runs: list[int] = []

    def works(_db, task_id, _gateway):
        runs.append(task_id)
        return "saved"

    monkeypatch.setattr(summary_tasks, "run_summary", works)
    assert summary_tasks.summarize_conversation.run(task_id=task.id) == "no_event"
    assert runs == []

    _lease_ends(db, _event(db, task))
    assert _deliver(task.id, sent) == 1
    assert summary_tasks.summarize_conversation.run(task_id=task.id) == "saved"
    assert _event(db, task).status == "worker_claimed"
    assert _deliver(task.id, sent) == 0


def test_a_summary_that_keeps_crashing_stops(published, monkeypatch):
    db, run = published
    task = run()

    def crash(*_args):
        raise RuntimeError("always")

    monkeypatch.setattr(summary_tasks, "run_summary", crash)
    for _ in range(3):
        with pytest.raises(RuntimeError):
            summary_tasks.summarize_conversation.run(task_id=task.id)
        _lease_ends(db, _event(db, task))
    assert summary_tasks.summarize_conversation.run(task_id=task.id) == "no_event"
    event = _event(db, task)
    assert (event.status, event.last_error) == ("cancelled", "summary_runs_exhausted")


def test_a_summary_switched_off_meanwhile_closes_its_event(published, monkeypatch):
    db, run = published
    task = run()
    monkeypatch.setattr(get_settings(), "conversation_summary_mode", "off")
    assert summary_tasks.summarize_conversation.run(task_id=task.id) == "off"
    assert _event(db, task).status == "worker_claimed"
