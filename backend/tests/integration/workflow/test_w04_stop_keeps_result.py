"""W0-4: a budget or time stop publishes the last reviewed result, through the
same validation and review path; with nothing kept it does not claim otherwise."""

import app.modules.workflow.tasks as analysis_tasks
import pytest
from app.modules.runtime.model_governance import ModelBudgetExceeded
from app.modules.workflow.models import AnalysisTask
from app.modules.workflow.tasks import process_analysis_task
from tests.integration.workflow.test_w01_w06_worker_stops import task_row  # noqa: F401

REPORT = {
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
}
KEPT = {
    "plan": {"action": "analyze", "route": "data_only"},
    "final_answer": "销售额为 100。",
    "review_result": {"review_status": "completed", "report": REPORT},
}


def _stop(*_a, **_k):
    raise ModelBudgetExceeded("model budget spent")


@pytest.fixture
def stopped(monkeypatch):
    monkeypatch.setattr(analysis_tasks, "run_analysis", _stop)

    def kept(state):
        monkeypatch.setattr(
            analysis_tasks, "latest_workflow_state", lambda *_a, **_k: state
        )

    return kept


def test_the_kept_result_publishes_as_partial(stopped, task_row):  # noqa: F811
    db, task_id = task_row
    stopped(KEPT)
    process_analysis_task.run(task_id=task_id)
    db.expire_all()
    task = db.get(AnalysisTask, task_id)
    assert task.status == "partial"
    assert task.result_data["report"]["confirmed_facts"]
    assert task.result_data["publication"]["reason_code"] == "model_budget_exhausted"


def test_nothing_kept_does_not_claim_a_kept_result(stopped, task_row):  # noqa: F811
    db, task_id = task_row
    stopped(None)
    process_analysis_task.run(task_id=task_id)
    db.expire_all()
    task = db.get(AnalysisTask, task_id)
    assert task.status == "partial"
    assert "已保留" not in (task.result_summary or "")


@pytest.mark.parametrize(
    ("status", "data", "retryable"),
    [
        ("partial", {"publication": {"reason_code": "model_budget_exhausted"}}, True),
        ("partial", {"publication": {"reason_code": "task_deadline_exceeded"}}, True),
        ("partial", {"type": "model_budget_exhausted"}, True),
        ("partial", {"publication": {"reason_code": "report_partial"}}, False),
    ],
)
def test_a_stopped_partial_may_be_retried(status, data, retryable):
    from types import SimpleNamespace

    from app.modules.conversations.service import _stopped_early

    task = SimpleNamespace(status=status, result_data=data)
    assert _stopped_early(task) is retryable
