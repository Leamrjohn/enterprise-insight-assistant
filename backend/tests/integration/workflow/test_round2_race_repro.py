"""Round 2 reproductions: two writers on one task must leave one winner.

Each test states the agreed behaviour, so it fails while the defect exists.
The first writer pauses after it read the row and before it commits.  The second
then runs on its own connection until it ends, or until PostgreSQL reports that
it waits for the first one's lock.  No step depends on a guessed delay.
"""

from threading import Thread
from time import monotonic, sleep
from uuid import uuid4

import pytest
from app.db.session import SessionLocal, set_tenant_scope
from app.modules.conversations.models import Conversation, ConversationMessage
from app.modules.identity.models import User
from app.modules.organizations.models import Company
from app.modules.reviews import service as reviews
from app.modules.reviews.models import ReviewRequest
from app.modules.workflow import service as workflow
from app.modules.workflow.delivery.outbox import AnalysisTaskOutboxEvent
from app.modules.workflow.lifecycle.execution import claim_execution, finish_execution
from app.modules.workflow.lifecycle.execution_attempt import TaskExecutionAttempt
from app.modules.workflow.models import AnalysisTask
from sqlalchemy import text
from tests.unit.reviews.test_review_service import _completed_draft

WAIT_SECONDS = 20


def _session(company_id):
    db = SessionLocal()
    set_tenant_scope(db, company_id)
    return db


@pytest.fixture
def rows(migrated_test_database):
    """One committed user, company, conversation, task and its message."""
    suffix = uuid4().hex
    db = SessionLocal()
    user = User(name=f"race-{suffix}", api_key=f"race-{suffix}")
    company = Company(name=f"race-{suffix}")
    db.add_all([user, company])
    db.flush()
    set_tenant_scope(db, company.id)
    conversation = Conversation(user_id=user.id, company_id=company.id)
    db.add(conversation)
    db.flush()
    task = AnalysisTask(
        user_id=user.id,
        company_id=company.id,
        conversation_id=conversation.id,
        question="race",
        status="queued",
        stage="queued",
    )
    db.add(task)
    db.flush()
    db.add(
        ConversationMessage(
            conversation_id=conversation.id,
            role="assistant",
            content="waiting",
            status="queued",
            analysis_task_id=task.id,
        )
    )
    db.commit()
    ids = user.id, company.id, task.id
    conversation_id = conversation.id
    db.close()
    yield ids
    db = _session(ids[1])
    for model in (AnalysisTaskOutboxEvent, TaskExecutionAttempt, ReviewRequest):
        db.query(model).filter(model.task_id == ids[2]).delete()
    db.query(ConversationMessage).filter_by(conversation_id=conversation_id).delete()
    db.query(AnalysisTask).filter(AnalysisTask.id == ids[2]).delete()
    db.query(Conversation).filter(Conversation.id == conversation_id).delete()
    db.query(Company).filter(Company.id == ids[1]).delete()
    db.query(User).filter(User.id == ids[0]).delete()
    db.commit()
    db.close()


class _Second:
    """The second writer: starts at the first one's pause, on its own connection."""

    def __init__(self, company_id, work):
        self.company_id, self.work = company_id, work
        self.thread = None
        self.outcome = None

    def _run(self):
        db = _session(self.company_id)
        try:
            self.outcome = self.work(db)
        except Exception as error:  # noqa: BLE001 - the test inspects it
            db.rollback()
            self.outcome = error
        finally:
            db.close()

    def start(self):
        self.thread = Thread(target=self._run, daemon=True)
        self.thread.start()
        deadline = monotonic() + WAIT_SECONDS
        with SessionLocal() as watcher:
            while self.thread.is_alive():
                waiting = watcher.execute(
                    text(
                        "SELECT count(*) FROM pg_stat_activity"
                        " WHERE datname = current_database()"
                        " AND cardinality(pg_blocking_pids(pid)) > 0"
                    )
                ).scalar_one()
                watcher.rollback()
                if waiting:
                    return
                assert monotonic() < deadline, "second writer neither ended nor waited"
                sleep(0.02)

    def won(self):
        """Wait for the end; True if it succeeded, False on a clear refusal."""
        assert self.thread is not None, "the first writer never reached its pause"
        self.thread.join(timeout=WAIT_SECONDS)
        assert not self.thread.is_alive(), "second writer never ended"
        assert isinstance(self.outcome, bool), repr(self.outcome)
        return self.outcome


