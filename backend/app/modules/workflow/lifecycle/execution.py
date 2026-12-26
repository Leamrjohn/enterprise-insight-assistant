"""Atomic execution ownership and durable workflow checkpoints."""

import hashlib
import json
import logging
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal
from uuid import uuid4

from app.core.settings import EXECUTION_LEASE_SECONDS, get_settings
from app.db.clock import database_now
from app.db.errors import is_transient_database_error
from app.db.session import set_tenant_scope
from app.modules.conversations.state import (
    STATE_SNAPSHOT_KEY,
    load_state,
    save_state,
)
from app.modules.runtime.model_governance import (
    BUDGET_EXTENSION_KEY,
    mark_interrupted_calls_unknown,
    segment_after_attempt,
    segment_attempts,
)
from app.modules.workflow.audit.events import append_workflow_event, open_step
from app.modules.workflow.audit.events_models import WorkflowEvent
from app.modules.workflow.audit.model_call import (
    CANCELLED_BEFORE_SETTLEMENT,
    ModelCallRecord,
)
from app.modules.workflow.lifecycle.checkpoint import (
    CHECKPOINT_SCHEMA_VERSION,
    WorkflowCheckpoint,
    checkpoint_rejection_reason,
)
from app.modules.workflow.lifecycle.event_fold import (
    EVENT_TYPE_FOLD_MISMATCH,
    EVENT_TYPE_NODE_OBSERVATION,
    EVENT_TYPE_RECOVERY_INVALIDATION,
    EVENT_TYPE_STAGE_STARTED,
    EVENT_TYPE_STEP_INTERRUPTED,
    FOLDABLE_EVENT_TYPES,
    FoldResult,
    OrderedWorkflowEvent,
    build_node_observation_details,
    build_recovery_invalidation_details,
    canonical_state_patch_sha256,
    fold_workflow_events,
    step_identity,
)
from app.modules.workflow.lifecycle.execution_attempt import TaskExecutionAttempt
from app.modules.workflow.lifecycle.recovery import (
    apply_recovery_decision,
    recovery_decision_for_node,
)
from app.modules.workflow.lifecycle.task_state import require_task_transition
from app.modules.workflow.lifecycle.versioning import effective_workflow_version
from app.modules.workflow.models import (
    AnalysisTask,
    AnalysisTaskDocument,
    AnalysisTaskInputArtifactVersion,
)
from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

LEASE_SECONDS = EXECUTION_LEASE_SECONDS
# Decision 24: an interrupted step runs once more; a second time it is the cause.
MAX_STEP_INTERRUPTIONS = 2


