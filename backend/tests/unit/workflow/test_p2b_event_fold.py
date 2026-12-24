"""P2b-1 tests: event-sourced State = fold(events), sha256 integrity, privacy,
3-attempt cross-attempt relay, mismatch fallback with write idempotency,
and legacy v1 compatibility."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from app.db.session import set_tenant_scope
from app.modules.organizations.models import Company
from app.modules.runtime.tools.registry import default_registry
from app.modules.runtime.writes.models import WriteOperation
from app.modules.runtime.writes.service import propose as propose_write
from app.modules.workflow.audit.events_models import WorkflowEvent
from app.modules.workflow.lifecycle.checkpoint import (
    CHECKPOINT_SCHEMA_VERSION,
    WorkflowCheckpoint,
)
from app.modules.workflow.lifecycle.event_fold import (
    EVENT_SCHEMA_VERSION_V2,
    EVENT_TYPE_FOLD_MISMATCH,
    EVENT_TYPE_NODE_OBSERVATION,
    OrderedWorkflowEvent,
    build_node_observation_details,
    fold_workflow_events,
)
from app.modules.workflow.lifecycle.execution import (
    _append_checkpoint,
    _fold_resume_from_events,
    checkpoint_workflow_state,
    claim_execution,
    recover_expired_executions,
    transition_execution,
)
from app.modules.workflow.models import AnalysisTask


def _create_task(
    db_session, user_id: int, *, company_id: int | None = None
) -> AnalysisTask:
    task = AnalysisTask(
        user_id=user_id,
        company_id=company_id,
        question="分析2025年8月华东区销售额变化原因",
        status="queued",
        stage="queued",
    )
    db_session.add(task)
    db_session.commit()
    db_session.refresh(task)
    return task


def test_node_observation_stores_only_metadata_and_sha256_never_payload_text(
    db_session, test_user
) -> None:
    task = _create_task(db_session, test_user.id)
    claimed = claim_execution(
        db_session, task_id=task.id, celery_task_id="c1", worker_id="w1"
    )
    assert claimed is not None

    secret_sql = "SELECT SUM(total_amount) FROM secret_orders WHERE region = '华东'"
    secret_excerpt = "内部机密文档摘录：华东区经销商返利调整细节"
    assert checkpoint_workflow_state(
        db_session,
        attempt=claimed.attempt,
        stage="querying_data",
        completed_node="data_node",
        next_node="knowledge_node",
        workflow_state={
            "plan": {"action": "analyze", "route": "hybrid"},
            "data_result": {"status": "ready", "evidence": [{"sql": secret_sql}]},
            "knowledge_result": {
                "status": "ready",
                "evidences": [{"chunk_id": 12, "content": secret_excerpt}],
            },
        },
    )

    event = (
        db_session.query(WorkflowEvent)
        .filter_by(
            execution_attempt_id=claimed.attempt.id,
            event_type=EVENT_TYPE_NODE_OBSERVATION,
        )
        .one()
    )
    checkpoint = (
        db_session.query(WorkflowCheckpoint)
        .filter_by(
            execution_attempt_id=claimed.attempt.id,
            completed_node="data_node",
        )
        .one()
    )

    serialized = json.dumps(event.details, ensure_ascii=False)
    assert secret_sql not in serialized
    assert secret_excerpt not in serialized
    assert event.details["schema_version"] == EVENT_SCHEMA_VERSION_V2
    assert event.details["event_kind"] == "observation"
    assert event.details["checkpoint_id"] == checkpoint.id
    assert len(event.details["state_patch_sha256"]) == 64
    assert event.details["keys"] == ["data_result", "knowledge_result", "plan"]
    assert event.details["next_node"] == "knowledge_node"


def test_three_attempt_relay_folds_events_across_attempts_in_order(
    db_session, test_user
) -> None:
    """Attempt 1 completes planner_node; Attempt 2 completes data_node;
    Attempt 3 folds Attempt 1 + Attempt 2 and resumes cleanly at knowledge_node."""
    task = _create_task(db_session, test_user.id)

    # Attempt 1: completes planner_node then crashes (lease expires).
    first = claim_execution(
        db_session, task_id=task.id, celery_task_id="a1", worker_id="w1"
    )
    assert first is not None
    assert checkpoint_workflow_state(
        db_session,
        attempt=first.attempt,
        stage="planning",
        completed_node="planner_node",
        next_node="data_node",
        workflow_state={"plan": {"action": "analyze", "route": "hybrid"}},
    )
    first.attempt.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db_session.commit()
    assert recover_expired_executions(db_session) == [task.id]

    # Attempt 2: resumes at data_node, writes ONLY data_node delta, then crashes.
    second = claim_execution(
        db_session, task_id=task.id, celery_task_id="a2", worker_id="w2"
    )
    assert second is not None
    assert second.resume_next_node == "data_node"
    assert second.resume_state == {"plan": {"action": "analyze", "route": "hybrid"}}
    assert checkpoint_workflow_state(
        db_session,
        attempt=second.attempt,
        stage="querying_data",
        completed_node="data_node",
        next_node="knowledge_node",
        workflow_state={
            "data_result": {"status": "ready", "evidence": [{"rows": [[128000]]}]},
            "confirmed_facts": [{"fact_id": "F1", "statement": "销售额 128000"}],
        },
    )
    second.attempt.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db_session.commit()
    assert recover_expired_executions(db_session) == [task.id]

    # Attempt 3: folds Attempt 1's plan + Attempt 2's data_result & confirmed_facts.
    third = claim_execution(
        db_session, task_id=task.id, celery_task_id="a3", worker_id="w3"
    )
    assert third is not None
    assert third.resume_next_node == "knowledge_node"
    assert third.resume_state == {
        "plan": {"action": "analyze", "route": "hybrid"},
        "data_result": {"status": "ready", "evidence": [{"rows": [[128000]]}]},
        "confirmed_facts": [{"fact_id": "F1", "statement": "销售额 128000"}],
    }


def test_fold_mismatch_falls_back_to_immutable_rerun_without_duplicate_write_proposal(
    db_session, test_user
) -> None:
    """Claude #183 item 1: sha256 mismatch rejects unsafe replay, emits
    checkpoint_fold_mismatch, and rerunning from scratch does NOT duplicate
    WriteOperation rows (idempotency_key keeps row count == 1)."""
    company = Company(name="P2b Mismatch Co")
    db_session.add(company)
    db_session.commit()
    db_session.refresh(company)

    task = _create_task(db_session, test_user.id, company_id=company.id)
    first = claim_execution(
        db_session, task_id=task.id, celery_task_id="m1", worker_id="w1"
    )
    assert first is not None
    assert checkpoint_workflow_state(
        db_session,
        attempt=first.attempt,
        stage="planning",
        completed_node="planner_node",
        next_node="data_node",
        workflow_state={"plan": {"action": "analyze", "route": "data_only"}},
    )

    # Attempt 1 proposed a write before crashing.
    set_tenant_scope(db_session, company.id)
    write_def = default_registry().get("feedback_submit")
    assert write_def is not None
    write_args = {"target_type": "task", "rating": "down", "comment": "数据异常"}
    first_op = propose_write(
        db_session,
        company_id=company.id,
        task_id=task.id,
        actor_id=test_user.id,
        definition=write_def,
        arguments=write_args,
    )
    db_session.commit()

    # Corrupt checkpoint payload so state_patch_sha256 mismatches the v2 event.
    checkpoint = (
        db_session.query(WorkflowCheckpoint)
        .filter_by(
            execution_attempt_id=first.attempt.id,
            completed_node="planner_node",
        )
        .one()
    )
    checkpoint.state_patch = {
        "workflow_state": {"plan": {"action": "analyze", "route": "tampered"}}
    }
    first.attempt.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db_session.commit()
    assert recover_expired_executions(db_session) == [task.id]

    # Attempt 2 rejects unsafe fold and restarts cleanly from immutable inputs.
    second = claim_execution(
        db_session, task_id=task.id, celery_task_id="m2", worker_id="w2"
    )
    assert second is not None
    assert second.resume_next_node is None
    assert second.resume_state is None

    mismatch = (
        db_session.query(WorkflowEvent)
        .filter_by(
            execution_attempt_id=second.attempt.id,
            event_type=EVENT_TYPE_FOLD_MISMATCH,
        )
        .one()
    )
    assert mismatch.details["reason"] == "state_patch_sha256_mismatch"
    assert mismatch.details["checkpoint_id"] == checkpoint.id

    # Re-running from immutable inputs proposes the same write -> idempotent (still 1 row).
    set_tenant_scope(db_session, company.id)
    second_op = propose_write(
        db_session,
        company_id=company.id,
        task_id=task.id,
        actor_id=test_user.id,
        definition=write_def,
        arguments=write_args,
    )
    db_session.commit()

    set_tenant_scope(db_session, company.id)
    all_ops = (
        db_session.query(WriteOperation)
        .filter_by(company_id=company.id, task_id=task.id)
        .all()
    )
    assert len(all_ops) == 1
    assert second_op.id == first_op.id


def test_recovery_invalidation_clears_failed_node_and_succeeding_retry_clears_retry_context(
    db_session, test_user
) -> None:
    task = _create_task(db_session, test_user.id)
    first = claim_execution(
        db_session, task_id=task.id, celery_task_id="r1", worker_id="w1"
    )
    assert first is not None
    assert checkpoint_workflow_state(
        db_session,
        attempt=first.attempt,
        stage="planning",
        completed_node="planner_node",
        next_node="data_node",
        workflow_state={"plan": {"action": "analyze", "route": "hybrid"}},
    )
    assert checkpoint_workflow_state(
        db_session,
        attempt=first.attempt,
        stage="querying_data",
        completed_node="data_node",
        next_node="knowledge_node",
        workflow_state={"data_result": {"status": "failed", "error": "transient"}},
    )
    assert transition_execution(
        db_session,
        attempt=first.attempt,
        task_status="retrying",
        stage="retrying",
        attempt_status="retrying",
        error_type="RetryableAnalysisTaskError",
        error_message="db blip",
        recovery_instruction="retry_same_execution_scope",
        next_node="data_node",
        retry_error_code="business_db_execution_failed",
    )
    db_session.commit()

    # Attempt 2 resumes at data_node with failed data_result invalidated & retry_context set.
    second = claim_execution(
        db_session, task_id=task.id, celery_task_id="r2", worker_id="w2"
    )
    assert second is not None
    assert second.resume_next_node == "data_node"
    assert second.resume_state is not None
    assert "data_result" not in second.resume_state
    assert second.resume_state["plan"] == {"action": "analyze", "route": "hybrid"}
    assert second.resume_state["retry_context"]["failed_node"] == "data_node"

    # Attempt 2 succeeds data_node, then crashes before knowledge_node.
    assert checkpoint_workflow_state(
        db_session,
        attempt=second.attempt,
        stage="querying_data",
        completed_node="data_node",
        next_node="knowledge_node",
        workflow_state={
            "data_result": {"status": "ready", "evidence": [{"rows": [[9]]}]}
        },
    )
    second.attempt.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db_session.commit()
    assert recover_expired_executions(db_session) == [task.id]

    # Attempt 3 resumes at knowledge_node with fresh data_result and stale retry_context cleared.
    third = claim_execution(
        db_session, task_id=task.id, celery_task_id="r3", worker_id="w3"
    )
    assert third is not None
    assert third.resume_next_node == "knowledge_node"
    assert third.resume_state == {
        "plan": {"action": "analyze", "route": "hybrid"},
        "data_result": {"status": "ready", "evidence": [{"rows": [[9]]}]},
    }


def test_mixed_pre_and_post_deploy_attempts_fall_back_to_legacy_checkpoint(
    db_session, test_user
) -> None:
    """Claude #197 rollout guard: Attempt 1 (pre-P2b) wrote only a checkpoint
    without a v2 event; Attempt 2 (post-P2b) wrote a checkpoint + v2 event.
    Attempt 3 must detect the unreferenced pre-P2b checkpoint, decline partial
    event folding (has_v2_events=False), and resume via legacy checkpoint with
    plan preserved."""
    task = _create_task(db_session, test_user.id)

    # Attempt 1 (pre-P2b): stateful checkpoint only, zero v2 events.
    first = claim_execution(
        db_session, task_id=task.id, celery_task_id="mix1", worker_id="w1"
    )
    assert first is not None
    _append_checkpoint(
        db_session,
        attempt=first.attempt,
        sequence=1,
        completed_node="planner_node",
        next_node="data_node",
        state_patch={
            "workflow_state": {"plan": {"action": "analyze", "route": "hybrid"}}
        },
        recovery_instruction="resume_from_next_node",
    )
    first.attempt.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db_session.commit()
    assert recover_expired_executions(db_session) == [task.id]

    # Attempt 2 (post-P2b): resumes via legacy path with plan, saves full state + v2 event.
    second = claim_execution(
        db_session, task_id=task.id, celery_task_id="mix2", worker_id="w2"
    )
    assert second is not None
    assert second.resume_next_node == "data_node"
    assert second.resume_state == {"plan": {"action": "analyze", "route": "hybrid"}}
    assert checkpoint_workflow_state(
        db_session,
        attempt=second.attempt,
        stage="querying_data",
        completed_node="data_node",
        next_node="knowledge_node",
        workflow_state={
            **second.resume_state,
            "data_result": {"status": "ready", "evidence": [{"rows": [[42]]}]},
        },
    )
    second.attempt.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db_session.commit()
    assert recover_expired_executions(db_session) == [task.id]

    # Attempt 3: must detect unreferenced pre-P2b checkpoint and fall back cleanly.
    third = claim_execution(
        db_session, task_id=task.id, celery_task_id="mix3", worker_id="w3"
    )
    assert third is not None
    fold_probe = _fold_resume_from_events(
        db_session, task=task, current_attempt=third.attempt
    )
    assert fold_probe.has_v2_events is False
    assert third.resume_next_node == "knowledge_node"
    assert third.resume_state is not None
    assert third.resume_state["plan"] == {"action": "analyze", "route": "hybrid"}
    assert third.resume_state["data_result"]["status"] == "ready"


def test_legacy_task_without_v2_events_falls_back_to_checkpoint(
    db_session, test_user
) -> None:
    task = _create_task(db_session, test_user.id)
    first = claim_execution(
        db_session, task_id=task.id, celery_task_id="l1", worker_id="w1"
    )
    assert first is not None
    # Simulate pre-P2b checkpoint with zero v2 events.
    _append_checkpoint(
        db_session,
        attempt=first.attempt,
        sequence=1,
        completed_node="planner_node",
        next_node="data_node",
        state_patch={
            "workflow_state": {"plan": {"action": "analyze", "route": "data_only"}}
        },
        recovery_instruction="resume_from_next_node",
    )
    first.attempt.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db_session.commit()
    assert recover_expired_executions(db_session) == [task.id]

    second = claim_execution(
        db_session, task_id=task.id, celery_task_id="l2", worker_id="w2"
    )
    assert second is not None
    assert second.resume_next_node == "data_node"
    assert second.resume_state == {"plan": {"action": "analyze", "route": "data_only"}}


def test_pure_fold_sorts_by_attempt_started_id_sequence_and_enforces_whitelist() -> (
    None
):
    t1 = datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 12, 7, 10, 5, tzinfo=timezone.utc)
    fp = "fp-123"

    patch1 = {"plan": {"route": "hybrid"}, "company_id": 999}
    patch2 = {"data_result": {"status": "ready"}, "document_ids": [999]}
    cp1 = WorkflowCheckpoint(
        id=101,
        execution_attempt_id=10,
        sequence=1,
        completed_node="planner_node",
        next_node="data_node",
        state_patch={"workflow_state": patch1},
        schema_version=CHECKPOINT_SCHEMA_VERSION,
        task_input_fingerprint=fp,
    )
    cp2 = WorkflowCheckpoint(
        id=102,
        execution_attempt_id=11,
        sequence=1,
        completed_node="data_node",
        next_node="knowledge_node",
        state_patch={"workflow_state": patch2},
        schema_version=CHECKPOINT_SCHEMA_VERSION,
        task_input_fingerprint=fp,
    )
    ev1 = WorkflowEvent(
        id=1,
        task_id=1,
        execution_attempt_id=10,
        sequence=1,
        event_type=EVENT_TYPE_NODE_OBSERVATION,
        details=build_node_observation_details(
            checkpoint_id=101,
            step_id="planner_node#1",
            completed_node="planner_node",
            next_node="data_node",
            workflow_state=patch1,
            task_input_fingerprint=fp,
        ),
    )
    ev2 = WorkflowEvent(
        id=2,
        task_id=1,
        execution_attempt_id=11,
        sequence=1,
        event_type=EVENT_TYPE_NODE_OBSERVATION,
        details=build_node_observation_details(
            checkpoint_id=102,
            step_id="data_node#1",
            completed_node="data_node",
            next_node="knowledge_node",
            workflow_state=patch2,
            task_input_fingerprint=fp,
        ),
    )
    # Pass out of order deliberately to prove sort_key=(started_at, attempt_id, sequence).
    result = fold_workflow_events(
        [
            OrderedWorkflowEvent(event=ev2, attempt_started_at=t2, attempt_id=11),
            OrderedWorkflowEvent(event=ev1, attempt_started_at=t1, attempt_id=10),
        ],
        {101: cp1, 102: cp2},
        expected_fingerprint=fp,
    )

    assert result.has_v2_events is True
    assert result.rejection_reason is None
    assert result.resume_next_node == "knowledge_node"
    # Non-whitelisted scope keys (company_id, document_ids) must NEVER enter resume_state.
    assert result.resume_state == {
        "plan": {"route": "hybrid"},
        "data_result": {"status": "ready"},
    }