def _message(db, task_id):
    return db.query(ConversationMessage).filter_by(analysis_task_id=task_id).one()


@pytest.mark.parametrize("first", ["cancel", "worker"])
def test_cancel_and_finish_have_one_winner(rows, monkeypatch, first):
    user_id, company_id, task_id = rows
    with _session(company_id) as db:
        execution = claim_execution(
            db, task_id=task_id, celery_task_id="c1", worker_id="w1"
        )
        attempt_id = execution.attempt.id
        db.commit()

    def finish(db, pause=lambda: None):
        """What the worker does: result and message in one commit."""
        saved = finish_execution(
            db,
            attempt=db.get(TaskExecutionAttempt, attempt_id),
            task_status="completed",
            result_summary="final answer",
            result_data={"report": {"status": "completed"}},
            error_message=None,
            commit=False,
        )
        if saved:
            message = _message(db, task_id)
            message.status, message.content = "completed", "final answer"
            db.flush()
        pause()
        db.commit()
        return saved

    def cancel(db):
        try:
            return workflow.cancel_task_service(db, task_id, user_id) is not None
        except workflow.TaskCannotBeCancelledError:
            db.rollback()
            return False

    if first == "cancel":
        second = _Second(company_id, finish)
        real = workflow.cancel_task

        def paused(db, task):
            second.start()
            return real(db, task)

        monkeypatch.setattr(workflow, "cancel_task", paused)
        with _session(company_id) as db:
            cancelled = cancel(db)
        finished = second.won()
    else:
        second = _Second(company_id, cancel)
        with _session(company_id) as db:
            finished = finish(db, pause=second.start)
        cancelled = second.won()

    assert finished != cancelled, f"finished={finished}, cancelled={cancelled}"
    with _session(company_id) as db:
        task = db.get(AnalysisTask, task_id)
        message = _message(db, task_id)
        expected = "completed" if finished else "cancelled"
        assert (
            task.status,
            db.get(TaskExecutionAttempt, attempt_id).status,
            message.status,
            task.active_execution_id,
        ) == (expected, expected, expected, None)
        assert (task.result_summary == "final answer") is finished
        assert (message.content == "final answer") is finished


@pytest.mark.parametrize("first", ["approve", "reject"])
def test_approve_and_reject_have_one_winner(rows, monkeypatch, first):
    user_id, company_id, task_id = rows
    with _session(company_id) as db:
        task = db.get(AnalysisTask, task_id)
        task.status = task.stage = "awaiting_review"
        # No document citations: the race, not document scope, is under test.
        draft = _completed_draft(chunk_id=1)
        draft["hypotheses"], draft["document_citations"] = [], []
        task.result_data = {"report_draft": draft}
        _message(db, task_id).status = "awaiting_review"
        request = ReviewRequest(
            task_id=task_id, company_id=company_id, reason_code="race"
        )
        db.add(request)
        db.commit()
        request_id = request.id

    def decide(name):
        def run(db):
            try:
                return (
                    getattr(reviews, f"{name}_review_request")(
                        db,
                        request_id=request_id,
                        company_id=company_id,
                        reviewer=db.get(User, user_id),
                        note=None,
                    )
                    is not None
                )
            except ValueError:  # the domain conflict: the other side won
                db.rollback()
                return False

        return run

    other = "reject" if first == "approve" else "approve"
    second = _Second(company_id, decide(other))
    pause_at = "queued" if first == "approve" else "incomplete"
    real = reviews.require_task_transition

    def transition(current, target):
        if target == pause_at:
            second.start()
        return real(current, target)

    monkeypatch.setattr(reviews, "require_task_transition", transition)
    with _session(company_id) as db:
        won = {first: decide(first)(db)}
    won[other] = second.won()

    assert won["approve"] != won["reject"], won
    with _session(company_id) as db:
        state = (
            db.get(ReviewRequest, request_id).status,
            db.get(AnalysisTask, task_id).status,
            _message(db, task_id).status,
            db.query(AnalysisTaskOutboxEvent).filter_by(task_id=task_id).count(),
        )
    assert state == (
        ("approved", "queued", "queued", 1)
        if won["approve"]
        else ("rejected", "incomplete", "incomplete", 0)
    )


