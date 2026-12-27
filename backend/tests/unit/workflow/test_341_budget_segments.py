"""#341: what one more budget segment adds, and where the graph goes on (no DB)."""

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

import app.modules.workflow.orchestration.nodes.smart_router as router
from app.core.settings import Settings
from app.modules.runtime.model_governance import (
    add_budget_segment,
    budget_extensions_left,
    segment_after_attempt,
    segment_attempts,
)
from app.modules.workflow.lifecycle.checkpoint import CHECKPOINT_SCHEMA_VERSION
from app.modules.workflow.lifecycle.event_fold import (
    OrderedWorkflowEvent,
    build_node_observation_details,
    build_recovery_invalidation_details,
    fold_workflow_events,
)
from app.modules.workflow.lifecycle.model_budget import configured_model_budget


def test_the_switch_is_off_by_default() -> None:
    assert Settings().task_budget_extension_enabled is False
    assert Settings().task_budget_approval_enabled is False


def test_each_segment_adds_the_original_budget_once() -> None:
    original = configured_model_budget(
        Settings(),
        state_extract=True,
        summary=True,
        unfinished_explanation=True,
        content_check=True,
    )
    task = SimpleNamespace(
        id=1,
        company_id=None,
        attempt_count=2,
        model_budget_snapshot=original,
        tool_budget_snapshot={"max_calls": 12, "max_calls_per_tool": 6},
    )
    assert (segment_after_attempt(original), segment_attempts(task)) == (0, 2)
    db = MagicMock()
    last_attempt = db.query.return_value.filter.return_value.scalar

    for segments, attempt_id in ((2, 70), (3, 75)):
        last_attempt.return_value = attempt_id
        task.attempt_count += 1
        add_budget_segment(db, task=task)
        budget = task.model_budget_snapshot
        for key in (
            "max_calls",
            "max_calls_per_node",
            "max_repairs",
            "max_total_tokens",
            "semantic_review_max_calls",
        ):
            assert budget[key] == segments * original[key], key
        assert Decimal(budget["max_cost"]) == segments * Decimal(original["max_cost"])
        # What a task does once is not granted again.
        for key in (
            "state_extract_max_calls",
            "summary_max_calls",
            "unfinished_explanation_max_calls",
            "unfinished_explanation_max_tokens",
            "content_check_max_calls",
            "content_check_max_tokens",
        ):
            assert budget[key] == original[key], key
        assert task.tool_budget_snapshot == {
            "max_calls": 12 * segments,
            "max_calls_per_tool": 6 * segments,
        }
        assert segment_after_attempt(budget) == attempt_id
        assert segment_attempts(task) == 0
        assert budget_extensions_left(task) == 3 - segments


def _fold(*states):
    """Fold these node snapshots, then the wait after a router without budget."""
    when = datetime(2026, 12, 25, tzinfo=UTC)
    events, checkpoints = [], {}
    for number, (node, state) in enumerate(states, start=1):
        checkpoints[number] = SimpleNamespace(
            id=number,
            schema_version=CHECKPOINT_SCHEMA_VERSION,
            task_input_fingerprint="f",
            state_patch={"workflow_state": state},
        )
        details = build_node_observation_details(
            checkpoint_id=number,
            step_id=f"{node}#1",
            completed_node=node,
            next_node=None,
            workflow_state=state,
            task_input_fingerprint="f",
        )
        events.append(("node_observation", details))
    events.append(
        (
            "recovery_invalidation",
            build_recovery_invalidation_details(
                failed_node="smart_router_node",
                sequence=0,
                invalidated_state_keys=[],
                recovery_mode="retry_node",
                error_code="retry_budget_insufficient",
                retry_number=2,
            ),
        )
    )
    return fold_workflow_events(
        [
            OrderedWorkflowEvent(
                SimpleNamespace(id=n, sequence=n, event_type=kind, details=details),
                when,
                1,
            )
            for n, (kind, details) in enumerate(events, start=1)
        ],
        checkpoints,
        expected_fingerprint="f",
    )


def test_the_refused_round_runs_after_more_budget_but_never_twice(monkeypatch) -> None:
    fits = False
    monkeypatch.setattr(router, "retry_round_fits", lambda *_a: fits)
    reviewed = {
        "plan": {"action": "analyze", "route": "data_only"},
        "data_result": {"status": "ready", "evidence": [{"sql": "SELECT 1"}]},
        "review_result": {"answer_validation": {"numbers_valid": False}},
        "terminal_result": {"outcome": "completed"},
        "final_answer": "回答",
    }
    refused = router._smart_router_node(reviewed)
    assert refused.update["loop_stop_reason"] == "retry_budget_insufficient"

    folded = _fold(
        ("reviewer_node", reviewed),
        ("smart_router_node", {**reviewed, **refused.update}),
    )
    assert folded.resume_next_node == "smart_router_node"
    resumed = folded.resume_state
    # As before the router ran: the evidence and the review, not the stop.
    assert {key: resumed[key] for key in reviewed} == reviewed
    assert "loop_stop_reason" not in resumed
    assert "loop_history" not in resumed

    fits = True
    retried = router._smart_router_node(resumed)
    assert retried.update["routing_action"] == "replan"

    # The new round fails the same way: its fingerprint counts across segments.
    again = router._smart_router_node(
        {**reviewed, "loop_history": retried.update["loop_history"]}
    )
    assert again.update["loop_stop_reason"] == "repeated_failure"
