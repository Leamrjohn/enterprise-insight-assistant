"""#243: the vector of a new report memory goes through the outbox, so a crash or
a broker failure after the commit does not lose it."""

from datetime import timedelta
from types import SimpleNamespace

import app.modules.workflow.tasks as analysis_tasks
import pytest
from app.db.clock import database_now
from app.modules.memory import service as memory_service
from app.modules.memory.models import AnalysisMemory
from app.modules.organizations.models import Company
from app.modules.runtime.context.policies.summary import SUMMARY
from app.modules.workflow import memory_tasks, outbox_tasks
from app.modules.workflow.audit.model_call import ModelCallRecord
from app.modules.workflow.delivery.outbox_models import AnalysisTaskOutboxEvent
from app.modules.workflow.lifecycle.execution_attempt import TaskExecutionAttempt
from app.modules.workflow.models import AnalysisTask
from app.tool_service import writes
from tests.integration.workflow.test_w04_timeout_recover import (
    company_task,  # noqa: F401
)

VECTOR = [1.0] + [0.0] * (memory_service.MEMORY_EMBEDDING_DIM - 1)


class _Embedder:
    def __init__(self) -> None:
        self.calls = 0
        self.error: Exception | None = None

    def embed(self, _text: str) -> list[float]:
        self.calls += 1
        if self.error is not None:
            raise self.error
        return VECTOR


@pytest.fixture
def embedder(monkeypatch) -> _Embedder:
    fake = _Embedder()
    monkeypatch.setattr(memory_service, "_default_embedder", lambda: fake)
    return fake


@pytest.fixture
def ct(monkeypatch, company_task):  # noqa: F811
    monkeypatch.setattr(
        analysis_tasks, "run_analysis", lambda *_a, **_k: company_task.kept
    )
    return company_task


def _publish(ct) -> AnalysisTask:
    analysis_tasks.process_analysis_task.run(task_id=ct.id)
    ct.db.expire_all()
    return ct.db.get(AnalysisTask, ct.id)


def _memory(ct) -> AnalysisMemory | None:
    ct.db.expire_all()
    return ct.db.query(AnalysisMemory).filter_by(source_task_id=ct.id).one_or_none()


def _event(ct) -> AnalysisTaskOutboxEvent | None:
    ct.db.expire_all()
    return (
        ct.db.query(AnalysisTaskOutboxEvent)
        .filter_by(task_id=ct.id, event_type="memory.embedding_requested")
        .one_or_none()
    )


def _lease_ends(ct) -> None:
    _event(ct).publish_lease_expires_at = database_now(ct.db) - timedelta(seconds=1)
    ct.db.commit()


def _run(ct) -> str:
    return memory_tasks.embed_report_memory.run(task_id=ct.id)


def test_a_vector_the_broker_refused_is_delivered_later(ct, embedder, monkeypatch):
    def broker_down(**_kwargs):
        raise ConnectionError("broker down")

    monkeypatch.setattr(memory_tasks.embed_report_memory, "delay", broker_down)
    assert _publish(ct).status == "completed"
    assert _event(ct).status == "pending"

    outbox_tasks.publish_pending_analysis_task_events()
    event = _event(ct)
    assert (event.status, event.last_error) == ("pending", "broker_publish_failed")

    sent: list[int] = []

    def delay(*, task_id):
        sent.append(task_id)
        return SimpleNamespace(id="memory-1")

    monkeypatch.setattr(memory_tasks.embed_report_memory, "delay", delay)
    outbox_tasks.publish_pending_analysis_task_events()
    assert sent.count(ct.id) == 1
    assert _memory(ct).embedding is None

    assert _run(ct) == "saved"
    assert list(_memory(ct).embedding) == VECTOR
    assert _event(ct).status == "worker_claimed"
    assert _run(ct) == "no_event"
    assert embedder.calls == 1


def test_a_vector_that_crashes_runs_again_after_its_lease(ct, embedder):
    _publish(ct)
    embedder.error = RuntimeError("model not loaded")
    with pytest.raises(RuntimeError):
        _run(ct)
    embedder.error = None
    assert _run(ct) == "no_event"  # still leased
    assert _memory(ct).embedding is None

    _lease_ends(ct)
    assert _run(ct) == "saved"
    assert _memory(ct).embedding is not None


