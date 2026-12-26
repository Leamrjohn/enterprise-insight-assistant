"""W1-3a: what a resume restores is what the run last had."""

from datetime import datetime, timedelta, timezone

import pytest
from app.modules.workflow import tasks
from app.modules.workflow.lifecycle import event_fold
from app.modules.workflow.lifecycle.execution import (
    checkpoint_workflow_state,
    claim_execution,
    recover_expired_executions,
)
from app.modules.workflow.lifecycle.recovery import (
    RESUME_STATE_KEYS,
    recovery_decision_for_node,
)
from app.modules.workflow.models import AnalysisTask
from app.modules.workflow.orchestration.graph import build_workflow
from app.modules.workflow.orchestration.node_runner import (
    NodeStep,
    _checkpoint,
    run_node,
)


def _snapshot(state, update):
    saved = []
    _checkpoint(
        {**state, "checkpoint_callback": lambda *args: saved.append(args[2])},
        completed_node="smart_router_node",
        next_node="knowledge_node",
        update=update,
    )
    return saved[0]


def test_a_field_the_node_cleared_is_saved_as_cleared():
    snapshot = _snapshot(
        {"review_result": {"report": {}}, "final_answer": "旧回答"},
        {"review_result": None, "final_answer": None},
    )
    assert snapshot["review_result"] is None and snapshot["final_answer"] is None


def test_an_untouched_empty_field_is_still_left_out():
    assert "final_answer" not in _snapshot({"final_answer": None}, {})


def test_the_assumption_note_survives_a_resume():
    assumption = [{"slot": "time_range", "message": "按最近一个完整季度分析。"}]
    assert _snapshot({"assumptions": assumption}, {})["assumptions"] == assumption
    assert "assumptions" in event_fold.ALLOWED_RESUME_STATE_KEYS


def test_every_graph_node_has_a_recovery_decision():
    nodes = set(build_workflow().nodes)
    missing = {node for node in nodes if recovery_decision_for_node(node) is None}
    assert missing == set()


def test_a_new_plan_drops_the_last_rounds_assumption_and_scope():
    invalidated = set(recovery_decision_for_node("planner_node").invalidated_state_keys)
    assert {"assumptions", "scope_fingerprint"} <= invalidated


def test_one_list_for_checkpoint_fold_and_graph():
    assert event_fold.ALLOWED_RESUME_STATE_KEYS == frozenset(RESUME_STATE_KEYS)


def test_a_new_plan_keeps_the_suspected_data_the_worker_loaded():
    invalidated = recovery_decision_for_node("planner_node").invalidated_state_keys
    assert "suspected_data" not in invalidated


def test_a_resume_never_replaces_the_freshly_loaded_suspected_data(monkeypatch):
    from app.modules.workflow.orchestration import graph

    seen = {}

    class _Graph:
        def invoke(self, state, _config):
            seen.update(state)
            return state

    monkeypatch.setattr(graph, "workflow", _Graph())
    fresh = [{"table": "orders", "reason": "重复"}]
    graph.run_analysis(
        "销售额",
        1,
        suspected_data=fresh,
        resume_next_node="data_node",
        resume_state={"suspected_data": None},
    )
    assert seen["suspected_data"] == fresh


@pytest.mark.parametrize(
    ("data_result", "expected"),
    [
        ({"status": "ready"}, ["new", "standing", "cleared"]),
        (None, ["new", "standing"]),  # the router cleared it: the data is read again
    ],
    ids=["reused", "read-again"],
)
def test_a_resume_keeps_the_saved_marks_only_with_the_data_they_describe(
    monkeypatch, data_result, expected
):
    # #370: a mark is also cleared when its value gets corrected, and the saved
    # data still holds the old value.
    from app.modules.workflow.orchestration import graph

    seen = {}

    class _Graph:
        def invoke(self, state, _config):
            seen.update(state)
            return state

    monkeypatch.setattr(graph, "workflow", _Graph())
    cleared, standing, new = (
        {"table": name} for name in ("cleared", "standing", "new")
    )
    graph.run_analysis(
        "销售额",
        1,
        suspected_data=[new, standing],
        resume_next_node="reviewer_node",
        resume_state={
            "data_result": data_result,
            "suspected_data": [standing, cleared],
        },
    )
    assert [mark["table"] for mark in seen["suspected_data"]] == expected


