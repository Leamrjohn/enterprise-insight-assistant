"""W4-3 (#341): a task that spent its own budget waits for its user to add more.

``result_data[BUDGET_EXTENSION_KEY]`` holds the wait: why the task stopped, and
whether the user chose to end it (``wrap_up``).  The segments themselves are in the
frozen model budget (model_governance).
"""

from app.core.settings import get_settings
from app.modules.runtime.model_governance import (
    BUDGET_EXTENSION_KEY,
    budget_extensions_left,
    segment_after_attempt,
)
from app.modules.workflow.audit.events import append_workflow_event
from app.modules.workflow.lifecycle.checkpoint import WorkflowCheckpoint
from app.modules.workflow.lifecycle.event_fold import (
    EVENT_TYPE_RECOVERY_INVALIDATION,
    build_recovery_invalidation_details,
)
from app.modules.workflow.lifecycle.execution import (
    ClaimedExecution,
    transition_execution,
)
from app.modules.workflow.lifecycle.execution_attempt import TaskExecutionAttempt
from app.modules.workflow.lifecycle.recovery import RETRY_BUDGET_INSUFFICIENT
from app.modules.workflow.models import AnalysisTask
from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

WAITING_MESSAGE = (
    "本次分析的预算已用完，目前查到的内容已保存。"
    "可以继续尝试（会再用一份预算），也可以先看已有结果。"
)
_ROUTER = "smart_router_node"


def _segment_found_evidence(db: Session, *, task: AnalysisTask) -> bool:
    """Whether a source gave a usable result in the current budget segment.

    By the node that read it: later snapshots repeat what earlier segments found.
    """
    state = WorkflowCheckpoint.state_patch["workflow_state"]
    found = [
        and_(
            WorkflowCheckpoint.completed_node.in_((node, "action_loop_node")),
            or_(
                state[result]["status"].astext == "ready",
                state[result]["error_code"].astext == "no_matching_records",
            ),
        )
        for node, result in (
            ("data_node", "data_result"),
            ("knowledge_node", "knowledge_result"),
        )
    ]
    return (
        db.query(WorkflowCheckpoint.id)
        .join(
            TaskExecutionAttempt,
            WorkflowCheckpoint.execution_attempt_id == TaskExecutionAttempt.id,
        )
        .filter(
            TaskExecutionAttempt.task_id == task.id,
            TaskExecutionAttempt.id > segment_after_attempt(task.model_budget_snapshot),
            or_(*found),
        )
        .first()
        is not None
    )


def wait_for_budget(
    db: Session, *, execution: ClaimedExecution, reason: str
) -> AnalysisTask | None:
    """Release the Worker and ask the user, without committing.

    None when the task ends as it did before: the switch is off, no segment is
    left, the last one found nothing, or the task is no longer this Worker's.
    """
    task = db.get(AnalysisTask, execution.attempt.task_id)
    if (
        not get_settings().task_budget_extension_enabled
        or task is None
        or task.conversation_id is None
        or budget_extensions_left(task) <= 0
        or not _segment_found_evidence(db, task=task)
    ):
        return None
    record = transition_execution(
        db,
        attempt=execution.attempt,
        task_status="waiting_user",
        stage="completed",
        attempt_status="incomplete",
        error_type=None,
        error_message=None,
        recovery_instruction="await_budget_extension",
        next_node=None,
    )
    if record is None:
        return None
    if reason == RETRY_BUDGET_INSUFFICIENT:
        # The graph ran to its end: tell a resume to let the router decide again.
        append_workflow_event(
            db,
            attempt=execution.attempt,
            company_id=record.company_id,
            event_type=EVENT_TYPE_RECOVERY_INVALIDATION,
            node_name=_ROUTER,
            status="waiting_user",
            error_code=reason,
            details=build_recovery_invalidation_details(
                failed_node=_ROUTER,
                sequence=0,
                invalidated_state_keys=[],
                recovery_mode="retry_node",
                error_code=reason,
                retry_number=execution.attempt.retry_number + 1,
            ),
        )
    record.result_summary = WAITING_MESSAGE
    record.result_data = {
        "type": reason,
        # An evaluation reads this one: not a question back to the user.
        "answer_result": {"kind": "cannot_answer", "reason_code": reason},
        BUDGET_EXTENSION_KEY: {"reason": reason, "wrap_up": False},
    }
    return record