def test_two_retries_leave_one_retry(rows, monkeypatch):
    from types import SimpleNamespace

    from app.modules.conversations import service as conversations
    from app.modules.organizations.models import BusinessDataSource, SchemaSnapshot

    user_id, company_id, task_id = rows
    with _session(company_id) as db:
        source = BusinessDataSource(
            company_id=company_id,
            name="race",
            connection_config={},
            credential_env_var="RACE_DSN",
            status="ready",
        )
        db.add(source)
        db.flush()
        snapshot = SchemaSnapshot(
            company_id=company_id,
            data_source_id=source.id,
            fingerprint="0" * 64,
            catalog={},
            discovered_by_user_id=user_id,
        )
        db.add(snapshot)
        db.flush()
        task = db.get(AnalysisTask, task_id)
        task.status, task.stage = "failed", "completed"
        task.data_source_id, task.schema_snapshot_id = source.id, snapshot.id
        conversation_id = task.conversation_id
        db.commit()
        source_id, snapshot_id = source.id, snapshot.id

    def retry(db):
        context = SimpleNamespace(
            user=db.get(User, user_id),
            company=db.get(Company, company_id),
            role="owner",
        )
        try:
            return (
                conversations.retry_conversation_task_service(
                    db,
                    conversation_id=conversation_id,
                    task_id=task_id,
                    context=context,
                )
                is not None
            )
        except ValueError:
            db.rollback()
            return False

    second = _Second(company_id, retry)
    real = conversations.get_task_document_ids

    def paused(db, *, task_id):
        if second.thread is None:  # only the first writer pauses
            second.start()
        return real(db, task_id=task_id)

    monkeypatch.setattr(conversations, "get_task_document_ids", paused)
    try:
        with _session(company_id) as db:
            first = retry(db)
        assert first != second.won(), "both retries succeeded or both failed"
        with _session(company_id) as db:
            assert db.query(AnalysisTask).filter_by(parent_task_id=task_id).count() == 1
    finally:
        with _session(company_id) as db:
            retries = [
                t.id for t in db.query(AnalysisTask).filter_by(parent_task_id=task_id)
            ]
            db.query(AnalysisTaskOutboxEvent).filter(
                AnalysisTaskOutboxEvent.task_id.in_(retries)
            ).delete()
            db.query(ConversationMessage).filter(
                ConversationMessage.analysis_task_id.in_(retries)
            ).delete()
            db.query(AnalysisTask).filter(AnalysisTask.id.in_(retries)).delete()
            task = db.get(AnalysisTask, task_id)
            task.data_source_id = task.schema_snapshot_id = None
            db.query(SchemaSnapshot).filter_by(id=snapshot_id).delete()
            db.query(BusinessDataSource).filter_by(id=source_id).delete()
            db.commit()


def test_an_approved_report_being_published_cannot_be_cancelled(rows):
    user_id, company_id, task_id = rows
    with _session(company_id) as db:
        task = db.get(AnalysisTask, task_id)
        task.result_data = {"review_publish_only": True}
        db.commit()
    with (
        _session(company_id) as db,
        pytest.raises(workflow.TaskCannotBeCancelledError),
    ):
        workflow.cancel_task_service(db, task_id, user_id)
    with _session(company_id) as db:
        assert db.get(AnalysisTask, task_id).status == "queued"
