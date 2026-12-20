"""N-2: a worker whose lease was taken over can no longer spend or call tools."""

import pytest
from app.modules.runtime.model_governance import (
    ExecutionLeaseLost,
    model_call_scope,
    reserve_local_resource_call,
    reserve_model_call,
)
from app.modules.workflow.audit.events import WorkflowEvent
from app.modules.workflow.lifecycle.execution import claim_execution
from app.modules.workflow.models import AnalysisTask


@pytest.fixture
def stale(db_session, test_user):
    """A task claimed by attempt 1, then taken over by another execution."""
    task = AnalysisTask(
        user_id=test_user.id,
        question="lease",
        status="queued",
        stage="queued",
        model_budget_snapshot={"max_calls": 3, "max_calls_per_node": 3},
        model_budget_usage={"calls": 0},
    )
    db_session.add(task)
    db_session.commit()
    execution = claim_execution(
        db_session, task_id=task.id, celery_task_id="c1", worker_id="old"
    )
    task.active_execution_id = "someone-else"
    db_session.commit()
    return task, execution.attempt


@pytest.mark.parametrize("reserve", ["model", "local"])
def test_a_stale_worker_is_refused_and_the_refusal_is_recorded(
    db_session, stale, reserve
):
    task, attempt = stale
    with (
        model_call_scope(db_session, task=task, attempt=attempt, node_name="planner"),
        pytest.raises(ExecutionLeaseLost),
    ):
        if reserve == "model":
            reserve_model_call(provider="local", model_name="m")
        else:
            reserve_local_resource_call(
                resource_kind="embedding", model_name="m", resource_usage={}
            )
    # The worker (workflow layer) records why it stopped.
    from app.modules.workflow.tasks import _record_lease_lost

    _record_lease_lost(db_session, attempt, "model_call")
    event = (
        db_session.query(WorkflowEvent)
        .filter_by(execution_attempt_id=attempt.id, error_code="execution_fence_lost")
        .one()
    )
    assert event.status == "rejected"


def test_the_live_worker_still_reserves(db_session, stale):
    task, attempt = stale
    task.active_execution_id = attempt.execution_id
    db_session.commit()
    with model_call_scope(db_session, task=task, attempt=attempt, node_name="planner"):
        assert reserve_model_call(provider="local", model_name="m") is not None


def test_a_stale_worker_calls_no_tool(monkeypatch):
    from app.modules.analysis.tool_protocol import ToolInput
    from tests.unit.runtime.test_p2a_condenser_and_loop import (
        _build_runtime,
        _FakeDocTool,
    )

    runtime, task = _build_runtime(
        monkeypatch, allowed_document_ids=frozenset({10}), visible=True
    )
    task.active_execution_id = "someone-else"
    tool = _FakeDocTool("doc_read")
    out = runtime.wrap(tool).execute(ToolInput(parameters={"document_id": 10}))
    assert (out.success, out.error_code) == (False, "execution_fence_lost")
    assert tool.calls == []