def test_a_saved_state_adds_new_marks_and_drops_none(monkeypatch):
    # #259: a mark is also cleared when its value gets corrected, and a saved
    # state still holds the numbers of the old value.
    cleared, standing, new = ({"table": name} for name in ("a", "b", "c"))
    monkeypatch.setattr(tasks, "open_suspicions", lambda _db, **_: [new, standing])
    record = AnalysisTask(company_id=1, data_source_id=2)
    state = {"final_answer": "x", "suspected_data": [standing, cleared]}
    assert tasks._with_open_suspicions(None, record, state) == {
        "final_answer": "x",
        "suspected_data": [new, standing, cleared],
    }
    assert tasks._with_open_suspicions(None, record, {})["suspected_data"] == [
        new,
        standing,
    ]


def test_a_stored_field_the_code_no_longer_keeps_is_ignored(monkeypatch):
    from app.modules.workflow.orchestration import graph

    seen = {}

    class _Graph:
        def invoke(self, state, _config):
            seen.update(state)
            return state

    monkeypatch.setattr(graph, "workflow", _Graph())
    graph.run_analysis(
        "销售额",
        1,
        resume_next_node="data_node",
        resume_state={"plan": {"action": "analyze"}, "dropped_field": 1},
    )
    assert seen["plan"] == {"action": "analyze"}
    assert "dropped_field" not in seen


def test_a_crash_after_a_retry_decision_does_not_bring_the_old_review_back(
    db_session, test_user, monkeypatch
):
    """Nodes -> database -> expired lease -> new claim -> the graph's first state."""
    from app.modules.workflow.orchestration import graph

    task = AnalysisTask(user_id=test_user.id, question="分析华东区销售额")
    db_session.add(task)
    db_session.commit()
    first = claim_execution(
        db_session, task_id=task.id, celery_task_id="a1", worker_id="w1"
    )
    assert first is not None

    def save(completed_node, next_node, patch):
        assert checkpoint_workflow_state(
            db_session,
            attempt=first.attempt,
            stage="composing_report",
            completed_node=completed_node,
            next_node=next_node,
            workflow_state=patch,
        )

    assumption = [{"slot": "time_range", "message": "按最近一个完整季度分析。"}]
    state = {
        "plan": {"action": "analyze", "route": "hybrid"},
        "assumptions": assumption,
        "checkpoint_callback": save,
    }
    for name, step in (
        (
            "reviewer_node",
            NodeStep("smart_router_node", {"review_result": {"status": "旧审核"}}),
        ),
        ("smart_router_node", NodeStep("knowledge_node", {"review_result": None})),
    ):
        state |= run_node(name, None, lambda _state, step=step: step)(state)

    first.attempt.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db_session.commit()
    assert recover_expired_executions(db_session) == [task.id]
    second = claim_execution(
        db_session, task_id=task.id, celery_task_id="a2", worker_id="w2"
    )
    assert second is not None
    assert second.resume_next_node == "knowledge_node"

    seen = {}

    class _Graph:
        def invoke(self, state, _config):
            seen.update(state)
            return state

    monkeypatch.setattr(graph, "workflow", _Graph())
    graph.run_analysis(
        task.question,
        test_user.id,
        resume_next_node=second.resume_next_node,
        resume_state=second.resume_state,
    )
    assert seen["review_result"] is None
    assert seen["assumptions"] == assumption
    assert seen["plan"] == state["plan"]
