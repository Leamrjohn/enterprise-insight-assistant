"""#369: the model call a cancelled task's Worker was in when it died."""

import pytest
from app.db.clock import database_now
from app.modules.runtime.model_governance import (
    model_call_scope,
    record_model_call,
    reserve_model_call,
)
from app.modules.workflow import outbox_tasks, tasks
from app.modules.workflow.audit.model_call import ModelCallRecord
from app.modules.workflow.lifecycle.execution import claim_execution
from app.modules.workflow.models import AnalysisTask
from app.modules.workflow.repository import cancel_task

MODEL = {"provider": "openai", "model_name": "test-model"}


@pytest.fixture
def in_call(db_session, test_user):
    """A running task whose Worker waits for a model's answer."""
    price = {"prompt_per_1k": "0.01", "completion_per_1k": "0.02"}
    task = AnalysisTask(
        user_id=test_user.id,
        question="销售额",
        status="queued",
        stage="queued",
        model_policy_snapshot={
            "model_pricing": {
                "version": "v1",
                "entries": [{"price_id": "p", "parameters": {}, **MODEL, **price}],
            }
        },
        model_budget_snapshot={
            "max_calls": 3,
            "max_calls_per_node": 3,
            "max_total_tokens": 1000,
            "max_cost": "1.00",
        },
    )
    db_session.add(task)
    db_session.commit()
    attempt = claim_execution(
        db_session, task_id=task.id, celery_task_id="c", worker_id="w"
    ).attempt
    with model_call_scope(db_session, task=task, attempt=attempt, node_name="planner"):
        scope = reserve_model_call(
            **MODEL, estimated_prompt_tokens=20, reserved_completion_tokens=30
        )
    return task, attempt, scope


@pytest.fixture
def beat(db_session, monkeypatch):
    """Run the periodic recovery; return the ids of the tasks it delivered."""
    delivered: list[int] = []
    monkeypatch.setattr(outbox_tasks, "SessionLocal", lambda: db_session)
    monkeypatch.setattr(db_session, "close", db_session.rollback)
    monkeypatch.setattr(
        tasks.process_analysis_task,
        "delay",
        lambda *, task_id: delivered.append(task_id),
    )

    def run() -> list[int]:
        outbox_tasks.recover_expired_analysis_executions()
        db_session.expire_all()
        return delivered

    return run


def _call(db_session, task) -> ModelCallRecord:
    return db_session.query(ModelCallRecord).filter_by(task_id=task.id).one()


def _end_lease(db_session, attempt) -> None:
    attempt.lease_expires_at = database_now(db_session)
    db_session.commit()


def test_the_call_a_dead_worker_left_is_settled_after_its_lease(
    db_session, in_call, beat
) -> None:
    task, attempt, _scope = in_call
    before = dict(task.model_budget_usage)
    cancel_task(db_session, task)
    db_session.commit()

    # While its lease runs, the Worker may still get the answer and its real cost.
    beat()
    assert _call(db_session, task).billing_status == "reserved"

    _end_lease(db_session, attempt)
    for _ in range(2):  # the second run finds nothing left to count
        assert task.id not in beat()
        call = _call(db_session, task)
        assert (call.billing_status, call.result_category, call.error_code) == (
            "unknown",
            "unknown",
            "execution_lease_expired_before_settlement",
        )
        assert call.settled_at is not None
        # Nothing is given back: the call may have been billed.
        assert task.model_budget_usage == {**before, "unknown_cost_calls": 1}
        assert (task.status, attempt.status) == ("cancelled", "cancelled")


def test_a_worker_that_lives_still_settles_the_real_cost(
    db_session, in_call, beat
) -> None:
    task, attempt, scope = in_call
    cancel_task(db_session, task)
    db_session.commit()

    record_model_call(
        scope, **MODEL, prompt_tokens=10, completion_tokens=5, result_category="success"
    )
    _end_lease(db_session, attempt)
    beat()

    call = _call(db_session, task)
    assert (call.billing_status, call.error_code) == ("settled", None)
    assert str(call.cost) == "0.000200"
    assert "unknown_cost_calls" not in task.model_budget_usage


def test_a_call_left_before_this_fix_is_not_rewritten(
    db_session, in_call, beat
) -> None:
    task, attempt, _scope = in_call
    # What a cancel wrote before #369: no mark on the call.
    task.status = attempt.status = "cancelled"
    task.active_execution_id = None
    _end_lease(db_session, attempt)

    beat()

    assert _call(db_session, task).billing_status == "reserved"