def execution_heartbeat_interval_seconds() -> int:
    """Renew well before expiry without adding another runtime setting."""
    return max(1, LEASE_SECONDS // 3)


@dataclass(frozen=True)
class ClaimedExecution:
    task: AnalysisTask
    attempt: TaskExecutionAttempt
    resume_next_node: str | None = None
    resume_state: dict | None = None
    # W0-4: (error_type, message) of a spent task budget.  Such an attempt only
    # publishes what an earlier one kept; it never runs the graph.
    exhausted: tuple[str, str] | None = None


def _append_checkpoint(
    db: Session,
    *,
    attempt: TaskExecutionAttempt,
    sequence: int,
    completed_node: str | None,
    next_node: str | None,
    state_patch: dict,
    error_code: str | None = None,
    recovery_instruction: str | None = None,
    timestamp: datetime | None = None,
) -> WorkflowCheckpoint:
    """Persist a checkpoint and atomically advance the attempt's liveness pointer."""
    checkpoint = WorkflowCheckpoint(
        execution_attempt_id=attempt.id,
        sequence=sequence,
        completed_node=completed_node,
        next_node=next_node,
        state_patch=state_patch,
        schema_version=CHECKPOINT_SCHEMA_VERSION,
        task_input_fingerprint=_task_input_fingerprint(db, task_id=attempt.task_id),
        error_code=error_code,
        recovery_instruction=recovery_instruction,
    )
    db.add(checkpoint)
    db.flush()
    attempt.latest_checkpoint_id = checkpoint.id
    attempt.heartbeat_at = timestamp or database_now(db)
    return checkpoint


def _task_input_fingerprint(db: Session, *, task_id: int) -> str:
    """Hash the frozen task contract required to safely reuse a checkpoint."""
    task = db.get(AnalysisTask, task_id)
    if task is None:
        raise RuntimeError("checkpoint task does not exist")
    document_ids = [
        document_id
        for (document_id,) in db.query(AnalysisTaskDocument.document_id)
        .filter(AnalysisTaskDocument.task_id == task.id)
        .order_by(AnalysisTaskDocument.document_id)
        .all()
    ]
    artifact_version_ids = [
        artifact_version_id
        for (artifact_version_id,) in db.query(
            AnalysisTaskInputArtifactVersion.artifact_version_id
        )
        .filter(AnalysisTaskInputArtifactVersion.task_id == task.id)
        .order_by(AnalysisTaskInputArtifactVersion.position)
        .all()
    ]
    contract = {
        "question": task.question,
        "company_id": task.company_id,
        "data_source_id": task.data_source_id,
        "schema_snapshot_id": task.schema_snapshot_id,
        "context_snapshot": task.context_snapshot,
        "workflow_policy_snapshot": task.workflow_policy_snapshot,
        "model_policy_snapshot": task.model_policy_snapshot,
        "document_ids": document_ids,
        "input_artifact_version_ids": artifact_version_ids,
    }
    encoded = json.dumps(
        contract, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _latest_resume_checkpoint(
    db: Session, *, task_id: int, excluding_attempt_id: int
) -> WorkflowCheckpoint | None:
    """Return only a completed-node snapshot, never an enter-stage marker."""
    expected_fingerprint = _task_input_fingerprint(db, task_id=task_id)
    candidates = (
        db.query(WorkflowCheckpoint)
        .join(
            TaskExecutionAttempt,
            WorkflowCheckpoint.execution_attempt_id == TaskExecutionAttempt.id,
        )
        .filter(
            TaskExecutionAttempt.task_id == task_id,
            TaskExecutionAttempt.id != excluding_attempt_id,
            WorkflowCheckpoint.next_node.is_not(None),
            WorkflowCheckpoint.state_patch["workflow_state"].is_not(None),
        )
        .order_by(WorkflowCheckpoint.id.desc())
    )
    return next(
        (
            checkpoint
            for checkpoint in candidates
            if checkpoint_rejection_reason(
                checkpoint, expected_fingerprint=expected_fingerprint
            )
            is None
        ),
        None,
    )


def _resume_checkpoint_rejection_reason(
    db: Session, *, task_id: int, excluding_attempt_id: int
) -> str | None:
    """Explain why the newest resumable-looking snapshot is unsafe to reuse."""
    checkpoint = (
        db.query(WorkflowCheckpoint)
        .join(
            TaskExecutionAttempt,
            WorkflowCheckpoint.execution_attempt_id == TaskExecutionAttempt.id,
        )
        .filter(
            TaskExecutionAttempt.task_id == task_id,
            TaskExecutionAttempt.id != excluding_attempt_id,
            WorkflowCheckpoint.next_node.is_not(None),
            WorkflowCheckpoint.state_patch["workflow_state"].is_not(None),
        )
        .order_by(WorkflowCheckpoint.id.desc())
        .first()
    )
    if checkpoint is None:
        return None
    return checkpoint_rejection_reason(
        checkpoint, expected_fingerprint=_task_input_fingerprint(db, task_id=task_id)
    )


def _record_resume_rejected(
    db: Session, *, task: AnalysisTask, attempt: TaskExecutionAttempt, reason: str
) -> None:
    append_workflow_event(
        db,
        attempt=attempt,
        company_id=task.company_id,
        event_type="checkpoint_resume_rejected",
        status="running",
        details={"reason": reason},
    )
    db.commit()


def _latest_stateful_checkpoint_for_attempt(
    db: Session, *, attempt_id: int
) -> WorkflowCheckpoint | None:
    """Return the last durable graph snapshot from one specific prior attempt."""
    return (
        db.query(WorkflowCheckpoint)
        .filter(
            WorkflowCheckpoint.execution_attempt_id == attempt_id,
            WorkflowCheckpoint.next_node.is_not(None),
            WorkflowCheckpoint.state_patch["workflow_state"].is_not(None),
        )
        .order_by(WorkflowCheckpoint.id.desc())
        .first()
    )


def _trusted_workflow_state(
    db: Session, checkpoint: WorkflowCheckpoint, *, expected_fingerprint: str
) -> dict | None:
    """The saved graph state, unless its task contract or its content changed."""
    if (
        checkpoint_rejection_reason(
            checkpoint, expected_fingerprint=expected_fingerprint
        )
        is not None
    ):
        return None
    state = checkpoint.state_patch.get("workflow_state")
    if not isinstance(state, dict):
        return None
    # Same integrity check as the event fold (antigravity #2013): when the
    # snapshot has an observation event, its hash must match.
    observations = db.query(WorkflowEvent.details).filter(
        WorkflowEvent.execution_attempt_id == checkpoint.execution_attempt_id,
        WorkflowEvent.event_type == EVENT_TYPE_NODE_OBSERVATION,
    )
    for (details,) in observations:
        if (
            isinstance(details, dict)
            and details.get("checkpoint_id") == checkpoint.id
            and details.get("state_patch_sha256") != canonical_state_patch_sha256(state)
        ):
            return None
    return dict(state)


def finished_workflow_state(
    db: Session, *, task_id: int, excluding_attempt_id: int
) -> dict | None:
    """W1-3a: the final graph state of an earlier attempt, when the graph ran
    to its end and only saving failed; None when there is anything to rerun.

    Only the newest node snapshot counts, from the same frozen task contract,
    and a state that asked for a retry is never reused.
    """
    checkpoint = (
        db.query(WorkflowCheckpoint)
        .join(
            TaskExecutionAttempt,
            WorkflowCheckpoint.execution_attempt_id == TaskExecutionAttempt.id,
        )
        .filter(
            TaskExecutionAttempt.task_id == task_id,
            TaskExecutionAttempt.id != excluding_attempt_id,
            WorkflowCheckpoint.state_patch["workflow_state"].is_not(None),
        )
        .order_by(WorkflowCheckpoint.id.desc())
        .first()
    )
    if checkpoint is None or checkpoint.next_node is not None:
        return None
    task = db.get(AnalysisTask, task_id)
    if task is None or checkpoint.execution_attempt_id <= segment_after_attempt(
        task.model_budget_snapshot
    ):
        return None  # W4-3 (#341): the user added budget to go on from there
    state = _trusted_workflow_state(
        db,
        checkpoint,
        expected_fingerprint=_task_input_fingerprint(db, task_id=task_id),
    )
    if state is None or not state.get("final_answer"):
        return None
    if (state.get("terminal_result") or {}).get("retryable"):
        return None
    return state


def wrap_up_reason(task: AnalysisTask) -> str | None:
    """W4-3 (#341): why the task stopped, once its user chose to end its wait."""
    wait = (task.result_data or {}).get(BUDGET_EXTENSION_KEY) or {}
    return wait["reason"] if wait.get("wrap_up") else None


def _may_publish_kept_result(db: Session, *, task: AnalysisTask) -> bool:
    """W0-4: whether a task with a spent budget gets one more attempt, only to
    publish what an earlier attempt kept: a reviewed report, or (W0-5) its data;
    or to end a task whose user chose that, whatever it kept.

    That attempt counts too, so one that keeps dying cannot repeat for ever.
    """
    if segment_attempts(task) > get_settings().analysis_task_max_attempts:
        return False
    if wrap_up_reason(task) is not None:
        return True
    state = WorkflowCheckpoint.state_patch["workflow_state"]
    return (
        db.query(WorkflowCheckpoint.id)
        .join(
            TaskExecutionAttempt,
            WorkflowCheckpoint.execution_attempt_id == TaskExecutionAttempt.id,
        )
        .filter(
            TaskExecutionAttempt.task_id == task.id,
            # Whether it may be published is decided there, under the task's scope.
            or_(
                func.jsonb_typeof(state["review_result"]["report"]) == "object",
                func.jsonb_typeof(state["data_result"]) == "object",
            ),
        )
        .first()
        is not None
    )


def _kept_states(db: Session, *, task_id: int) -> Iterator[dict]:
    """The task's saved graph states of every attempt, newest first, as far back
    as the last decision that settles the question: nothing older may hide it."""
    checkpoints = (
        db.query(WorkflowCheckpoint)
        .join(
            TaskExecutionAttempt,
            WorkflowCheckpoint.execution_attempt_id == TaskExecutionAttempt.id,
        )
        .filter(
            TaskExecutionAttempt.task_id == task_id,
            WorkflowCheckpoint.state_patch["workflow_state"].is_not(None),
        )
        .order_by(WorkflowCheckpoint.id.desc())
        .all()
    )
    expected_fingerprint = _task_input_fingerprint(db, task_id=task_id)
    for checkpoint in checkpoints:
        state = _trusted_workflow_state(
            db, checkpoint, expected_fingerprint=expected_fingerprint
        )
        if state is None:
            continue
        terminal = state.get("terminal_result") or {}
        if terminal.get("outcome") == "failed" and not terminal.get("retryable"):
            return  # the graph ended in failure
        if (state.get("plan") or {}).get("action") not in (None, "analyze"):
            return  # a new plan asked back or declined instead
        yield state


def latest_reviewed_state(db: Session, *, task_id: int) -> dict | None:
    """W0-4: the task's newest graph state holding a reviewed report that passed
    the reviewer's checks, to publish on a budget or time stop.

    Not simply the last checkpoint: a retry or replan clears the review before
    the next round starts, and a new attempt may stop before its own review.
    """
    for state in _kept_states(db, task_id=task_id):
        review = state.get("review_result") or {}
        answer = state.get("final_answer")
        if (
            isinstance(review, dict)
            and isinstance(review.get("report"), dict)
            and review.get("review_outcome") != "validation_failed"
            # A retryable failure is no result; the round before it may be.
            and (state.get("terminal_result") or {}).get("outcome") != "failed"
            and isinstance(answer, str)
            and answer.strip()
        ):
            return state
    return None


def latest_workflow_state(db: Session, *, task_id: int) -> dict | None:
    """The newest graph state the task saved, reviewed or not."""
    return next(_kept_states(db, task_id=task_id), None)


def _latest_stateful_checkpoint_before(
    db: Session, *, attempt_id: int, before_checkpoint_id: int
) -> WorkflowCheckpoint | None:
    """Return the prior trusted snapshot, excluding a failed node's own output."""
    return (
        db.query(WorkflowCheckpoint)
        .filter(
            WorkflowCheckpoint.execution_attempt_id == attempt_id,
            WorkflowCheckpoint.id < before_checkpoint_id,
            WorkflowCheckpoint.next_node.is_not(None),
            WorkflowCheckpoint.state_patch["workflow_state"].is_not(None),
        )
        .order_by(WorkflowCheckpoint.id.desc())
        .first()
    )


def retry_resume_node(db: Session, *, attempt: TaskExecutionAttempt) -> str | None:
    """Read the node whose execution was last entered by this attempt."""
    checkpoint = (
        db.query(WorkflowCheckpoint)
        .filter(
            WorkflowCheckpoint.execution_attempt_id == attempt.id,
            WorkflowCheckpoint.completed_node.is_not(None),
        )
        .order_by(WorkflowCheckpoint.id.desc())
        .first()
    )
    return checkpoint.completed_node if checkpoint is not None else None


def _retry_resume_state(
    db: Session,
    *,
    task_id: int,
    failed_attempt_id: int,
    failed_node: str,
    error_code: str,
    retry_number: int,
) -> tuple[dict | None, str | None]:
    """Recover before one failed node, retaining only earlier trusted state.

    Returns the state, or None and why its snapshot may not be resumed.
    """
    latest = _latest_stateful_checkpoint_for_attempt(db, attempt_id=failed_attempt_id)
    source = latest
    if latest is not None and latest.completed_node == failed_node:
        source = _latest_stateful_checkpoint_before(
            db,
            attempt_id=failed_attempt_id,
            before_checkpoint_id=latest.id,
        )
    expected_fingerprint = _task_input_fingerprint(db, task_id=task_id)
    for snapshot in (latest, source):
        if snapshot is not None:
            reason = checkpoint_rejection_reason(
                snapshot, expected_fingerprint=expected_fingerprint
            )
            if reason is not None:
                return None, reason
    state = source.state_patch.get("workflow_state") if source is not None else None
    resume_state = dict(state) if isinstance(state, dict) else {}
    decision = recovery_decision_for_node(failed_node)
    if decision is not None:
        resume_state = apply_recovery_decision(resume_state, decision)
    resume_state["retry_context"] = {
        "failed_node": failed_node,
        "error_code": error_code,
        "retry_number": retry_number,
        "recovery_mode": decision.mode if decision is not None else "retry_node",
    }
    return resume_state, None


def _settle_redelivered_events(db: Session, *, task: AnalysisTask) -> None:
    """Stop republishing events whose delivery reached an unclaimable task."""
    from app.modules.workflow.delivery.outbox import (
        settle_redelivered_analysis_task_events,
    )

    execution_id = task.active_execution_id or db.scalar(
        db.query(TaskExecutionAttempt.execution_id)
        .filter(TaskExecutionAttempt.task_id == task.id)
        .order_by(TaskExecutionAttempt.id.desc())
        .limit(1)
        .statement
    )
    if settle_redelivered_analysis_task_events(
        db, task_id=task.id, execution_id=execution_id
    ):
        db.commit()
    else:
        db.rollback()


def execution_wall_seconds(
    db: Session,
    *,
    task_id: int,
    now: datetime | None = None,
    after_attempt_id: int = 0,
) -> float:
    """Cumulative actual Worker execution time across attempts (excludes waits).

    Queue time, awaiting_review human wait time, and clarification waits happen
    between attempts, never inside a TaskExecutionAttempt row. Expired or
    unended attempts are capped at ``lease_expires_at`` so delayed Beat recovery
    cannot inflate a crashed attempt's execution time up to ``now``.

    An expired attempt is also capped one beat after its last heartbeat, the latest
    it can have lived while renewing: the wait for its lease is not work (#320).
    shortcut: beats that failed to save leave no trace, so a Worker that outlived
    them is undercounted; fixing that needs a record kept outside this database.
    """
    current = now or database_now(db)
    one_beat = timedelta(seconds=execution_heartbeat_interval_seconds())
    rows = (
        db.query(
            TaskExecutionAttempt.started_at,
            TaskExecutionAttempt.finished_at,
            TaskExecutionAttempt.lease_expires_at,
            TaskExecutionAttempt.heartbeat_at,
            TaskExecutionAttempt.status,
        )
        .filter(
            TaskExecutionAttempt.task_id == task_id,
            TaskExecutionAttempt.id > after_attempt_id,
        )
        .all()
    )
    total = 0.0
    for started_at, finished_at, lease_expires_at, heartbeat_at, status in rows:
        if started_at is None:
            continue
        end = finished_at or current
        if lease_expires_at is not None and (
            finished_at is None or status == "expired"
        ):
            end = min(end, lease_expires_at)
        if status == "expired":
            end = min(end, heartbeat_at + one_beat)
        total += max(0.0, (end - started_at).total_seconds())
    return total


def _current_step_id(db: Session, *, task_id: int, node: str) -> str:
    finished_runs = (
        db.query(func.count(WorkflowEvent.id))
        .filter(
            WorkflowEvent.task_id == task_id,
            WorkflowEvent.event_type == EVENT_TYPE_NODE_OBSERVATION,
            WorkflowEvent.node_name == node,
        )
        .scalar()
    )
    return step_identity(node, finished_runs=finished_runs)


def _record_interrupted_step(
    db: Session, *, task: AnalysisTask, attempt: TaskExecutionAttempt
) -> None:
    """W4-1: note the step an expired attempt started and never finished."""
    step = open_step(db, attempt_id=attempt.id)
    if step is None:
        return
    append_workflow_event(
        db,
        attempt=attempt,
        company_id=task.company_id,
        event_type=EVENT_TYPE_STEP_INTERRUPTED,
        node_name=step.split("#")[0],
        status="interrupted",
        error_code="execution_lease_expired",
        details={"step_id": step},
    )


def nodes_interrupted_twice(db: Session, *, task_id: int) -> set[str]:
    """Nodes whose same step stopped its Worker too often to run again."""
    steps = Counter(
        details["step_id"]
        for (details,) in db.query(WorkflowEvent.details).filter(
            WorkflowEvent.task_id == task_id,
            WorkflowEvent.event_type == EVENT_TYPE_STEP_INTERRUPTED,
        )
    )
    return {
        step.split("#")[0]
        for step, count in steps.items()
        if count >= MAX_STEP_INTERRUPTIONS
    }


def task_execution_exhaustion_reason(
    db: Session, *, task: AnalysisTask, now: datetime | None = None
) -> tuple[str, str] | None:
    """Return (error_type, error_message) once attempts or wall budget are spent,
    or one step was interrupted twice.  Both count per budget segment (#341).

    Approved drafts (review_publish_only) publish already-validated work and are
    never blocked by earlier execution retries or human review wait time.
    """
    if bool((task.result_data or {}).get("review_publish_only")):
        return None
    # Before the totals: a crash also spends them, and would hide this cause.
    if nodes_interrupted_twice(db, task_id=task.id):
        return (
            "StepInterruptedTwice",
            f"分析任务在同一步中断了 {MAX_STEP_INTERRUPTIONS} 次，已停止重试。",
        )
    settings = get_settings()
    max_attempts = settings.analysis_task_max_attempts
    max_wall_seconds = settings.analysis_task_max_wall_seconds
    if segment_attempts(task) >= max_attempts:
        return (
            "TaskAttemptsExhausted",
            f"分析任务累计尝试已达上限（{max_attempts} 次），已停止重试。",
        )
    current = now or database_now(db)
    spent = execution_wall_seconds(
        db,
        task_id=task.id,
        now=current,
        after_attempt_id=segment_after_attempt(task.model_budget_snapshot),
    )
    if spent >= max_wall_seconds:
        return (
            "TaskDeadlineExceeded",
            f"分析任务累计执行时间已超过总上限（{max_wall_seconds} 秒），已停止重试。",
        )
    return None


def _extracted_constraints(db: Session, *, task: AnalysisTask) -> dict | None:
    """The standing scope the task's newest checkpoint holds, if it is trusted."""
    saved = WorkflowCheckpoint.state_patch["workflow_state"]["conversation_state"]
    checkpoint = (
        db.query(WorkflowCheckpoint)
        .join(
            TaskExecutionAttempt,
            WorkflowCheckpoint.execution_attempt_id == TaskExecutionAttempt.id,
        )
        .filter(
            TaskExecutionAttempt.task_id == task.id,
            func.jsonb_typeof(saved) == "object",
        )
        .order_by(WorkflowCheckpoint.id.desc())
        .first()
    )
    if checkpoint is None:
        return None
    state = _trusted_workflow_state(
        db,
        checkpoint,
        expected_fingerprint=_task_input_fingerprint(db, task_id=task.id),
    )
    return state["conversation_state"].get("constraints") if state else None


def _another_task_may_save_state(
    db: Session, *, task: AnalysisTask, message_id: int
) -> bool:
    """Whether a newer question, or an unfinished one, froze this state too.

    A failed task saving first would make that task's own save a stale one.
    Compared by message: a retry has a newer task id but answers the old message.
    """
    asked = AnalysisTask.context_snapshot[(STATE_SNAPSHOT_KEY, "message_id")]
    others = db.query(AnalysisTask.id).filter(
        AnalysisTask.conversation_id == task.conversation_id,
        AnalysisTask.id != task.id,
        AnalysisTask.context_snapshot.has_key(STATE_SNAPSHOT_KEY),
        or_(
            asked.as_integer() > message_id,
            AnalysisTask.status.in_(
                ("queued", "running", "retrying", "awaiting_review")
            ),
        ),
    )
    return bool(db.query(others.exists()).scalar())


def keep_extracted_state(db: Session, *, task: AnalysisTask) -> None:
    """W1-4: a task that ends without a result keeps the scope its user set.

    Only the constraints: the subject is the last finished analysis, and this
    is none.  Runs in the transaction that ends the task, before its assistant
    message is synced: a publish locks the state row and then the conversation.
    """
    frozen = (task.context_snapshot or {}).get(STATE_SNAPSHOT_KEY)
    if not frozen or task.conversation_id is None or task.company_id is None:
        return
    # The ending's own writes must not be flushed, and fail, inside the try.
    db.flush()
    try:
        # conversation_states has forced RLS; the maintenance jobs set no scope.
        set_tenant_scope(db, task.company_id)
        with db.begin_nested():
            constraints = _extracted_constraints(db, task=task)
            if constraints is None or constraints == frozen["state"]["constraints"]:
                return
            if _another_task_may_save_state(
                db, task=task, message_id=frozen["message_id"]
            ):
                return
            current = load_state(db, task.conversation_id)
            save_state(
                db,
                conversation_id=task.conversation_id,
                company_id=task.company_id,
                state={**current.state, "constraints": constraints},
                expected_version=frozen["version"],
                task_id=task.id,
            )
    except SoftTimeLimitExceeded:
        raise  # the task is out of time, not this step
    except Exception as exc:
        if is_transient_database_error(exc):
            raise  # roll the ending back; recovery or redelivery ends the task again
        logger.exception("Task %s ended without its conversation state", task.id)


def _sync_failed_assistant_message(db: Session, task: AnalysisTask) -> None:
    """Keep the conversation message consistent when execution fails without a Worker."""
    if getattr(task, "conversation_id", None) is None:
        return
    from app.modules.conversations.repository import (
        get_assistant_message_by_task_id,
        touch_conversation,
    )

    assistant_message = get_assistant_message_by_task_id(db, task_id=task.id)
    if assistant_message is None:
        return
    assistant_message.status = "failed"
    assistant_message.content = task.error_message or "分析任务执行失败。"
    if task.conversation_id is not None:
        touch_conversation(db, conversation_id=task.conversation_id)


def _fold_resume_from_events(
    db: Session,
    *,
    task: AnalysisTask,
    current_attempt: TaskExecutionAttempt,
) -> FoldResult:
    """Fold ordered v2 workflow_events across prior attempts of ``task``."""
    rows = (
        db.query(
            WorkflowEvent,
            TaskExecutionAttempt.started_at,
            TaskExecutionAttempt.id,
        )
        .join(
            TaskExecutionAttempt,
            WorkflowEvent.execution_attempt_id == TaskExecutionAttempt.id,
        )
        .filter(
            WorkflowEvent.task_id == task.id,
            WorkflowEvent.execution_attempt_id != current_attempt.id,
            WorkflowEvent.event_type.in_(FOLDABLE_EVENT_TYPES),
        )
        .order_by(
            TaskExecutionAttempt.started_at.asc(),
            TaskExecutionAttempt.id.asc(),
            WorkflowEvent.sequence.asc(),
        )
        .all()
    )
    ordered = [
        OrderedWorkflowEvent(
            event=event,
            attempt_started_at=started_at,
            attempt_id=attempt_id,
        )
        for event, started_at, attempt_id in rows
    ]
    checkpoint_ids = sorted(
        {
            cid
            for entry in ordered
            if isinstance(entry.event.details, dict)
            for cid in (entry.event.details.get("checkpoint_id"),)
            if isinstance(cid, int) and not isinstance(cid, bool)
        }
    )
    # Deployment transition guard: if any earlier stateful checkpoint lacks a
    # corresponding v2 node_observation (e.g., attempt 1 ran before P2b deployed
    # and attempt 2 ran after), folding only v2 events would silently drop
    # pre-P2b state.  Fall back as a whole to the legacy checkpoint path.
    prior_stateful_checkpoint_ids = {
        checkpoint_id
        for (checkpoint_id,) in db.query(WorkflowCheckpoint.id)
        .join(
            TaskExecutionAttempt,
            WorkflowCheckpoint.execution_attempt_id == TaskExecutionAttempt.id,
        )
        .filter(
            TaskExecutionAttempt.task_id == task.id,
            TaskExecutionAttempt.id != current_attempt.id,
            WorkflowCheckpoint.next_node.is_not(None),
            WorkflowCheckpoint.state_patch["workflow_state"].is_not(None),
        )
        .all()
    }
    if prior_stateful_checkpoint_ids - set(checkpoint_ids):
        return FoldResult(
            has_v2_events=False,
            resume_next_node=None,
            resume_state=None,
            last_event_id=None,
        )
    checkpoints_by_id: dict[int, WorkflowCheckpoint] = {}
    if checkpoint_ids:
        checkpoints = (
            db.query(WorkflowCheckpoint)
            .filter(WorkflowCheckpoint.id.in_(checkpoint_ids))
            .all()
        )
        checkpoints_by_id = {checkpoint.id: checkpoint for checkpoint in checkpoints}
    return fold_workflow_events(
        ordered,
        checkpoints_by_id,
        expected_fingerprint=_task_input_fingerprint(db, task_id=task.id),
        current_retry_number=current_attempt.retry_number,
    )


def claim_execution(
    db: Session, *, task_id: int, celery_task_id: str | None, worker_id: str | None
) -> ClaimedExecution | None:
    """Claim queued/retrying work; only one delivery can create an attempt."""
    now = database_now(db)
    candidate = (
        db.query(AnalysisTask)
        .filter(
            AnalysisTask.id == task_id, AnalysisTask.status.in_(("queued", "retrying"))
        )
        .with_for_update()
        .one_or_none()
    )
    exhaustion = None
    if candidate is not None:
        exhaustion = task_execution_exhaustion_reason(db, task=candidate, now=now)
        if exhaustion is not None and not _may_publish_kept_result(db, task=candidate):
            error_type, error_message = exhaustion
            candidate.status = "failed"
            candidate.stage = "completed"
            candidate.completed_at = now
            candidate.active_execution_id = None
            candidate.error_type = error_type
            candidate.error_message = error_message
            keep_extracted_state(db, task=candidate)
            _sync_failed_assistant_message(db, candidate)
            db.commit()
            _settle_redelivered_events(db, task=candidate)
            return None
    execution_id = str(uuid4())
    claimed = (
        db.query(AnalysisTask)
        .filter(
            AnalysisTask.id == task_id, AnalysisTask.status.in_(("queued", "retrying"))
        )
        .update(
            {
                AnalysisTask.status: "running",
                AnalysisTask.stage: "planning",
                # Task duration is the wall-clock work interval beginning at
                # the first successful claim.  Per-attempt timing is held by
                # TaskExecutionAttempt, so a retry must not reset this value.
                AnalysisTask.started_at: func.coalesce(AnalysisTask.started_at, now),
                AnalysisTask.celery_task_id: celery_task_id,
                AnalysisTask.active_execution_id: execution_id,
                AnalysisTask.error_message: None,
                AnalysisTask.error_type: None,
                AnalysisTask.attempt_count: AnalysisTask.attempt_count + 1,
            },
            synchronize_session=False,
        )
    )
    if not claimed:
        db.rollback()
        task = db.get(AnalysisTask, task_id)
        if task is not None and task.active_execution_id is not None:
            attempt = (
                db.query(TaskExecutionAttempt)
                .filter(
                    TaskExecutionAttempt.task_id == task.id,
                    TaskExecutionAttempt.execution_id == task.active_execution_id,
                )
                .one_or_none()
            )
            if attempt is not None:
                append_workflow_event(
                    db,
                    attempt=attempt,
                    company_id=task.company_id,
                    event_type="execution_claim_rejected",
                    node_name="claim_execution",
                    status="rejected",
                    error_code="execution_already_claimed",
                    details={"operation": "claim_execution"},
                )
                db.commit()
        if task is not None:
            _settle_redelivered_events(db, task=task)
        return None
    task = db.get(AnalysisTask, task_id)
    assert task is not None
    # The claim uses a bulk UPDATE with synchronize_session=False.  Refresh before
    # using attempt_count so the attempt records this delivery's real retry number.
    db.refresh(task)
    attempt = TaskExecutionAttempt(
        task_id=task.id,
        execution_id=execution_id,
        worker_id=worker_id,
        celery_task_id=celery_task_id,
        retry_number=task.attempt_count,
        lease_expires_at=now + timedelta(seconds=LEASE_SECONDS),
        heartbeat_at=now,
        workflow_version=effective_workflow_version(task),
    )
    db.add(attempt)
    db.flush()
    _append_checkpoint(
        db,
        attempt=attempt,
        sequence=0,
        completed_node=None,
        next_node="planner_node",
        state_patch={},
        recovery_instruction="resume_from_next_node",
        timestamp=now,
    )
    append_workflow_event(
        db,
        attempt=attempt,
        company_id=task.company_id,
        event_type="execution_claimed",
        status="running",
        details={"retry_number": attempt.retry_number},
    )
    # Broker acceptance is not delivery.  Only this successful atomic task claim
    # records that the outbox event reached one effective Worker execution.
    from app.modules.workflow.delivery.outbox import (
        mark_analysis_task_event_worker_claimed,
    )

    mark_analysis_task_event_worker_claimed(
        db, task_id=task.id, execution_id=execution_id
    )
    db.commit()
    db.refresh(task)
    db.refresh(attempt)
    if exhaustion is not None:
        return ClaimedExecution(task=task, attempt=attempt, exhausted=exhaustion)
    folded = _fold_resume_from_events(db, task=task, current_attempt=attempt)
    if folded.has_v2_events:
        if folded.rejection_event_type is not None:
            details: dict[str, object] = {
                "reason": folded.rejection_reason or "fold_rejected"
            }
            if folded.rejection_event_type == EVENT_TYPE_FOLD_MISMATCH:
                details["event_id"] = folded.mismatch_event_id
                details["checkpoint_id"] = folded.mismatch_checkpoint_id
            append_workflow_event(
                db,
                attempt=attempt,
                company_id=task.company_id,
                event_type=folded.rejection_event_type,
                status="running",
                details=details,
            )
            db.commit()
            return ClaimedExecution(task=task, attempt=attempt)
        return ClaimedExecution(
            task=task,
            attempt=attempt,
            resume_next_node=folded.resume_next_node,
            resume_state=folded.resume_state,
        )
    previous_checkpoint = (
        db.query(WorkflowCheckpoint)
        .join(
            TaskExecutionAttempt,
            WorkflowCheckpoint.execution_attempt_id == TaskExecutionAttempt.id,
        )
        .filter(
            TaskExecutionAttempt.task_id == task.id,
            TaskExecutionAttempt.id != attempt.id,
        )
        .order_by(WorkflowCheckpoint.id.desc())
        .first()
    )
    if (
        previous_checkpoint is not None
        and previous_checkpoint.recovery_instruction == "retry_same_execution_scope"
    ):
        failed_node = previous_checkpoint.next_node
        patch = previous_checkpoint.state_patch
        error_code = (
            (patch.get("retry_error_code") if isinstance(patch, dict) else None)
            or previous_checkpoint.error_code
            or "retryable_execution_error"
        )
        if isinstance(failed_node, str):
            resume_state, rejection_reason = _retry_resume_state(
                db,
                task_id=task.id,
                failed_attempt_id=previous_checkpoint.execution_attempt_id,
                failed_node=failed_node,
                error_code=error_code,
                retry_number=attempt.retry_number,
            )
            if rejection_reason is not None:
                _record_resume_rejected(
                    db, task=task, attempt=attempt, reason=rejection_reason
                )
                return ClaimedExecution(task=task, attempt=attempt)
            # Frozen scope and budget are reloaded from AnalysisTask.  The graph
            # restarts only the failed node, with outputs from earlier nodes intact.
            return ClaimedExecution(
                task=task,
                attempt=attempt,
                resume_next_node=failed_node,
                resume_state=resume_state,
            )
        # No entered node was durably recorded.  Starting from immutable inputs is
        # safer than guessing a node or reusing terminal state.
        return ClaimedExecution(task=task, attempt=attempt)
    checkpoint = _latest_resume_checkpoint(
        db, task_id=task.id, excluding_attempt_id=attempt.id
    )
    if checkpoint is None:
        rejection_reason = _resume_checkpoint_rejection_reason(
            db, task_id=task.id, excluding_attempt_id=attempt.id
        )
        if rejection_reason is not None:
            _record_resume_rejected(
                db, task=task, attempt=attempt, reason=rejection_reason
            )
    resume_state = (
        checkpoint.state_patch.get("workflow_state")
        if checkpoint is not None and isinstance(checkpoint.state_patch, dict)
        else None
    )
    return ClaimedExecution(
        task=task,
        attempt=attempt,
        resume_next_node=checkpoint.next_node if checkpoint is not None else None,
        resume_state=resume_state if isinstance(resume_state, dict) else None,
    )


def renew_execution_lease(db: Session, *, task_id: int, execution_id: str) -> bool:
    """Extend a still-live execution lease from a dedicated Worker Session."""
    # Task before execution, as in every write that needs both (#329, #374).
    task = (
        db.query(AnalysisTask)
        .filter(
            AnalysisTask.id == task_id,
            AnalysisTask.active_execution_id == execution_id,
            AnalysisTask.status == "running",
        )
        .with_for_update()
        .one_or_none()
    )
    if task is None:
        db.rollback()
        return False

    attempt = (
        db.query(TaskExecutionAttempt)
        .filter(
            TaskExecutionAttempt.task_id == task_id,
            TaskExecutionAttempt.execution_id == execution_id,
            TaskExecutionAttempt.status == "running",
        )
        # Not FOR UPDATE: an insert's foreign key check may hold this row while it
        # waits for the task.
        .with_for_update(key_share=True)
        .one_or_none()
    )
    if attempt is None:
        db.rollback()
        return False

    now = database_now(db)
    if attempt.lease_expires_at <= now:
        db.rollback()
        return False

    attempt.heartbeat_at = now
    attempt.lease_expires_at = now + timedelta(seconds=LEASE_SECONDS)
    db.commit()
    return True


def checkpoint_stage(
    db: Session,
    *,
    attempt: TaskExecutionAttempt,
    stage: str,
    completed_node: str | None = None,
) -> bool:
    """Persist progress only while this execution still owns the task.

    W4-1: for a graph node this is the write-ahead entry, committed before it runs.
    """
    # First, for its lock: the checkpoint and the event below lock the execution.
    updated = (
        db.query(AnalysisTask)
        .filter(
            AnalysisTask.id == attempt.task_id,
            AnalysisTask.active_execution_id == attempt.execution_id,
            AnalysisTask.status == "running",
        )
        .update({AnalysisTask.stage: stage}, synchronize_session=False)
    )
    if not updated:
        db.rollback()
        return False
    now = database_now(db)
    sequence = (
        db.query(func.coalesce(func.max(WorkflowCheckpoint.sequence), -1))
        .filter(WorkflowCheckpoint.execution_attempt_id == attempt.id)
        .scalar()
        + 1
    )
    _append_checkpoint(
        db,
        attempt=attempt,
        sequence=sequence,
        completed_node=completed_node,
        next_node=stage,
        state_patch={"stage": stage},
        recovery_instruction="resume_from_next_node",
        timestamp=now,
    )
    details = {"stage": stage}
    if completed_node is not None:  # saving the result is a stage, not a step
        details["step_id"] = _current_step_id(
            db, task_id=attempt.task_id, node=completed_node
        )
    task = db.get(AnalysisTask, attempt.task_id)
    append_workflow_event(
        db,
        attempt=attempt,
        company_id=task.company_id if task is not None else None,
        event_type=EVENT_TYPE_STAGE_STARTED,
        node_name=completed_node or stage,
        status="running",
        details=details,
    )
    attempt.lease_expires_at = now + timedelta(seconds=LEASE_SECONDS)
    db.commit()
    return True


def checkpoint_workflow_state(
    db: Session,
    *,
    attempt: TaskExecutionAttempt,
    stage: str,
    completed_node: str,
    next_node: str | None,
    workflow_state: dict,
) -> bool:
    """Durably save safe node output while this Worker still owns the task."""
    now = database_now(db)
    updated = (
        db.query(AnalysisTask)
        .filter(
            AnalysisTask.id == attempt.task_id,
            AnalysisTask.active_execution_id == attempt.execution_id,
            AnalysisTask.status == "running",
        )
        .update({AnalysisTask.stage: stage}, synchronize_session=False)
    )
    if not updated:
        db.rollback()
        return False
    sequence = (
        db.query(func.coalesce(func.max(WorkflowCheckpoint.sequence), -1))
        .filter(WorkflowCheckpoint.execution_attempt_id == attempt.id)
        .scalar()
        + 1
    )
    checkpoint = _append_checkpoint(
        db,
        attempt=attempt,
        sequence=sequence,
        completed_node=completed_node,
        next_node=next_node,
        state_patch={"workflow_state": workflow_state},
        recovery_instruction="resume_from_next_node",
        timestamp=now,
    )
    task = db.get(AnalysisTask, attempt.task_id)
    append_workflow_event(
        db,
        attempt=attempt,
        company_id=task.company_id if task is not None else None,
        event_type=EVENT_TYPE_NODE_OBSERVATION,
        node_name=completed_node,
        status="succeeded",
        details=build_node_observation_details(
            checkpoint_id=checkpoint.id,
            step_id=_current_step_id(db, task_id=attempt.task_id, node=completed_node),
            completed_node=completed_node,
            next_node=next_node,
            workflow_state=workflow_state,
            task_input_fingerprint=checkpoint.task_input_fingerprint,
        ),
    )
    attempt.lease_expires_at = now + timedelta(seconds=LEASE_SECONDS)
    db.commit()
    return True


def finish_execution(
    db: Session,
    *,
    attempt: TaskExecutionAttempt,
    task_status: str,
    attempt_status: str | None = None,
    result_summary: str | None,
    result_data: dict,
    error_message: str | None,
    commit: bool = True,
) -> bool:
    """Persist a terminal result or review hold only while ownership is current.

    ``commit=False`` leaves an accepted result uncommitted, so the caller can
    commit it together with what the user sees.  A refusal is always recorded.
    """
    require_task_transition("running", task_status)
    now = database_now(db)
    updated = (
        db.query(AnalysisTask)
        .filter(
            AnalysisTask.id == attempt.task_id,
            AnalysisTask.active_execution_id == attempt.execution_id,
            AnalysisTask.status == "running",
        )
        .update(
            {
                AnalysisTask.status: task_status,
                AnalysisTask.stage: (
                    "awaiting_review"
                    if task_status == "awaiting_review"
                    else "completed"
                ),
                AnalysisTask.result_summary: result_summary,
                AnalysisTask.result_data: result_data,
                AnalysisTask.error_message: error_message,
                AnalysisTask.completed_at: None
                if task_status == "awaiting_review"
                else now,
                AnalysisTask.active_execution_id: None,
            },
            synchronize_session=False,
        )
    )
    if not updated:
        db.rollback()
        task = db.get(AnalysisTask, attempt.task_id)
        if task is not None:
            append_workflow_event(
                db,
                attempt=attempt,
                company_id=task.company_id,
                event_type="execution_write_rejected",
                node_name="saving_result",
                status="rejected",
                error_code="execution_fence_lost",
                details={"operation": "finish_execution"},
            )
            db.commit()
        return False
    attempt.status = attempt_status or task_status
    attempt.finished_at = now
    _append_checkpoint(
        db,
        attempt=attempt,
        sequence=(
            db.query(func.coalesce(func.max(WorkflowCheckpoint.sequence), -1))
            .filter(WorkflowCheckpoint.execution_attempt_id == attempt.id)
            .scalar()
            + 1
        ),
        completed_node=(
            "review_submission" if task_status == "awaiting_review" else "saving_result"
        ),
        next_node=(
            "review_approval_publish" if task_status == "awaiting_review" else None
        ),
        state_patch={"task_status": task_status},
        recovery_instruction=(
            "await_human_review" if task_status == "awaiting_review" else "terminal"
        ),
        timestamp=now,
    )
    task = db.get(AnalysisTask, attempt.task_id)
    if task is None:
        raise RuntimeError("analysis task disappeared before execution completion")
    append_workflow_event(
        db,
        attempt=attempt,
        company_id=task.company_id,
        event_type="execution_finished",
        node_name="saving_result",
        status=task_status,
        details={"attempt_status": attempt.status},
    )
    if commit:
        db.commit()
    return True


def transition_execution(
    db: Session,
    *,
    attempt: TaskExecutionAttempt,
    task_status: str,
    stage: str,
    attempt_status: str,
    error_type: str | None,
    error_message: str | None,
    recovery_instruction: str,
    next_node: str | None,
    retry_error_code: str | None = None,
) -> AnalysisTask | None:
    """Atomically relinquish an execution after a retry or failure.

    The conditional update is the ownership proof.  The caller may enrich the
    returned record (for example, its conversation message) and commit that
    work in the same transaction.  A stale Worker receives ``None`` and must
    not write anything further.
    """
    require_task_transition("running", task_status)
    now = database_now(db)
    updated = (
        db.query(AnalysisTask)
        .filter(
            AnalysisTask.id == attempt.task_id,
            AnalysisTask.active_execution_id == attempt.execution_id,
            AnalysisTask.status == "running",
        )
        .update(
            {
                AnalysisTask.status: task_status,
                AnalysisTask.stage: stage,
                AnalysisTask.error_type: error_type,
                AnalysisTask.error_message: error_message,
                # W0-6: every terminal status records when it ended.
                AnalysisTask.completed_at: None if task_status == "retrying" else now,
                AnalysisTask.active_execution_id: None,
            },
            synchronize_session=False,
        )
    )
    if not updated:
        db.rollback()
        return None

    record = db.get(AnalysisTask, attempt.task_id)
    assert record is not None
    attempt.status = attempt_status
    attempt.finished_at = now
    checkpoint = _append_checkpoint(
        db,
        attempt=attempt,
        sequence=(
            db.query(func.coalesce(func.max(WorkflowCheckpoint.sequence), -1))
            .filter(WorkflowCheckpoint.execution_attempt_id == attempt.id)
            .scalar()
            + 1
        ),
        completed_node=record.stage,
        next_node=next_node,
        state_patch={
            "task_status": task_status,
            "stage": stage,
            **(
                {"retry_error_code": retry_error_code}
                if retry_error_code is not None
                else {}
            ),
        },
        error_code=error_type,
        recovery_instruction=recovery_instruction,
        timestamp=now,
    )
    if (
        recovery_instruction == "retry_same_execution_scope"
        and isinstance(next_node, str)
        and next_node
    ):
        decision = recovery_decision_for_node(next_node)
        append_workflow_event(
            db,
            attempt=attempt,
            company_id=record.company_id,
            event_type=EVENT_TYPE_RECOVERY_INVALIDATION,
            node_name=next_node,
            status=task_status,
            error_code=retry_error_code or error_type,
            details=build_recovery_invalidation_details(
                failed_node=next_node,
                sequence=checkpoint.sequence,
                invalidated_state_keys=(
                    decision.invalidated_state_keys if decision is not None else []
                ),
                recovery_mode=decision.mode if decision is not None else "retry_node",
                error_code=retry_error_code
                or error_type
                or "retryable_execution_error",
                retry_number=attempt.retry_number + 1,
            ),
        )
    append_workflow_event(
        db,
        attempt=attempt,
        company_id=record.company_id,
        event_type="execution_transitioned",
        node_name=stage,
        status=task_status,
        error_code=error_type,
        details={"recovery_instruction": recovery_instruction, "next_node": next_node},
    )
    return record


def recover_expired_executions(
    db: Session, *, now: datetime | None = None
) -> list[int]:
    """Release only still-owned expired attempts for a fresh Worker claim."""
    current = now or database_now(db)
    expired = (
        db.query(
            TaskExecutionAttempt.id,
            TaskExecutionAttempt.task_id,
            TaskExecutionAttempt.execution_id,
        )
        .filter(
            TaskExecutionAttempt.status == "running",
            TaskExecutionAttempt.lease_expires_at <= current,
        )
        .all()
    )
    task_ids: list[int] = []
    for attempt_id, task_id, execution_id in expired:
        # The same order and lock as in renew_execution_lease.
        task = (
            db.query(AnalysisTask)
            .filter(
                AnalysisTask.id == task_id,
                AnalysisTask.status == "running",
                AnalysisTask.active_execution_id == execution_id,
            )
            .with_for_update()
            .one_or_none()
        )
        attempt = (
            db.query(TaskExecutionAttempt)
            .filter(
                TaskExecutionAttempt.id == attempt_id,
                TaskExecutionAttempt.status == "running",
                TaskExecutionAttempt.lease_expires_at <= current,
            )
            .with_for_update(key_share=True)
            .one_or_none()
        )
        if task is not None and attempt is not None:
            mark_interrupted_calls_unknown(
                db, task=task, now=current, execution_attempt_id=attempt.id
            )
            attempt.status = "expired"
            attempt.finished_at = current
            db.flush()
            _record_interrupted_step(db, task=task, attempt=attempt)
            exhaustion = task_execution_exhaustion_reason(db, task=task, now=current)
            if exhaustion is not None and not _may_publish_kept_result(db, task=task):
                error_type, error_message = exhaustion
                task.status = "failed"
                task.stage = "completed"
                task.completed_at = current
                task.active_execution_id = None
                task.error_type = error_type
                task.error_message = error_message
                keep_extracted_state(db, task=task)
                _sync_failed_assistant_message(db, task)
                append_workflow_event(
                    db,
                    attempt=attempt,
                    company_id=task.company_id,
                    event_type="execution_finished",
                    node_name="recover_expired_executions",
                    status="failed",
                    error_code=error_type,
                    details={"attempt_count": task.attempt_count},
                )
            else:
                task.status = "retrying"
                task.stage = "retrying"
                task.active_execution_id = None
                task.error_type = "ExecutionLeaseExpired"
                task.error_message = "执行租约已过期，正在恢复。"
                task_ids.append(attempt.task_id)
        # One commit per task: no lock on one conversation waits for another.
        db.commit()
    db.commit()
    return task_ids


def settle_cancelled_calls(db: Session) -> None:
    """Settle the call a cancelled task's Worker was in when it died.

    Only calls ``cancel_task`` marked: older rows are not backfilled.
    """
    now = database_now(db)
    left = (
        db.query(ModelCallRecord.task_id, ModelCallRecord.execution_attempt_id)
        .join(
            TaskExecutionAttempt,
            TaskExecutionAttempt.id == ModelCallRecord.execution_attempt_id,
        )
        .filter(
            ModelCallRecord.billing_status == "reserved",
            ModelCallRecord.error_code == CANCELLED_BEFORE_SETTLEMENT,
            TaskExecutionAttempt.lease_expires_at <= now,
        )
        .distinct()
        .all()
    )
    for task_id, attempt_id in left:
        # Task before calls, as in every settlement.
        task = db.get(
            AnalysisTask, task_id, with_for_update=True, populate_existing=True
        )
        if task is not None:
            mark_interrupted_calls_unknown(
                db, task=task, now=now, execution_attempt_id=attempt_id
            )
        # One commit per task keeps each row lock short.
        db.commit()


def stranded_retrying_task_ids(
    db: Session,
    *,
    older_than: timedelta,
    limit: int = 50,
    now: datetime | None = None,
) -> list[int]:
    """Find retrying work nobody holds: recovery committed it but delivery was lost."""
    current = now or database_now(db)
    return [
        task_id
        for (task_id,) in db.query(AnalysisTask.id)
        .filter(
            AnalysisTask.status == "retrying",
            AnalysisTask.active_execution_id.is_(None),
            AnalysisTask.updated_at <= current - older_than,
        )
        .order_by(AnalysisTask.updated_at)
        .limit(limit)
        .all()
    ]


STRANDED_REDELIVERY_EVENT = "stranded_redelivery"


def settle_stranded_task(
    db: Session,
    *,
    task_id: int,
    max_redeliveries: int,
    max_stranded: timedelta,
    now: datetime | None = None,
) -> Literal["redeliver", "exhausted", "claimed"]:
    """Count one more redelivery, or fail a task that stayed stranded too long.

    The row lock uses the Worker claim's own condition, so a task claimed meanwhile
    is left alone and a task failed here can no longer be claimed. Caller commits.
    """
    current = now or database_now(db)
    task = (
        db.query(AnalysisTask)
        .filter(
            AnalysisTask.id == task_id,
            AnalysisTask.status == "retrying",
            AnalysisTask.active_execution_id.is_(None),
        )
        .with_for_update()
        .one_or_none()
    )
    if task is None:
        return "claimed"
    attempt = (
        db.query(TaskExecutionAttempt)
        .filter(TaskExecutionAttempt.task_id == task_id)
        .order_by(TaskExecutionAttempt.id.desc())
        .first()
    )
    redeliveries = 0
    if attempt is not None:
        redeliveries = (
            db.query(func.count(WorkflowEvent.id))
            .filter(
                WorkflowEvent.execution_attempt_id == attempt.id,
                WorkflowEvent.event_type == STRANDED_REDELIVERY_EVENT,
            )
            .scalar()
        )
    # Redelivery never writes the task row, so updated_at still marks entry to retrying.
    stranded_for = current - task.updated_at
    exhausted = redeliveries >= max_redeliveries or stranded_for >= max_stranded
    if not exhausted:
        if attempt is not None:
            append_workflow_event(
                db,
                attempt=attempt,
                company_id=task.company_id,
                event_type=STRANDED_REDELIVERY_EVENT,
                node_name="reconcile_stranded",
                status="redelivering",
                details={"redelivery": redeliveries + 1},
            )
        return "redeliver"
    require_task_transition(task.status, "failed")
    task.status = "failed"
    task.stage = "completed"
    task.completed_at = current
    task.error_type = "DeliveryExhausted"
    task.error_message = "任务多次投递失败，已停止重试。"
    keep_extracted_state(db, task=task)
    if attempt is not None:
        append_workflow_event(
            db,
            attempt=attempt,
            company_id=task.company_id,
            event_type="delivery_exhausted",
            node_name="reconcile_stranded",
            status="failed",
            error_code="delivery_exhausted",
            details={"redeliveries": redeliveries},
        )
    return "exhausted"
