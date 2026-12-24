"""W0-5: which stopped tasks may still report their data, and from what."""

from types import SimpleNamespace

import app.modules.workflow.tasks as analysis_tasks
import pytest
from app.modules.reporting.schemas import has_gaps

READY = {
    "status": "ready",
    "evidence": [{"purpose": "查询销售额", "columns": ["销售额"], "rows": [[100]]}],
}
STATE = {
    "plan": {"action": "analyze", "route": "hybrid"},
    "data_result": READY,
    "suspected_data": [],
}


def _kept(monkeypatch, saved, interrupted=frozenset()):
    monkeypatch.setattr(
        analysis_tasks, "latest_workflow_state", lambda _db, task_id: saved
    )
    monkeypatch.setattr(
        analysis_tasks, "nodes_interrupted_twice", lambda _db, task_id: interrupted
    )
    monkeypatch.setattr(analysis_tasks, "_update_stage", lambda *_a: None)
    return analysis_tasks._data_only_state(
        None,
        SimpleNamespace(
            id=1, question="销售额？", user_id=1, company_id=3, data_source_id=5
        ),
        SimpleNamespace(),
    )


def test_ready_data_is_reported_with_the_document_side_failed(monkeypatch):
    state = _kept(monkeypatch, STATE)
    report = state["review_result"]["report"]
    assert has_gaps(report["limitations"])
    assert report["confirmed_facts"]
    assert report["document_findings"] == []
    assert [item["code"] for item in report["limitations"]] == ["knowledge_unavailable"]
    assert "请稍后重试" in report["limitations"][0]["next_step"]
    assert state["review_result"]["semantic_review_error"]


def test_a_reviewer_that_stopped_the_worker_twice_is_not_run_again(monkeypatch):
    assert _kept(monkeypatch, STATE, {"data_node"}) is not None
    assert _kept(monkeypatch, STATE, {"reviewer_node"}) is None


def test_confirmed_no_records_is_kept_too(monkeypatch):
    none = {"status": "insufficient_evidence", "error_code": "no_matching_records"}
    assert _kept(monkeypatch, {**STATE, "data_result": none}) is not None


@pytest.mark.parametrize(
    "state",
    [
        None,
        {**STATE, "plan": {"route": "knowledge_only"}},
        {**STATE, "plan": {"route": "data_only"}},
        {**STATE, "data_result": {"status": "failed", "error_code": "x"}},
        # A review that ran and rejected the answer is never bypassed.
        {**STATE, "review_result": {"review_outcome": "validation_failed"}},
        # The document retry cleared a review that had already judged this data.
        {**STATE, "loop_history": [{"action": "retry_knowledge"}]},
    ],
)
def test_nothing_is_kept_otherwise(monkeypatch, state):
    assert _kept(monkeypatch, state) is None


def test_data_queried_again_after_a_replan_is_kept(monkeypatch):
    history = [{"action": "retry_knowledge"}, {"action": "replan"}]
    assert _kept(monkeypatch, {**STATE, "loop_history": history}) is not None


def test_a_report_that_fails_its_checks_is_not_kept(monkeypatch):
    rejected = {
        "review_result": {"report": {"x": 1}, "review_outcome": "validation_failed"}
    }
    monkeypatch.setattr(analysis_tasks, "reviewer_node", lambda _state: rejected)
    assert _kept(monkeypatch, STATE) is None