def test_a_crash_between_the_vector_and_its_event_computes_nothing_twice(
    ct, embedder, monkeypatch
):
    _publish(ct)
    settle = memory_tasks.settle_follow_up_event

    def crash(*_args, **_kwargs):
        raise RuntimeError("worker gone")

    monkeypatch.setattr(memory_tasks, "settle_follow_up_event", crash)
    with pytest.raises(RuntimeError):
        _run(ct)
    assert _memory(ct).embedding is not None

    monkeypatch.setattr(memory_tasks, "settle_follow_up_event", settle)
    _lease_ends(ct)
    assert _run(ct) == "skipped"
    assert _event(ct).status == "worker_claimed"
    assert embedder.calls == 1


def test_a_vector_leaves_the_call_of_a_running_summary_alone(ct, embedder):
    task = _publish(ct)
    attempt = ct.db.query(TaskExecutionAttempt).filter_by(task_id=ct.id).one()
    call = ModelCallRecord(
        task_id=ct.id,
        execution_attempt_id=attempt.id,
        node_name=SUMMARY.node,
        provider="test",
        model_name="test-model",
        billing_status="reserved",
        result_category="reserved",
    )
    ct.db.add(call)
    ct.db.commit()
    before = dict(task.model_budget_usage or {})

    assert _run(ct) == "saved"
    ct.db.expire_all()
    assert call.billing_status == "reserved"
    assert (ct.db.get(AnalysisTask, ct.id).model_budget_usage or {}) == before


def test_a_memory_forgotten_before_its_vector_gets_one_when_restored(ct, embedder):
    """#365: the first request was settled while the memory was not active."""
    user_id = _publish(ct).user_id
    memory = _memory(ct)
    memory_service.forget_memory(ct.db, memory, actor_user_id=user_id, reason="x")
    ct.db.commit()
    assert _run(ct) == "skipped"

    operation = SimpleNamespace(
        result={"memory_id": memory.id, "previous_status": "active"},
        actor_id=user_id,
    )
    writes.undo_forget(ct.db, operation)
    ct.db.commit()
    assert _run(ct) == "saved"
    assert list(_memory(ct).embedding) == VECTOR


def test_a_vector_that_keeps_crashing_stops(ct, embedder):
    _publish(ct)
    embedder.error = RuntimeError("always")
    for _ in range(3):
        with pytest.raises(RuntimeError):
            _run(ct)
        _lease_ends(ct)
    assert _run(ct) == "no_event"
    event = _event(ct)
    assert (event.status, event.last_error) == (
        "cancelled",
        "memory_embedding_runs_exhausted",
    )


def test_an_event_that_cannot_be_written_leaves_no_memory_without_one(ct, monkeypatch):
    def broken(db, **_kwargs):
        db.add(AnalysisTaskOutboxEvent(task_id=None, event_type="x", payload={}))
        db.flush()

    monkeypatch.setattr(analysis_tasks, "create_memory_embedding_event", broken)
    task = _publish(ct)
    assert task.status == "completed"
    assert task.result_data["report"]["confirmed_facts"]
    assert _memory(ct) is None
    assert _event(ct) is None


def test_a_publication_that_rolls_back_leaves_neither(ct, monkeypatch):
    def broken(*_args):
        raise ValueError("publish broken")

    monkeypatch.setattr(analysis_tasks, "_queue_summary", broken)
    with pytest.raises(ValueError):
        _publish(ct)
    assert _memory(ct) is None
    assert _event(ct) is None


def test_a_memory_of_another_company_is_not_touched(ct, embedder):
    _publish(ct)
    task = ct.db.get(AnalysisTask, ct.id)
    own_company_id = task.company_id
    other = Company(name=f"other-{ct.id}")
    ct.db.add(other)
    ct.db.flush()
    task.company_id = other.id
    ct.db.commit()
    try:
        assert _run(ct) == "skipped"
        assert embedder.calls == 0
        assert _memory(ct).embedding is None
    finally:
        ct.db.get(AnalysisTask, ct.id).company_id = own_company_id
        ct.db.flush()
        ct.db.delete(ct.db.get(Company, other.id))
        ct.db.commit()
