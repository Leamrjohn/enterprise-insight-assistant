"""W1-3a: what a resume restores is what the run last had."""

from app.modules.workflow.lifecycle import event_fold
from app.modules.workflow.lifecycle.recovery import (
    RESUME_STATE_KEYS,
    recovery_decision_for_node,
)
from app.modules.workflow.orchestration.graph import build_workflow
from app.modules.workflow.orchestration.node_runner import _checkpoint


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
    assert "error" not in _snapshot({"error": None}, {})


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
