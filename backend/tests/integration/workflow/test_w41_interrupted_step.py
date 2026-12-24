"""W4-1: a step that stops its Worker twice is not run a third time."""

import app.modules.workflow.tasks as analysis_tasks
import pytest
from app.core.settings import get_settings
from app.modules.workflow.audit.events_models import WorkflowEvent
from app.modules.workflow.lifecycle.execution import (
    recover_expired_executions,
    task_execution_exhaustion_reason,
)
from app.modules.workflow.tasks import process_analysis_task
from tests.integration.workflow.test_w04_timeout_recover import (
    DATA,
    Killed,
    _assert_published_once,
    _expire_lease,
    _graph,
    _task,
    _work,
    company_task,  # noqa: F401
)


def _dies_at(stage, node, *, after=None):
    """The attempt first saves ``after`` = (node, next node, state), if given."""

    def attempt(*, stage_callback, checkpoint_callback, **_kwargs):
        if after is not None:
            stage_callback("planning", after[0])
            checkpoint_callback(*after)
        stage_callback(stage, node)
        raise Killed

    return attempt


def _die(ct, *, ran_seconds: float = 10) -> list[int]:
    """One attempt whose process dies; returns what recovery sends out again."""
    with pytest.raises(Killed):
        process_analysis_task.run(task_id=ct.id)
    _expire_lease(ct, ran_seconds=ran_seconds)
    return recover_expired_executions(ct.db)


def _steps(ct, event_type: str) -> list[str | None]:
    _task(ct)
    rows = (
        ct.db.query(WorkflowEvent.details)
        .filter(WorkflowEvent.task_id == ct.id, WorkflowEvent.event_type == event_type)
        .order_by(WorkflowEvent.id)
    )
    return [details.get("step_id") for (details,) in rows]


def test_the_second_interruption_publishes_what_was_kept(
    monkeypatch,
    company_task,  # noqa: F811
):
    router = ("composing_report", "smart_router_node")
    kept = ("reviewer_node", "smart_router_node", company_task.kept)
    runs = _graph(monkeypatch, _dies_at(*router, after=kept), _dies_at(*router))

    assert _die(company_task) == [company_task.id]
    assert _die(company_task) == [company_task.id]
    assert _steps(company_task, "step_interrupted") == ["smart_router_node#1"] * 2
    _work(company_task)

    _assert_published_once(company_task, "step_interrupted_twice")
    assert len(runs) == 2  # publishing did not run the graph


def test_the_second_interruption_with_nothing_kept_fails_the_task(
    monkeypatch,
    company_task,  # noqa: F811
):
    dies = _dies_at("planning", "planner_node")
    runs = _graph(monkeypatch, dies, dies)

    assert _die(company_task) == [company_task.id]
    assert _die(company_task) == []
    task = _task(company_task)
    assert (task.status, task.error_type) == ("failed", "StepInterruptedTwice")
    _work(company_task)
    assert len(runs) == 2


def test_two_different_steps_may_each_be_interrupted_once(
    monkeypatch,
    company_task,  # noqa: F811
):
    planned = ("planner_node", "data_node", {"plan": DATA["plan"]})
    _graph(
        monkeypatch,
        _dies_at("planning", "planner_node"),
        _dies_at("querying_data", "data_node", after=planned),
    )

    assert _die(company_task) == [company_task.id]
    assert _die(company_task) == [company_task.id]
    assert _steps(company_task, "step_interrupted") == ["planner_node#1", "data_node#1"]
    # Started and finished under one name, in whichever attempt.
    assert _steps(company_task, "stage_started") == [
        "planner_node#1",
        "planner_node#1",
        "data_node#1",
    ]
    assert _steps(company_task, "node_observation") == ["planner_node#1"]
    task = _task(company_task)
    assert task_execution_exhaustion_reason(company_task.db, task=task) is None


def _count_reviews(monkeypatch, error=None):
    reviews = []

    def review(_state):
        reviews.append(1)
        if error is not None:
            raise error
        return {}

    monkeypatch.setattr(analysis_tasks, "reviewer_node", review)
    return reviews


def test_publishing_does_not_run_the_reviewer_that_stopped_the_worker(
    monkeypatch,
    company_task,  # noqa: F811
):
    reviewer = ("composing_report", "reviewer_node")
    data = ("knowledge_node", "reviewer_node", DATA)
    _graph(monkeypatch, _dies_at(*reviewer, after=data), _dies_at(*reviewer))
    reviews = _count_reviews(monkeypatch)

    assert _die(company_task) == [company_task.id]
    assert _die(company_task) == [company_task.id]  # its data may be publishable
    task = _work(company_task)
    assert (task.status, task.error_type) == ("failed", "StepInterruptedTwice")
    assert reviews == []


def test_a_reviewer_dying_while_publishing_is_counted_too(
    monkeypatch,
    company_task,  # noqa: F811
):
    data = ("data_node", "knowledge_node", DATA)
    _graph(monkeypatch, _dies_at("retrieving_knowledge", "knowledge_node", after=data))
    reviews = _count_reviews(monkeypatch, Killed())

    limit = get_settings().analysis_task_max_wall_seconds
    assert _die(company_task, ran_seconds=limit + 90) == [company_task.id]
    assert _die(company_task) == [company_task.id]
    assert _die(company_task) == [company_task.id]
    task = _work(company_task)
    assert (task.status, task.error_type) == ("failed", "StepInterruptedTwice")
    assert len(reviews) == 2
