"""W0-1 / W0-6 at the worker: a rejected report and a spent retry budget end
the task with their own reason instead of crashing into the generic path."""

from uuid import uuid4

import app.modules.workflow.tasks as analysis_tasks
import pytest
from app.db.session import SessionLocal
from app.modules.identity.models import User
from app.modules.workflow.lifecycle.checkpoint import WorkflowCheckpoint
from app.modules.workflow.lifecycle.execution_attempt import TaskExecutionAttempt
from app.modules.workflow.models import AnalysisTask
from app.modules.workflow.tasks import process_analysis_task
from tests.integration.workflow.test_tasks import _delete_created_records
from tests.unit.reviews.test_review_service import _completed_draft


@pytest.fixture
def task_row():
    db = SessionLocal()
    suffix = uuid4().hex
    user = User(name=f"w01-{suffix}", api_key=f"w01-{suffix}")
    db.add(user)
    db.commit()
    task = AnalysisTask(
        user_id=user.id, question="销售额", status="queued", stage="queued"
    )
    db.add(task)
    db.commit()
    try:
        yield db, task.id
    finally:
        _delete_created_records(db, task.id, user.id)


def _last_recovery(db, task_id):
    return (
        db.query(WorkflowCheckpoint.recovery_instruction)
        .join(
            TaskExecutionAttempt,
            WorkflowCheckpoint.execution_attempt_id == TaskExecutionAttempt.id,
        )
        .filter(TaskExecutionAttempt.task_id == task_id)
        .order_by(WorkflowCheckpoint.id.desc())
        .first()[0]
    )


def test_a_report_rejected_before_saving_is_not_published(monkeypatch, task_row):
    db, task_id = task_row
    # Cites a chunk outside the (empty) frozen document scope.
    draft = _completed_draft(chunk_id=987_654_321)
    monkeypatch.setattr(
        analysis_tasks,
        "run_analysis",
        lambda *a, **k: {
            "plan": {"action": "analyze", "route": "hybrid"},
            "terminal_result": None,
            "final_answer": "销售额下降，可能因为客户减少采购。",
            "review_result": {"review_status": "completed", "report": draft},
        },
    )
    process_analysis_task.run(task_id=task_id)
    db.expire_all()
    task = db.get(AnalysisTask, task_id)
    assert task.status == "incomplete"
    assert task.result_data["report"] is None
    assert task.result_data["publication"]["reason_code"] == (
        "deterministic_validation_failed"
    )
    assert "客户减少采购" not in (task.result_summary or "")


def test_a_spent_retry_budget_fails_with_its_own_reason(monkeypatch, task_row):
    db, task_id = task_row

    def down(*_a, **_k):
        raise ConnectionError("redis down")

    monkeypatch.setattr(analysis_tasks, "run_analysis", down)
    monkeypatch.setattr(
        analysis_tasks,
        "_retry_exhausted",
        lambda *_a, **_k: (
            "ConnectionError",
            "分析服务暂时不可用。",
            "retry_budget_exhausted",
        ),
    )
    process_analysis_task.run(task_id=task_id)
    db.expire_all()
    task = db.get(AnalysisTask, task_id)
    assert (task.status, task.error_type) == ("failed", "ConnectionError")
    assert _last_recovery(db, task_id) == "retry_budget_exhausted"
