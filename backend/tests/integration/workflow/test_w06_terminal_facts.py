"""W0-6: a finished task says why it stopped, and says when."""

from datetime import timedelta

import pytest
from app.core.settings import get_settings
from app.modules.workflow.lifecycle.execution import (
    claim_execution,
    finish_execution,
    recover_expired_executions,
    settle_stranded_task,
    transition_execution,
)
from app.modules.workflow.models import AnalysisTask
from app.modules.workflow.repository import cancel_task


@pytest.fixture
def claimed(db_session, test_user):
    task = AnalysisTask(
        user_id=test_user.id, question="销售额", status="queued", stage="queued"
    )
    db_session.add(task)
    db_session.commit()
    execution = claim_execution(
        db_session, task_id=task.id, celery_task_id="c", worker_id="w"
    )
    return task, execution.attempt


def _retry_then_reclaim(db_session, task, attempt):
    """An earlier round failed and was retried; a new round claims the task."""
    transition_execution(
        db_session,
        attempt=attempt,
        task_status="retrying",
        stage="retrying",
        attempt_status="retrying",
        error_type="OperationalError",
        error_message="分析服务暂时不可用。",
        recovery_instruction="retry_same_execution_scope",
        next_node=None,
    )
    db_session.commit()
    return claim_execution(
        db_session, task_id=task.id, celery_task_id="c2", worker_id="w"
    ).attempt


def test_an_earlier_failure_does_not_outlive_a_finished_round(db_session, claimed):
    task, attempt = claimed
    attempt = _retry_then_reclaim(db_session, task, attempt)
    assert finish_execution(
        db_session,
        attempt=attempt,
        task_status="completed",
        result_summary="ok",
        result_data={},
        error_message=None,
    )
    db_session.refresh(task)
    assert (task.error_type, task.error_message) == (None, None)


@pytest.mark.parametrize("status", ["partial", "failed"])
def test_a_stopped_round_records_when(db_session, claimed, status):
    task, attempt = claimed
    transition_execution(
        db_session,
        attempt=attempt,
        task_status=status,
        stage="completed",
        attempt_status=status,
        error_type="model_budget_exhausted",
        error_message="stop",
        recovery_instruction="terminal",
        next_node=None,
    )
    db_session.commit()
    db_session.refresh(task)
    assert task.completed_at is not None


def test_a_cancelled_task_records_when(db_session, claimed):
    task, _attempt = claimed
    cancel_task(db_session, task)
    db_session.commit()
    db_session.refresh(task)
    assert task.completed_at is not None


# W1-2a: the failures nobody's Worker reports also say when they happened.
def test_a_task_out_of_attempts_records_when_at_the_claim(db_session, test_user):
    task = AnalysisTask(
        user_id=test_user.id,
        question="销售额",
        status="retrying",
        stage="retrying",
        attempt_count=get_settings().analysis_task_max_attempts,
    )
    db_session.add(task)
    db_session.commit()
    assert (
        claim_execution(db_session, task_id=task.id, celery_task_id="c", worker_id="w")
        is None
    )
    db_session.refresh(task)
    assert (task.status, task.error_type) == ("failed", "TaskAttemptsExhausted")
    assert task.completed_at is not None


def test_a_task_out_of_attempts_records_when_at_the_recovery(db_session, claimed):
    task, attempt = claimed
    task.attempt_count = get_settings().analysis_task_max_attempts
    db_session.commit()
    recover_expired_executions(
        db_session, now=attempt.lease_expires_at + timedelta(seconds=1)
    )
    db_session.refresh(task)
    assert (task.status, task.error_type) == ("failed", "TaskAttemptsExhausted")
    assert task.completed_at is not None


def test_a_dead_lettered_task_records_when(db_session, test_user):
    task = AnalysisTask(
        user_id=test_user.id, question="销售额", status="retrying", stage="retrying"
    )
    db_session.add(task)
    db_session.commit()
    outcome = settle_stranded_task(
        db_session,
        task_id=task.id,
        max_redeliveries=0,
        max_stranded=timedelta(minutes=30),
    )
    assert outcome == "exhausted"
    db_session.commit()
    db_session.refresh(task)
    assert task.status == "failed"
    assert task.completed_at is not None
