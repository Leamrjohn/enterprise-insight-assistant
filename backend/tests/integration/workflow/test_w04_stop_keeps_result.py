"""W0-4: a budget or time stop publishes the last reviewed result, through the
same validation and review path; with nothing kept it does not claim otherwise."""

import app.modules.workflow.tasks as analysis_tasks
import pytest
from app.modules.conversations.service import _stopped_early
from app.modules.runtime.model_governance import ModelBudgetExceeded
from app.modules.workflow.models import AnalysisTask
from app.modules.workflow.tasks import process_analysis_task
from tests.integration.workflow.test_w01_w06_worker_stops import task_row  # noqa: F401

REPORT = {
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


CLEARED = {"plan": KEPT["plan"], "external_retry_count": 1}


@pytest.fixture
def stopped(monkeypatch):
    """The real worker checkpoint callback records the given states, in order,
    before the model budget runs out."""

    def kept(*states):
        def run(*_a, checkpoint_callback, **_k):
            for state in states:
                checkpoint_callback("reviewer_node", "smart_router_node", state)
            raise ModelBudgetExceeded("model budget spent")

        monkeypatch.setattr(analysis_tasks, "run_analysis", run)

    return kept


def _finish(task_row):  # noqa: F811
    db, task_id = task_row
    process_analysis_task.run(task_id=task_id)
    db.expire_all()
    return db.get(AnalysisTask, task_id)


def test_the_kept_result_publishes_as_a_partial_answer(stopped, task_row):  # noqa: F811
    stopped(KEPT)
    task = _finish(task_row)
    assert task.status == "completed"
    assert task.answered_partially
    assert _stopped_early(task)  # still retryable
    assert task.result_data["report"]["confirmed_facts"]
    assert task.result_data["publication"]["reason_code"] == "model_budget_exhausted"


def test_a_retry_that_cleared_the_review_still_finds_the_earlier_one(
    stopped,
    task_row,  # noqa: F811
):
    # antigravity #2002: the router clears the review before the next round,
    # so the stop lands after a checkpoint without it.
    stopped(KEPT, CLEARED)
    task = _finish(task_row)
    assert task.result_data["publication"]["reason_code"] == "model_budget_exhausted"
    assert task.result_data["report"]["confirmed_facts"]


def test_a_review_that_failed_its_checks_is_not_kept(stopped, task_row):  # noqa: F811
    failed = {
        **KEPT,
        "review_result": {
            **KEPT["review_result"],
            "review_outcome": "validation_failed",
        },
    }
    stopped(failed)
    task = _finish(task_row)
    assert task.result_data.get("report") is None
    assert _stopped_early(task)  # still the budget stop, so still retryable
    assert "已保留" not in (task.result_summary or "")


def test_a_report_the_final_gate_rejects_is_not_kept(stopped, task_row):  # noqa: F811
    cites_unknown_chunk = {
        **KEPT,
        "review_result": {
            **KEPT["review_result"],
            "report": {
                **REPORT,
                "document_findings": [
                    {
                        "finding_id": "d1",
                        "statement": "资料。",
                        "citation_chunk_ids": [999999],
                    }
                ],
            },
        },
    }
    stopped(cites_unknown_chunk)
    task = _finish(task_row)
    assert task.result_data.get("report") is None
    assert _stopped_early(task)  # still the budget stop, so still retryable


def test_nothing_kept_does_not_claim_a_kept_result(stopped, task_row):  # noqa: F811
    stopped()
    task = _finish(task_row)
    assert task.status == "incomplete"
    assert "已保留" not in (task.result_summary or "")


@pytest.mark.parametrize(
    ("status", "data", "retryable"),
    [
        ("partial", {"publication": {"reason_code": "model_budget_exhausted"}}, True),
        ("partial", {"publication": {"reason_code": "task_deadline_exceeded"}}, True),
        (
            "completed",
            {"publication": {"reason_code": "task_attempts_exhausted"}},
            True,
        ),
        (
            "completed",
            {"publication": {"reason_code": "step_interrupted_twice"}},
            True,
        ),
        ("partial", {"type": "model_budget_exhausted"}, True),
        ("partial", {"publication": {"reason_code": "report_partial"}}, False),
    ],
)
def test_a_stopped_partial_may_be_retried(status, data, retryable):
    from types import SimpleNamespace

    from app.modules.conversations.service import _stopped_early

    task = SimpleNamespace(status=status, result_data=data)
    assert _stopped_early(task) is retryable


def test_a_finished_graph_is_saved_again_without_rerunning_it(
    monkeypatch,
    task_row,  # noqa: F811
):
    # W1-3a: the graph reached its end, then saving failed.  The retry saves
    # that state and does not run the model nodes a second time.
    db, task_id = task_row
    calls = []

    def first_run(*_a, checkpoint_callback, **_k):
        calls.append("graph")
        checkpoint_callback("reviewer_node", None, KEPT)
        return KEPT

    real_save = analysis_tasks._save_workflow_result
    saves = []

    def flaky_save(*args, **kwargs):
        saves.append(1)
        if len(saves) == 1:
            raise ConnectionError("database went away while saving")
        return real_save(*args, **kwargs)

    monkeypatch.setattr(analysis_tasks, "run_analysis", first_run)
    monkeypatch.setattr(analysis_tasks, "_save_workflow_result", flaky_save)
    with pytest.raises(Exception):  # noqa: B017 - Celery retry or the error itself
        process_analysis_task.run(task_id=task_id)
    db.expire_all()
    task = db.get(AnalysisTask, task_id)
    task.status = "queued"  # what the retry delivery hands the next worker
    db.commit()
    process_analysis_task.run(task_id=task_id)
    db.expire_all()
    task = db.get(AnalysisTask, task_id)
    assert calls == ["graph"]
    assert task.status in {"completed", "partial"}
    assert task.result_data["report"]["confirmed_facts"]


def test_a_tampered_finished_snapshot_is_run_again(
    monkeypatch,
    task_row,  # noqa: F811
):
    # antigravity #2013: reuse passes the same hash check as the event fold.
    from app.modules.workflow.lifecycle.checkpoint import WorkflowCheckpoint
    from sqlalchemy.orm.attributes import flag_modified

    db, task_id = task_row
    calls = []

    def run(*_a, checkpoint_callback, **_k):
        calls.append("graph")
        checkpoint_callback("reviewer_node", None, KEPT)
        return KEPT

    def broken_save(*_a, **_k):
        raise ConnectionError("database went away while saving")

    monkeypatch.setattr(analysis_tasks, "run_analysis", run)
    monkeypatch.setattr(analysis_tasks, "_save_workflow_result", broken_save)
    with pytest.raises(Exception):  # noqa: B017 - Celery retry or the error itself
        process_analysis_task.run(task_id=task_id)
    checkpoint = (
        db.query(WorkflowCheckpoint)
        .filter(WorkflowCheckpoint.completed_node == "reviewer_node")
        .order_by(WorkflowCheckpoint.id.desc())
        .first()
    )
    checkpoint.state_patch["workflow_state"]["final_answer"] = "被改过的回答"
    flag_modified(checkpoint, "state_patch")
    task = db.get(AnalysisTask, task_id)
    task.status = "queued"
    db.commit()
    with pytest.raises(Exception):  # noqa: B017
        process_analysis_task.run(task_id=task_id)
    assert calls == ["graph", "graph"]
