"""W4-1: which step an attempt left unfinished, by a name that outlives it."""

import pytest
from app.modules.workflow.audit.events_models import WorkflowEvent
from app.modules.workflow.lifecycle.event_fold import step_identity, unfinished_step


def _started(step_id: str | None) -> WorkflowEvent:
    details = {"stage": "s"} if step_id is None else {"stage": "s", "step_id": step_id}
    return WorkflowEvent(event_type="stage_started", details=details)


def _finished(step_id: str) -> WorkflowEvent:
    return WorkflowEvent(event_type="node_observation", details={"step_id": step_id})


def test_the_number_counts_finished_runs_only() -> None:
    assert step_identity("data_node", finished_runs=0) == "data_node#1"
    assert step_identity("data_node", finished_runs=1) == "data_node#2"


@pytest.mark.parametrize(
    ("events", "step"),
    [
        ([], None),
        ([_started("data_node#1")], "data_node#1"),
        ([_started("data_node#1"), _finished("data_node#1")], None),
        (
            [
                _started("planner_node#1"),
                _finished("planner_node#1"),
                _started("data_node#1"),
            ],
            "data_node#1",
        ),
        # Saving the result is a stage, not a step; so is an entry of an older release.
        ([_started("reviewer_node#1"), _started(None)], None),
    ],
)
def test_a_step_is_unfinished_when_it_started_without_a_result(events, step) -> None:
    assert unfinished_step(events) == step
