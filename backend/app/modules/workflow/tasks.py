"""Celery 任务入口：读取已提交任务，执行 LangGraph，并保存图的结果。"""

import copy
import errno
import logging
import os
import random as _random
import re
from contextlib import ExitStack, contextmanager
from datetime import datetime
from threading import Event, Thread
from time import monotonic
from typing import Any, cast

from app.core import tracing
from app.core.celery_app import celery_app
from app.core.config.snapshot import runtime_settings, task_config_scope
from app.core.exceptions import PermanentModelError, RetryableModelError
from app.core.heartbeat import write_runtime_identity
from app.core.logging import (
    execution_attempt_id_context,
    request_id_context,
    task_id_context,
)
from app.core.settings import get_settings
from app.db.clock import database_now
from app.db.errors import is_transient_database_error
from app.db.session import SessionLocal, set_tenant_scope
from app.modules.analysis.planner.assumptions import (
    all_time_limitations,
    assumption_limitations,
)
from app.modules.analysis.planner.facts import extract_question_facts
from app.modules.analysis.planner.planning import CONTEXT_TOO_LONG_TEXT
from app.modules.analysis.planner.rules import rule_question, shadow_details
from app.modules.conversations.models import (  # noqa: F401
    Conversation,
    ConversationMessage,
)
from app.modules.conversations.repository import (
    get_assistant_message_by_task_id,
    touch_conversation,
)
from app.modules.conversations.review_hold import PENDING_REVIEW_TEXT
from app.modules.conversations.state import (
    DEPTH_SNAPSHOT_KEY,
    STATE_SNAPSHOT_KEY,
    merge_into_saved,
    save_state,
)
from app.modules.conversations.state_update import set_subject

# 导入所有模型确保 SQLAlchemy 能解析外键
from app.modules.evaluation.result_fingerprint import (
    result_fingerprint_from_data_result,
    revenue_month_comparison_fingerprint_from_data_result,
)
from app.modules.identity.models import User
from app.modules.input_artifacts.attachment_context import (
    build_task_attachment_context,
)
from app.modules.input_artifacts.processing.processing_storage import (
    get_artifact_processing_storage,
)
from app.modules.knowledge.rag.validity import business_today
from app.modules.memory.remote_rerank import planner_memory_reranker
from app.modules.memory.service import (
    persist_report_memory,
    select_planning_memory,
)
from app.modules.organizations.models import (
    BusinessDataSource,
    Company,
    SchemaSnapshot,
)
from app.modules.reporting.schemas import FinalAnalysisReport
from app.modules.reporting.suspicions import (
    evidence_sql,
    merged_marks,
    suspected_limitations,
)
from app.modules.reporting.validation import ReportValidationError, validate_report
from app.modules.reviews.service import citable_chunk_ids, create_review_request
from app.modules.runtime.model_governance import (
    ExecutionLeaseLost,
    ModelBudgetExceeded,
    model_call_scope,
)
from app.modules.runtime.prompts import get_prompt_registry
from app.modules.runtime.tool_guard import redis_breaker_store
from app.modules.runtime.tool_runtime import ToolRuntime, ToolRuntimeContext
from app.modules.runtime.writes.suspicions import open_suspicions
from app.modules.workflow.audit.events import append_workflow_event
from app.modules.workflow.delivery.outbox import (
    create_content_check_event,
    create_conversation_summary_event,
    create_memory_embedding_event,
)
from app.modules.workflow.lifecycle.budget_extension import (
    WAITING_MESSAGE,
    wait_for_budget,
)
from app.modules.workflow.lifecycle.coverage import (
    TaskCoveragePoint,
    coverage_by_point,
    coverage_points,
    with_coverage_limitations,
    with_coverage_opening,
    with_unanswered_points,
)
from app.modules.workflow.lifecycle.execution import (
    ClaimedExecution,
    checkpoint_stage,
    checkpoint_workflow_state,
    claim_execution,
    execution_heartbeat_interval_seconds,
    finish_execution,
    finished_workflow_state,
    keep_extracted_state,
    latest_reviewed_state,
    latest_workflow_state,
    nodes_interrupted_twice,
    renew_execution_lease,
    retry_resume_node,
    task_execution_exhaustion_reason,
    transition_execution,
    wrap_up_reason,
)
from app.modules.workflow.lifecycle.explanation import (
    STOPS,
    UNFINISHED_STATUSES,
    build_task_unfinished_explanation,
)
from app.modules.workflow.lifecycle.publication import (
    answer_result,
    approved_decision,
    decide_completion,
    report_has_answer,
)
from app.modules.workflow.lifecycle.recovery import RETRY_BUDGET_INSUFFICIENT
from app.modules.workflow.lifecycle.render_mode import resolve_task_modes
from app.modules.workflow.models import (
    AnalysisTask,
    AnalysisTaskDocument,
    AnalysisTaskInputArtifactVersion,
)
from app.modules.workflow.orchestration.graph import run_analysis
from app.modules.workflow.orchestration.nodes.reviewer import reviewer_node
from app.modules.workflow.orchestration.state import WorkflowState
from app.modules.workflow.orchestration.toolsets import build_toolset
from app.modules.workflow.orchestration.watermark import (
    dated_tables,
    measure,
    watermark_limitations,
)
from app.tool_service.writes import register_platform_writes
from celery.exceptions import SoftTimeLimitExceeded
from celery.signals import worker_init
from fastapi.encoders import jsonable_encoder
from sqlalchemy.orm import Session

# T11c: the worker applies low-risk writes, so it needs their handlers.
register_platform_writes()

logger = logging.getLogger(__name__)

# Validate prompt registry at import time because Celery's Signal.send swallows
# exceptions raised by worker_init receivers.
get_prompt_registry()


@worker_init.connect
def _record_worker_prompt_identity(**_kwargs: Any) -> None:
    """Record active prompt_set_version once the worker initializes."""
    write_runtime_identity(
        "worker",
        {
            "prompt_set_version": get_prompt_registry().prompt_set_version,
            "pid": os.getpid(),
        },
    )


TERMINAL_TASK_STATUSES = {"completed", "partial", "incomplete", "failed", "cancelled"}
GENERIC_WORKER_FAILURE_MESSAGE = "分析任务执行失败，请稍后重试。"
RETRYING_WORKER_MESSAGE = "分析服务暂时不可用，正在自动重试。"
# W0-4: what an attempt gets past its time to publish the result it kept.  Longer
# than one model call, shorter than the execution lease.
DEADLINE_GRACE_SECONDS = 2 * execution_heartbeat_interval_seconds()
# Celery's signal comes first; past this it was swallowed or never sent (Windows).
MISSED_SIGNAL_SECONDS = 5


def _frozen_allowed_chunk_ids(
    db, *, task_id: int, company_id: int | None = None, report: dict | None = None
) -> set[int] | None:
    """Return the persisted scope; an empty scope denies every chunk."""
    if not hasattr(db, "query"):
        return None
    return citable_chunk_ids(
        db, task_id=task_id, company_id=company_id, report=report or {}
    )


# Where a held task keeps its conversation state until approval.
HELD_STATE_KEY = "held_conversation_state"
# #317: how far the business data reached when the held draft's figures were read.
HELD_WATERMARK_KEY = "held_data_watermark"
REPORT_REJECTED_TEXT = "报告未通过发布前校验，未发布。"


def _deterministic_validation_result(
    review_result: dict[str, Any], report_validated: bool | None
) -> dict[str, object]:
    """Persist the existing deterministic gate outcomes without inferring missing checks."""
    answer_validation = review_result.get("answer_validation")
    checks = {
        name: answer_validation.get(name)
        if isinstance(answer_validation, dict)
        else None
        for name in ("schema_valid", "numbers_valid", "citations_valid")
    }
    checks["report_validated"] = report_validated
    values = list(checks.values())
    status = (
        "failed"
        if any(value is False for value in values)
        else ("passed" if all(value is True for value in values) else "unknown")
    )
    return {"status": status, "checks": checks}


def _evaluation_facts(workflow_result: dict[str, Any]) -> dict[str, object]:
    """Persist only structured execution facts that evaluation can later read."""
    plan = workflow_result.get("plan")
    data_result = workflow_result.get("data_result")
    data_result = data_result if isinstance(data_result, dict) else {}
    scope = plan.get("evaluation_scope") if isinstance(plan, dict) else None
    entities = (
        scope.get("entities")
        if isinstance(scope, dict)
        and isinstance(scope.get("entities"), list)
        and scope["entities"]
        and all(
            isinstance(entity, str) and entity.strip() for entity in scope["entities"]
        )
        else None
    )
    period = (
        scope.get("period")
        if isinstance(scope, dict)
        and isinstance(scope.get("period"), str)
        and scope["period"].strip()
        else None
    )
    data_status = data_result.get("status")
    data_error_code = data_result.get("error_code")
    return {
        "entities": entities,
        "period": period,
        "data_status": (
            data_status
            if data_status in {"ready", "insufficient_evidence", "failed", "not_run"}
            else None
        ),
        "data_error_code": (
            data_error_code
            if isinstance(data_error_code, str)
            and re.fullmatch(r"[a-z0-9_]{1,80}", data_error_code)
            else None
        ),
        "result_fingerprint": result_fingerprint_from_data_result(data_result),
        "semantic_result_fingerprint": revenue_month_comparison_fingerprint_from_data_result(
            data_result, period=period
        ),
    }


class RetryableAnalysisTaskError(Exception):
    """A dependency failed transiently and the whole analysis can be retried."""


# OS errors that repeat identically on retry: retrying only delays the failure.
_PERMANENT_OS_ERRORS = (
    PermissionError,
    FileNotFoundError,
    IsADirectoryError,
    NotADirectoryError,
)


def _is_retryable_exception(exc: Exception) -> bool:
    if is_transient_database_error(exc):
        return True
    if isinstance(exc, _PERMANENT_OS_ERRORS):
        return False
    if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
        return False
    return isinstance(
        exc,
        (ConnectionError, TimeoutError, OSError, RetryableModelError),
    )


def _retry_countdown(retries: int, *, random=None) -> float:
    """Exponential backoff with jitter in [0.5x, 1.5x] so failures do not retry in lockstep."""
    base = 2 ** (retries + 1)
    fraction = (random or _random.random)()
    return base * (0.5 + fraction)


def _duration_ms(db, record: AnalysisTask) -> int | None:
    started_at = getattr(record, "started_at", None)
    if started_at is None:
        return None
    return max(
        0,
        round((database_now(db) - started_at).total_seconds() * 1000),
    )


def _sync_assistant_message(
    db,
    record: AnalysisTask,
    *,
    status: str,
    content: str | None,
) -> None:
    if getattr(record, "conversation_id", None) is None:
        return
    assistant_message = get_assistant_message_by_task_id(db, task_id=record.id)
    if assistant_message is None:
        return
    assistant_message.status = status
    assistant_message.content = content
    if record.conversation_id is not None:
        touch_conversation(db, conversation_id=record.conversation_id)


def _record_question_facts(db, record: AnalysisTask, execution) -> None:
    """Shadow only (B2c): observe the question; a failure here must not fail the task."""
    try:
        details = extract_question_facts(record.question, business_today())
    except SoftTimeLimitExceeded:
        raise  # the task is out of time, not this step
    except Exception as exc:  # noqa: BLE001 - recording is optional
        logger.warning(
            "Question facts extraction failed",
            extra={"error_type": type(exc).__name__},
        )
        return
    append_workflow_event(
        db,
        attempt=execution.attempt,
        company_id=record.company_id,
        event_type="question_facts",
        node_name="planner",
        status="observed",
        details=details.event_details(),
    )


def _record_plan_rules(db, record: AnalysisTask, execution, plan) -> None:
    """Shadow only (B2d): what the rules would suggest beside the Planner's plan."""
    # It runs just before the result is saved, so even the event write is guarded;
    # the write sits in a savepoint and cannot spoil the result's transaction.
    try:
        plan = plan if isinstance(plan, dict) else None
        question, source = rule_question(record.question, plan)
        facts = extract_question_facts(question, business_today())
        append_workflow_event(
            db,
            attempt=execution.attempt,
            company_id=record.company_id,
            event_type="plan_rule_shadow",
            node_name="planner",
            status="observed",
            details={**shadow_details(facts, plan), "question_source": source},
        )
    except SoftTimeLimitExceeded:
        raise  # the task is out of time, not this step
    except Exception as exc:
        if is_transient_database_error(exc):
            raise  # the publish cannot commit either; the task retry saves it again
        logger.warning(
            "Plan rules shadow failed",
            extra={"error_type": type(exc).__name__},
        )


def _stop_if_cancelled(db, record: AnalysisTask) -> bool:
    """在每次不可逆操作前，以 Worker 自己的 Session 重新确认取消状态。"""
    db.refresh(record)
    if record.status != "cancelled":
        return False

    record.completed_at = database_now(db)
    _sync_assistant_message(
        db,
        record,
        status="cancelled",
        content="本次分析已取消。",
    )
    db.commit()

    logger.info(
        "Task cancelled; worker stopped before next stage",
        extra={
            "task_id": record.id,
            "user_id": record.user_id,
            "stage": record.stage,
            "attempt_count": record.attempt_count,
            "reason": "cancelled_by_user",
        },
    )
    return True


def _is_cancelled(db, record: AnalysisTask, *, stop_at: float) -> bool:
    """B1b: re-read the status before each graph node starts.

    W0-4: also where a time limit that a library swallowed still stops the task.
    """
    if monotonic() > stop_at:
        raise SoftTimeLimitExceeded()
    db.refresh(record)
    return record.status == "cancelled"


def _update_stage(
    db,
    record: AnalysisTask,
    execution: ClaimedExecution,
    stage: str,
    node_name: str | None = None,
) -> None:
    """Persist a frontend-visible workflow stage before entering that node."""
    db.refresh(record)
    if record.status == "cancelled":
        return
    checkpoint_stage(
        db,
        attempt=execution.attempt,
        stage=stage,
        completed_node=node_name,
    )


_NODE_STAGE = {
    "state_extract_node": "planning",
    "planner_node": "planning",
    "planner_semantic_review_node": "planning",
    "planner_terminal_node": "planning",
    "planning_failure_node": "planning",
    "data_node": "querying_data",
    "knowledge_node": "retrieving_knowledge",
    "reviewer_node": "composing_report",
    "smart_router_node": "composing_report",
}


def _checkpoint_workflow_node(
    db,
    record: AnalysisTask,
    execution: ClaimedExecution,
    completed_node: str,
    next_node: str | None,
    state_patch: dict,
) -> None:
    """Store only JSON-safe node output while the claimed execution owns it."""
    if not checkpoint_workflow_state(
        db,
        attempt=execution.attempt,
        stage=_NODE_STAGE.get(completed_node, "planning"),
        completed_node=completed_node,
        next_node=next_node,
        workflow_state=jsonable_encoder(state_patch),
    ):
        logger.info(
            "Task %s execution lost ownership after %s", record.id, completed_node
        )


def _claim_task(
    db, *, task_id: int, celery_task_id: str | None, worker_id: str | None
) -> ClaimedExecution | None:
    return claim_execution(
        db,
        task_id=task_id,
        celery_task_id=celery_task_id,
        worker_id=worker_id,
    )


@contextmanager
def _maintain_execution_lease(execution: ClaimedExecution):
    """Keep a blocking workflow alive without sharing its SQLAlchemy Session."""
    stop = Event()
    task_id = execution.attempt.task_id
    execution_id = execution.attempt.execution_id

    interval_seconds = execution_heartbeat_interval_seconds()
    # N-7: a main thread stuck past the task deadline (one that even the soft
    # time limit could not interrupt) must not keep its lease alive forever;
    # stop renewing so the lease expires and recovery can take over.
    renew_until = (
        monotonic()
        + get_settings().analysis_task_max_wall_seconds
        + DEADLINE_GRACE_SECONDS
    )

    def heartbeat() -> None:
        while not stop.wait(interval_seconds):
            if monotonic() > renew_until:
                logger.warning(
                    "Task %s ran past its deadline; lease not renewed", task_id
                )
                return
            heartbeat_db = SessionLocal()
            try:
                if not renew_execution_lease(
                    heartbeat_db,
                    task_id=task_id,
                    execution_id=execution_id,
                ):
                    return
            except Exception:
                heartbeat_db.rollback()
                logger.warning(
                    "Task %s execution heartbeat failed", task_id, exc_info=True
                )
            finally:
                heartbeat_db.close()

    thread = Thread(
        target=heartbeat, name=f"execution-heartbeat-{task_id}", daemon=True
    )
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=1)
        if thread.is_alive():
            logger.warning("Task %s execution heartbeat did not stop promptly", task_id)


def _data_only_state(
    db, record: AnalysisTask, execution: ClaimedExecution
) -> dict | None:
    """W0-5, #250: a question stopped before any review keeps the data it already
    has; a mixed one reports the document side as failed.

    The report comes from the same Reviewer, without its semantic review (a model
    call), so numbers are checked and nothing from the documents is published.
    """
    state = latest_workflow_state(db, task_id=record.id) or {}
    data = state.get("data_result") or {}
    history = state.get("loop_history") or [{}]
    route = (state.get("plan") or {}).get("route")
    if (
        route not in {"hybrid", "data_only"}
        # A review that already ran has decided on this data; never go around it.
        # A document retry clears that review but keeps the data.
        or state.get("review_result")
        or history[-1].get("action") == "retry_knowledge"
        or (
            data.get("status") != "ready"
            and data.get("error_code") != "no_matching_records"
        )
        # W4-1: the Reviewer below is what stopped the Worker twice.
        or "reviewer_node" in nodes_interrupted_twice(db, task_id=record.id)
    ):
        return None
    state = {
        **state,
        "question": record.question,
        "user_id": record.user_id,
        "company_id": record.company_id,
        "knowledge_result": (
            {"status": "failed", "error_code": "knowledge_stopped_early"}
            if route == "hybrid"
            else None
        ),
        "semantic_review_enabled": False,
    }
    # Same write-ahead entry as in the graph: a crash here counts for the step too.
    _update_stage(db, record, execution, "composing_report", "reviewer_node")
    state.update(reviewer_node(cast(WorkflowState, state)))
    review = state.get("review_result") or {}
    if not review.get("report") or review.get("review_outcome") == "validation_failed":
        return None
    review["semantic_review_error"] = "任务提前停止，未执行证据语义复核。"
    if route == "data_only":
        # Nothing else in this report says it is short of a full answer.
        review["review_status"] = review["review_outcome"] = "partial"
        review["report"]["limitations"].append(
            {
                "code": "semantic_review_not_run",
                "message": "任务提前停止，本次查询结果没有经过语义复核，只做了数字和格式校验。",
                "next_step": "引用前请核对数据证据里的查询，或稍后重试。",
            }
        )
    return state


def _is_interruption(exc: Exception) -> bool:
    """Not the kept result's fault: recovery publishes it once the lease expires."""
    return isinstance(exc, SoftTimeLimitExceeded) or is_transient_database_error(exc)


def _with_open_suspicions(db, record: AnalysisTask, state: dict) -> dict:
    """Read again: a mark made since the checkpoint must still show in the report
    and hold it for review.  Marks the state has stay."""
    if record.company_id is None or record.data_source_id is None:
        return state
    marks = open_suspicions(
        db, company_id=record.company_id, data_source_id=record.data_source_id
    )
    return {**state, "suspected_data": merged_marks(marks, state.get("suspected_data"))}


def _publish_kept_result(
    db, execution: ClaimedExecution, reason: str, *, answer_only: bool = False
) -> bool:
    """W0-4: on a budget, time or model service stop, publish the last reviewed
    result, or (W0-5, #250) the data the question already has.

    It goes through the same save path as a normal finish: deterministic
    validation, the review hold, cancellation and lease checks all apply, and
    the stop reason makes the answer partial.  False when nothing was kept, or with
    answer_only when what was kept only lists limitations.
    """
    record = db.get(AnalysisTask, execution.attempt.task_id)
    # An approved draft is the result to publish, not what came before it.
    if record is None or (record.result_data or {}).get("review_publish_only"):
        return False
    state = latest_reviewed_state(db, task_id=record.id)
    report = state["review_result"]["report"] if state else {}
    if not (report.get("confirmed_facts") or report.get("document_findings")):
        # Nothing reviewed, or a review without an answer that a replan followed.
        try:
            state = _data_only_state(db, record, execution) or state
        except Exception as exc:
            if _is_interruption(exc):
                raise
            # Called while the task is stopping: the stop must still be recorded.
            logger.exception("Task %s could not report its kept data", record.id)
            db.rollback()
    if state is None:
        return False
    try:
        # A report the final gate would reject is no kept result: the stop
        # keeps its own reason (and stays retryable) instead.
        kept = validate_report(
            copy.deepcopy(state["review_result"]["report"]),
            allowed_chunk_ids=_frozen_allowed_chunk_ids(
                db,
                task_id=record.id,
                company_id=record.company_id,
                report=state["review_result"]["report"],
            ),
        )
    except ReportValidationError:
        return False
    if answer_only and not report_has_answer(
        kept, state.get("data_result"), state.get("knowledge_result")
    ):
        return False
    terminal = {**(state.get("terminal_result") or {}), "reason": reason}
    state = {**state, "terminal_result": terminal}
    try:
        _save_workflow_result(
            db, record, execution, _with_open_suspicions(db, record, state)
        )
    except Exception as exc:
        if _is_interruption(exc):
            raise
        logger.exception("Task %s could not publish its kept result", record.id)
        db.rollback()
        return False
    return True


def _publish_after_failed_planning(
    db, execution: ClaimedExecution, workflow_result: dict[str, Any]
) -> bool:
    """#256: a replan clears the round before it, so when the new plan cannot be
    made the reviewed answer is only in a checkpoint.  Without one, the planning
    failure says more than a report of limitations would."""
    terminal = workflow_result.get("terminal_result") or {}
    if terminal.get("outcome") != "failed" or terminal.get("stage") != "planning":
        return False
    too_long = workflow_result.get("final_answer") == CONTEXT_TOO_LONG_TEXT
    reason = "planning_too_long" if too_long else "planning_failed"
    return _publish_kept_result(db, execution, reason, answer_only=True)


def _wait_for_budget(db, execution: ClaimedExecution, reason: str) -> bool:
    """W4-3 (#341): True when the task now waits for its user to add budget."""
    record = wait_for_budget(db, execution=execution, reason=reason)
    if record is None:
        return False
    record.duration_ms = _duration_ms(db, record)
    # Not waiting_user: that is a question the user's next message answers, and
    # this notice must not reach the Planner as one (history_messages).
    _sync_assistant_message(db, record, status="incomplete", content=WAITING_MESSAGE)
    db.commit()
    return True


def _finish_budget_exhausted(
    db, execution: ClaimedExecution, reason: str = ModelBudgetExceeded.code
) -> None:
    """End a task without model budget: publish what it kept, or incomplete."""
    if _publish_kept_result(db, execution, reason):
        return
    limitation = "模型调用预算已耗尽，未继续生成或修复内容。"
    # W0-4: nothing reviewed was kept, so do not say it was.
    summary = "模型调用预算已耗尽，本次没有可发布的结果。"
    if reason != ModelBudgetExceeded.code:
        # A monthly cap (#330): say whose, and what helps.
        limitation = summary = "".join(STOPS[reason])
    exhausted_result_data: dict[str, Any] = {
        "type": reason,
        "error_code": reason,
        "limitation": limitation,
        "answer_result": {"kind": "cannot_answer", "reason_code": reason},
    }
    current_task = db.get(AnalysisTask, execution.attempt.task_id)
    explanation, lease_lost = _explain_for_wrap_up(
        db,
        task=current_task,
        attempt=execution.attempt,
        status="incomplete",
        error_type=reason,
        result_data=exhausted_result_data,
    )
    if lease_lost:
        return
    if explanation is not None:
        exhausted_result_data["unfinished_explanation"] = explanation
    record = transition_execution(
        db,
        attempt=execution.attempt,
        # Decision 42 step 2a-1: nothing reviewed was kept, so incomplete.
        task_status="incomplete",
        stage="completed",
        attempt_status="incomplete",
        error_type=reason,
        error_message=limitation,
        recovery_instruction=f"{reason}_stop",
        next_node=None,
    )
    if record is None:
        return
    keep_extracted_state(db, task=record)
    record.duration_ms = _duration_ms(db, record)
    record.result_summary = summary
    record.result_data = exhausted_result_data
    _sync_assistant_message(
        db,
        record,
        status="incomplete",
        content=record.result_summary,
    )
    db.commit()


def _record_lease_lost(db, attempt, operation: str) -> None:
    task = db.get(AnalysisTask, attempt.task_id)
    append_workflow_event(
        db,
        attempt=attempt,
        company_id=task.company_id if task is not None else None,
        event_type="execution_write_rejected",
        status="rejected",
        error_code=ExecutionLeaseLost.code,
        details={"operation": operation},
    )
    db.commit()


def _explain_for_wrap_up(
    db: Session,
    *,
    task: AnalysisTask | None,
    attempt,
    status: str,
    error_type: str | None = None,
    result_data: dict[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, bool]:
    """Return (explanation, lease_lost).  Records lease loss on ``db`` if fenced."""
    if task is None or task.status != "running":
        return None, False
    try:
        return (
            build_task_unfinished_explanation(
                db,
                task=task,
                attempt=attempt,
                status=status,
                error_type=error_type,
                result_data=result_data,
            ),
            False,
        )
    except ExecutionLeaseLost as exc:
        db.rollback()
        if hasattr(db, "expire_all"):
            db.expire_all()
        _record_lease_lost(db, attempt, str(exc))
        return None, True


def _state_with_subject(workflow_result: dict, message_id: int | None) -> dict | None:
    """N-15 (user chose B, #2028): the scope this analysis covered becomes the
    subject a later "this region" or "same period" refers to."""
    state = workflow_result.get("conversation_state")
    if state is None:
        return None
    scope = (workflow_result.get("plan") or {}).get("evaluation_scope") or {}
    entities = [str(e) for e in scope.get("entities") or [] if e]
    period = scope.get("period") or None
    if not entities and not period:
        return state
    return set_subject(state, entities, period, message_id)


def _question_message_id(record: AnalysisTask) -> int | None:
    frozen = (record.context_snapshot or {}).get(STATE_SNAPSHOT_KEY)
    return (frozen or {}).get("message_id")


def _save_conversation_state(
    db, record: AnalysisTask, conversation_state: dict | None
) -> None:
    """M7: the state this task planned with, committed with its publication.

    If another task of the conversation saved since this one was created, the two
    states are merged: the newer message wins in each dimension (#265).
    """
    if conversation_state is None:
        return
    frozen = (record.context_snapshot or {}).get(STATE_SNAPSHOT_KEY)
    if not frozen or record.conversation_id is None or record.company_id is None:
        return
    # W0-3: optional, like the report memory: a state that cannot be saved
    # must not undo the publication it is committed with.
    # The publication's own writes must not be flushed, and fail, inside the try.
    db.flush()
    try:
        with db.begin_nested():
            if not save_state(
                db,
                conversation_id=record.conversation_id,
                company_id=record.company_id,
                state=conversation_state,
                expected_version=frozen["version"],
                task_id=record.id,
            ):
                merge_into_saved(
                    db,
                    conversation_id=record.conversation_id,
                    company_id=record.company_id,
                    state=conversation_state,
                    task_id=record.id,
                )
    except SoftTimeLimitExceeded:
        raise  # the task is out of time, not this step
    except Exception as exc:
        if is_transient_database_error(exc):
            raise  # the publish cannot commit either; the task retry saves it again
        logger.exception("Task %s published without its conversation state", record.id)


def _remember_report(db, record: AnalysisTask, report: FinalAnalysisReport) -> None:
    """Optional: a memory that cannot be saved must not undo the publication."""
    # The publication's own writes must not be flushed, and fail, inside the try.
    db.flush()
    try:
        with db.begin_nested():
            memory = persist_report_memory(db, task=record, report=report)
            # A report that repeats an older memory returns that one: no new vector.
            if memory is not None and memory.source_task_id == record.id:
                create_memory_embedding_event(db, task_id=record.id)
    except SoftTimeLimitExceeded:
        raise  # the task is out of time, not this step
    except Exception as exc:
        if is_transient_database_error(exc):
            raise  # the publish cannot commit either; the task retry saves it again
        logger.exception("Task %s published without its report memory", record.id)


def _queue_summary(db, record: AnalysisTask) -> None:
    """C9: request the summary in the publishing transaction; Beat delivers it."""
    if get_settings().conversation_summary_mode == "off":
        return
    if record.conversation_id is None:
        return
    if "summary_max_calls" not in (record.model_budget_snapshot or {}):
        return
    # The publication's own writes must not be flushed, and fail, inside the try.
    db.flush()
    try:
        with db.begin_nested():
            create_conversation_summary_event(db, task_id=record.id)
    except SoftTimeLimitExceeded:
        raise  # the task is out of time, not this step
    except Exception as exc:
        if is_transient_database_error(exc):
            raise  # the publish cannot commit either; the task retry saves it again
        logger.exception("Task %s published without its summary event", record.id)


def _queue_content_check(db, record: AnalysisTask) -> None:
    """Request post-task content check in the publishing transaction."""
    if get_settings().content_check_mode == "off":
        return
    if getattr(record, "company_id", None) is None:
        return
    if "content_check_max_calls" not in (record.model_budget_snapshot or {}):
        return
    db.flush()
    try:
        with db.begin_nested():
            create_content_check_event(db, task_id=record.id)
    except SoftTimeLimitExceeded:
        raise  # the task is out of time, not this step
    except Exception as exc:
        if is_transient_database_error(exc):
            raise
        logger.exception("Task %s published without its content check event", record.id)


def _save_coverage(
    db,
    record: AnalysisTask,
    workflow_result: dict[str, Any],
    report: FinalAnalysisReport | None,
) -> None:
    """W1-2a: optional like the summary: missing rows must not cost the answer."""
    company_id = getattr(record, "company_id", None)
    if company_id is None:
        return
    # The publication's own writes must not be flushed, and fail, inside the try.
    db.flush()
    try:
        with db.begin_nested():
            db.add_all(
                TaskCoveragePoint(task_id=record.id, company_id=company_id, **point)
                for point in coverage_by_point(
                    question=record.question,
                    workflow_result=workflow_result,
                    report=report,
                )
            )
    except SoftTimeLimitExceeded:
        raise  # the task is out of time, not this step
    except Exception as exc:
        if is_transient_database_error(exc):
            raise  # the publish cannot commit either; the task retry saves it again
        logger.exception("Task %s published without its coverage", record.id)


def _report_coverage(
    record: AnalysisTask,
    workflow_result: dict[str, Any],
    report: FinalAnalysisReport | None,
) -> list[dict[str, Any]]:
    """What the report opens with; empty when that is off.  Optional like the rows."""
    if report is None or not runtime_settings().report_coverage_opening_enabled:
        return []
    try:
        return coverage_points(
            question=record.question, workflow_result=workflow_result, report=report
        )
    except SoftTimeLimitExceeded:
        raise
    except Exception:
        logger.exception("Task %s published without its coverage opening", record.id)
        return []


def _output_settings(db, record: AnalysisTask) -> tuple[str, str]:
    """P0.5: the user's display preference and the company's review policy.

    Read when the task finishes, not when it was submitted.
    shortcut: a policy changed mid-run applies to running tasks; freeze it into
    config_snapshot if that ever matters (switching to strict mid-run is safer anyway).
    A missing user or company falls back to auto.
    """
    user = db.get(User, record.user_id) if record.user_id is not None else None
    company_id = getattr(record, "company_id", None)
    company = db.get(Company, company_id) if company_id is not None else None
    return (
        user.default_output_mode if user is not None else "auto",
        company.review_policy if company is not None else "auto",
    )


def _watermark_notes(
    db,
    record: AnalysisTask,
    execution: ClaimedExecution,
    workflow_result: dict[str, Any],
) -> list[dict[str, str]]:
    """W3-8: how far the business data reached; when an earlier attempt read it,
    also whether it changed since.  Notes only: failing here never costs the report."""
    watermark = workflow_result.get("data_watermark")
    used = dated_tables(workflow_result.get("data_result"))
    if not watermark or not used:
        return []
    now: dict[str, dict] | None = None
    if watermark["attempt_id"] != execution.attempt.id:
        now = {}
        terminal = workflow_result.get("terminal_result") or {}
        if terminal.get("reason") != "task_deadline_exceeded":  # no time to look
            try:
                now = _measure_again(db, record, execution)
            except Exception as exc:
                if _is_interruption(exc):
                    raise
                logger.exception("Task %s could not date its data again", record.id)
                db.rollback()
    return watermark_limitations(used, watermark["tables"], now)


def _measure_again(
    db, record: AnalysisTask, execution: ClaimedExecution
) -> dict[str, dict]:
    runtime = ToolRuntime(
        db=db,
        attempt=execution.attempt,
        context=ToolRuntimeContext(
            task_id=record.id,
            company_id=record.company_id,
            allowed_document_ids=frozenset(),
        ),
        breaker_store=redis_breaker_store(),
    )
    state = cast(WorkflowState, {"tool_runtime": runtime})
    return measure(build_toolset("data", state))


def _save_workflow_result(
    db,
    record: AnalysisTask,
    execution: ClaimedExecution,
    workflow_result: dict[str, Any],
) -> None:
    """将 LangGraph 的最终 State 转为当前 AnalysisTask 的可查询结果。

    当前表的 stage 仍是旧 RAG 枚举，因此本轮只在写库时使用现有的
    ``save_result`` 和 ``completed``。后续再单独迁移为 planning、data、
    knowledge、review 等更精确的阶段。
    """
    final_answer = workflow_result.get("final_answer")
    terminal_result = workflow_result.get("terminal_result")
    review_result = workflow_result.get("review_result") or {}
    raw_report = review_result.get("report")
    analysed = (workflow_result.get("plan") or {}).get("action") == "analyze"
    # #305: the part of the question the plan left out.
    unclear = workflow_result.get("unclear") if analysed else None
    if isinstance(raw_report, dict):
        # T14: code, not the model, says which labelled data the report used.
        raw_report["limitations"] = [
            # T9c: code states every assumption it made instead of asking back.
            *assumption_limitations(workflow_result.get("assumptions")),
            *all_time_limitations(workflow_result.get("data_result")),
            *_watermark_notes(db, record, execution, workflow_result),
            *(
                [
                    {
                        "code": "part_not_answered",
                        "message": unclear["message"],
                        "next_step": unclear["next_step"],
                    }
                ]
                if unclear
                else []
            ),
            *(raw_report.get("limitations") or []),
            *suspected_limitations(
                workflow_result.get("suspected_data") or [],
                evidence_sql(workflow_result.get("data_result")),
            ),
        ]
    report = None
    report_rejected = False
    if isinstance(raw_report, dict):
        allowed_chunk_ids = _frozen_allowed_chunk_ids(
            db,
            task_id=record.id,
            company_id=getattr(record, "company_id", None),
            report=raw_report,
        )
        try:
            report = validate_report(raw_report, allowed_chunk_ids=allowed_chunk_ids)
        except ReportValidationError as exc:
            # W0-1: a report the final gate rejects is not published; the task
            # ends partial with that reason instead of crashing into "failed".
            logger.warning(
                "Task %s report rejected before saving: %s", record.id, exc.code
            )
            report_rejected = True
            final_answer = REPORT_REJECTED_TEXT
        else:
            report = with_unanswered_points(report, workflow_result)
    if unclear and final_answer:
        # Only the asker reads the answer, so it may quote the question.
        final_answer = f"{final_answer}\n\n{unclear['ask']}"
    deterministic_validation = (
        _deterministic_validation_result(
            review_result, False if report_rejected else report is not None
        )
        if report is not None
        or report_rejected
        or isinstance(review_result.get("answer_validation"), dict)
        else None
    )

    if not checkpoint_stage(db, attempt=execution.attempt, stage="saving_result"):
        logger.info("Task %s execution lost ownership before saving", record.id)
        return
    if _stop_if_cancelled(db, record):
        return

    result_data = jsonable_encoder(
        {
            "type": "langgraph_workflow",
            "answer": final_answer,
            "plan": workflow_result.get("plan"),
            "planner_result": workflow_result.get("planner_result"),
            "terminal_result": terminal_result,
            "data_result": workflow_result.get("data_result"),
            "knowledge_result": workflow_result.get("knowledge_result"),
            "review_result": workflow_result.get("review_result"),
            "report": report.model_dump(mode="json") if report is not None else None,
            "evaluation_facts": _evaluation_facts(workflow_result),
            "execution": {
                "external_retry_count": workflow_result.get("external_retry_count", 0),
                "max_external_retries": workflow_result.get("max_external_retries", 0),
                "loop_stop_reason": workflow_result.get("loop_stop_reason"),
                "loop_history": workflow_result.get("loop_history", []),
                "scope_fingerprint": workflow_result.get("scope_fingerprint"),
            },
        }
    )
    if deterministic_validation is not None:
        result_data["deterministic_validation"] = deterministic_validation
    if workflow_result.get("state_extraction") is not None:
        result_data["state_extraction"] = workflow_result["state_extraction"]

    points = _report_coverage(record, workflow_result, report)
    if report is not None and points:
        report = with_coverage_limitations(report, points)

    # P0.5: render mode first, because the review policy reads it.
    suspected_data_present = report is not None and any(
        limitation.code == "suspected_data" for limitation in report.limitations
    )
    plan = workflow_result.get("plan")
    plan = plan if isinstance(plan, dict) else {}
    default_output_mode, review_policy = _output_settings(db, record)
    render_mode, render_reason, review_render_mode = resolve_task_modes(
        record.question,
        requested_output_mode=plan.get("requested_output_mode"),
        default_output_mode=default_output_mode,
        analysis_depth=plan.get("analysis_depth"),
        report=report,
        suspected_data_present=suspected_data_present,
        requested_analysis_depth=(record.context_snapshot or {}).get(
            DEPTH_SNAPSHOT_KEY
        ),
    )
    result_data["render_mode"] = render_mode
    result_data["render_reason"] = render_reason
    result_data["suspected_data_present"] = suspected_data_present

    decision = decide_completion(
        final_answer=final_answer,
        terminal_outcome=(terminal_result or {}).get("outcome"),
        terminal_reason=(terminal_result or {}).get("reason"),
        review_status=review_result.get("review_status"),
        report=report,
        company_id=getattr(record, "company_id", None),
        deterministic_validation=deterministic_validation,
        review_policy=review_policy,
        render_mode=review_render_mode,
        suspected_data_present=suspected_data_present,
        data_result=workflow_result.get("data_result"),
        knowledge_result=workflow_result.get("knowledge_result"),
    )
    task_status = decision.task_status
    attempt_status = decision.attempt_status
    result_data["publication"] = decision.publication_record()
    # Decision 42 step 1: None while a draft waits for review.
    result_data["answer_result"] = answer_result(
        decision=decision,
        outcome=(terminal_result or {}).get("outcome"),
        report=report,
        data_result=workflow_result.get("data_result"),
        knowledge_result=workflow_result.get("knowledge_result"),
    )
    if report is not None and points:
        report = with_coverage_opening(report, points)
        result_data["report"] = report.model_dump(mode="json")
    error_message = (
        "分析工作流未能生成可返回的结果。" if task_status == "failed" else None
    )
    if decision.report_location == "report_draft":
        # The review policy holds this report as a draft until a company admin
        # approves it.
        task_status = "awaiting_review"
        error_message = None
        result_data["report_draft"] = result_data.pop("report")
        result_data["review"] = {
            "status": "pending",
            "reason_code": decision.reason_code,
        }
    if decision.report_location == "none" and report is not None:
        # W0-2b: a report that may not publish is not kept for anyone to read.
        result_data["report"] = None
        result_data["review_result"] = {
            k: v
            for k, v in (result_data.get("review_result") or {}).items()
            if k != "report"
        }
    if task_status in UNFINISHED_STATUSES:
        explanation, lease_lost = _explain_for_wrap_up(
            db,
            task=record,
            attempt=execution.attempt,
            status=task_status,
            error_type=getattr(record, "error_type", None),
            result_data=result_data,
        )
        if lease_lost:
            return
        if explanation is not None:
            result_data["unfinished_explanation"] = explanation
        if _stop_if_cancelled(db, record):
            return
    _record_plan_rules(db, record, execution, workflow_result.get("plan"))
    held = task_status == "awaiting_review"
    if held:
        create_review_request(db, task=record, reason_code=decision.reason_code)
        # antigravity #2002: the user's own constraints this round are kept
        # and saved when the draft is approved (a rejection drops them).
        if workflow_result.get("conversation_state") is not None:
            result_data[HELD_STATE_KEY] = _state_with_subject(
                workflow_result, _question_message_id(record)
            )
        result_data[HELD_WATERMARK_KEY] = workflow_result.get("data_watermark")
    # W0-2a: the draft text stays in result_data for publishing; what the asker
    # reads says it waits for review.
    shown_answer = PENDING_REVIEW_TEXT if held else final_answer
    if not finish_execution(
        db,
        attempt=execution.attempt,
        task_status=task_status,
        attempt_status=attempt_status,
        result_summary=shown_answer,
        result_data=result_data,
        error_message=error_message,
        # Committed below with the assistant message: both are saved or neither.
        commit=False,
    ):
        logger.info("Task %s execution lost ownership before final publish", record.id)
        return
    db.refresh(record)
    _save_coverage(
        db,
        record,
        workflow_result,
        report if decision.report_location != "none" else None,
    )
    if report is not None and decision.report_location == "report":
        _remember_report(db, record, report)
    if task_status == "failed":
        keep_extracted_state(db, task=record)
    elif not held:
        _save_conversation_state(
            db,
            record,
            _state_with_subject(workflow_result, _question_message_id(record)),
        )
    if task_status == "waiting_user":
        record.clarification_status = "waiting"
        record.clarification_missing_fields = (terminal_result or {}).get(
            "missing_fields"
        )
    record.duration_ms = _duration_ms(db, record)

    _sync_assistant_message(
        db,
        record,
        status=task_status,
        content=shown_answer or GENERIC_WORKER_FAILURE_MESSAGE,
    )
    if task_status != "failed" and not held:
        _queue_summary(db, record)
    _queue_content_check(db, record)
    db.commit()


def _publish_approved_draft(
    db, record: AnalysisTask, execution: ClaimedExecution
) -> None:
    """Publish a pre-validated draft only after a separately audited approval."""
    result_data = dict(record.result_data or {})
    draft = result_data.get("report_draft")
    if draft is None:
        raise ValueError("approved review task is missing its report draft")
    # #317: the draft may have waited for days, so look at the data once more.  Only
    # notes are added: what the reviewer approved stays as it was.
    held = {
        "data_result": result_data.get("data_result"),
        # A draft held before the key existed: nothing to compare with.
        "data_watermark": result_data.pop(
            HELD_WATERMARK_KEY, {"attempt_id": None, "tables": {}}
        ),
    }
    try:
        notes = _watermark_notes(db, record, execution, held)
    except SoftTimeLimitExceeded:
        # The stop would fail the task, and an approved report may not be lost to a
        # note.  The hard time limit still ends a Worker that is stuck.
        db.rollback()
        held["terminal_result"] = {"reason": "task_deadline_exceeded"}
        notes = _watermark_notes(db, record, execution, held)
    if _stop_if_cancelled(db, record):
        return
    limitations = draft.get("limitations") or []
    added = [
        note
        for note in notes
        if note["code"] != "data_as_of" and note not in limitations
    ]
    draft = {**draft, "limitations": [*limitations, *added]}
    allowed_chunk_ids = _frozen_allowed_chunk_ids(
        db, task_id=record.id, company_id=record.company_id, report=draft
    )
    report = validate_report(draft, allowed_chunk_ids=allowed_chunk_ids)
    result_data.pop("review_publish_only", None)
    held_state = result_data.pop(HELD_STATE_KEY, None)
    result_data.pop("report_draft", None)
    result_data["report"] = report.model_dump(mode="json")
    result_data["review"] = {"status": "approved"}
    terminal_result = result_data.get("terminal_result") or {}
    approved = approved_decision(
        report,
        result_data.get("data_result"),
        result_data.get("knowledge_result"),
        review_status=(result_data.get("review_result") or {}).get("review_status"),
        terminal_reason=terminal_result.get("reason"),
    )
    result_data["publication"] = {
        **approved.publication_record(),
        "reason_code": "human_review_approved",
    }
    result_data["answer_result"] = answer_result(
        decision=approved,
        outcome=terminal_result.get("outcome"),
        report=report,
        data_result=result_data.get("data_result"),
        knowledge_result=result_data.get("knowledge_result"),
    )
    if approved.task_status in UNFINISHED_STATUSES:
        explanation, lease_lost = _explain_for_wrap_up(
            db,
            task=record,
            attempt=execution.attempt,
            status=approved.task_status,
            error_type=getattr(record, "error_type", None),
            result_data=result_data,
        )
        if lease_lost:
            return
        if explanation is not None:
            result_data["unfinished_explanation"] = explanation
    summary = result_data.get("answer") or report.executive_summary
    if not finish_execution(
        db,
        attempt=execution.attempt,
        task_status=approved.task_status,
        attempt_status=approved.attempt_status,
        result_summary=summary,
        result_data=result_data,
        error_message=None,
        commit=False,
    ):
        logger.info(
            "Task %s execution lost ownership before approved publish", record.id
        )
        return
    db.refresh(record)
    _remember_report(db, record, report)
    _save_conversation_state(db, record, held_state)
    record.duration_ms = _duration_ms(db, record)
    _sync_assistant_message(db, record, status=approved.task_status, content=summary)
    _queue_summary(db, record)  # held drafts were kept out of the summary until now
    db.commit()


def _queue_seconds(record: AnalysisTask) -> float | None:
    created_at = getattr(record, "created_at", None)
    if created_at is None:
        return None
    return round((datetime.now(created_at.tzinfo) - created_at).total_seconds(), 3)


def _retry_exhausted(
    db: Session, *, task_id: int, retries: int, max_retries: int, exc: Exception
) -> tuple[str, str, str] | None:
    """Return (error_type, message, recovery_instruction) when no retry may follow."""
    if retries >= max_retries:
        return type(exc).__name__, "分析服务暂时不可用。", "retry_budget_exhausted"
    task = db.get(AnalysisTask, task_id)
    reason = task_execution_exhaustion_reason(db, task=task) if task else None
    if reason is None:
        return None
    return reason[0], reason[1], "task_budget_exhausted"


def _finish_exhausted(
    db: Session,
    execution: ClaimedExecution,
    exhausted: tuple[str, str, str],
    *,
    kept_reason: str | None = None,
) -> bool:
    """End a task that may not run again: publish what it kept (True) or fail it."""
    error_type, message, recovery = exhausted
    if kept_reason is None:
        kept_reason = {
            "TaskDeadlineExceeded": "task_deadline_exceeded",
            "StepInterruptedTwice": "step_interrupted_twice",
        }.get(error_type, "task_attempts_exhausted")
    if _publish_kept_result(db, execution, kept_reason):
        return True
    current_task = db.get(AnalysisTask, execution.attempt.task_id)
    explanation, lease_lost = _explain_for_wrap_up(
        db,
        task=current_task,
        attempt=execution.attempt,
        status="failed",
        error_type=error_type,
        result_data=current_task.result_data if current_task is not None else None,
    )
    if lease_lost:
        return True
    record = transition_execution(
        db,
        attempt=execution.attempt,
        task_status="failed",
        stage="completed",
        attempt_status="failed",
        error_type=error_type,
        error_message=message,
        recovery_instruction=recovery,
        next_node=None,
    )
    if record is None:
        return False
    if explanation is not None:
        record.result_data = {
            **(record.result_data or {}),
            "unfinished_explanation": explanation,
        }
    keep_extracted_state(db, task=record)
    record.duration_ms = _duration_ms(db, record)
    _sync_assistant_message(
        db,
        record,
        status="failed",
        # The task-budget message tells the user why retries stopped.
        content=message
        if recovery == "task_budget_exhausted"
        else GENERIC_WORKER_FAILURE_MESSAGE,
    )
    db.commit()
    return False


@celery_app.task(
    bind=True,
    max_retries=3,
    # One attempt can never legitimately outlive the whole task wall budget.
    soft_time_limit=get_settings().analysis_task_max_wall_seconds,
    # W0-4: the soft limit cannot interrupt native code.  This kills the process;
    # its lease then expires and recovery publishes what the task kept.
    time_limit=get_settings().analysis_task_max_wall_seconds + DEADLINE_GRACE_SECONDS,
)
def process_analysis_task(self, task_id: int):
    """用独立数据库 Session 执行一次 LangGraph 分析工作流。"""
    stop_at = (
        monotonic()
        + get_settings().analysis_task_max_wall_seconds
        + MISSED_SIGNAL_SECONDS
    )
    db = SessionLocal()
    execution: ClaimedExecution | None = None
    trace_scope = ExitStack()
    request_id_token = None
    task_id_token = None
    attempt_id_token = None
    try:
        execution = _claim_task(
            db,
            task_id=task_id,
            celery_task_id=getattr(self.request, "id", None),
            worker_id=getattr(self.request, "hostname", None),
        )
        if execution is None:
            logger.info("Task %s was already claimed, terminal, or missing", task_id)
            return
        record = execution.task
        # O1: continue the trace the API request started; a resumed attempt
        # keeps the trace id and is marked resumed.
        trace_scope.enter_context(
            tracing.span(
                "analysis_task",
                # Tracing must never fail a task: every field is optional here.
                traceparent=getattr(record, "trace_context", None),
                attributes={
                    "task_id": getattr(record, "id", None),
                    "execution_id": getattr(execution.attempt, "execution_id", None),
                    "company_id": getattr(record, "company_id", None),
                    "resumed": (getattr(execution.attempt, "retry_number", 0) or 0) > 0,
                    "queue_seconds": _queue_seconds(record),
                },
            )
        )
        # K4: every attempt, including a recovered one, runs on the snapshot
        # the task was created with.
        trace_scope.enter_context(
            task_config_scope(getattr(record, "config_snapshot", None))
        )
        task_id_token = task_id_context.set(record.id)
        attempt_id_token = execution_attempt_id_context.set(execution.attempt.id)
        if record.request_id:
            request_id_token = request_id_context.set(record.request_id)
        # Tasks created before company scope was introduced may still contain
        # direct/scope-exit work.  They receive no tenant GUC, so RLS returns
        # zero document/vector rows rather than accidentally choosing a tenant.
        # Newly created analysis tasks always persist company_id server-side.
        if record.company_id is not None:
            set_tenant_scope(db, record.company_id)
        _sync_assistant_message(
            db,
            record,
            status="running",
            content=None,
        )
        db.commit()

        if _stop_if_cancelled(db, record):
            return

        if bool((record.result_data or {}).get("review_publish_only")):
            _publish_approved_draft(db, record, execution)
            logger.info("Task %s published approved report draft", task_id)
            return

        if (stopped_by := wrap_up_reason(record)) is not None:
            # W4-3 (#341): the user ended the wait.  No node runs again: the same
            # endings as without the wait, also when a crash repeats this.
            finished = (
                finished_workflow_state(
                    db, task_id=record.id, excluding_attempt_id=execution.attempt.id
                )
                if stopped_by == RETRY_BUDGET_INSUFFICIENT
                else None
            )
            if finished is not None:
                _save_workflow_result(
                    db, record, execution, _with_open_suspicions(db, record, finished)
                )
            else:
                _finish_budget_exhausted(db, execution)
            return

        if execution.exhausted is not None:
            _finish_exhausted(
                db, execution, (*execution.exhausted, "task_budget_exhausted")
            )
            return

        document_ids = [
            row.document_id
            for row in db.query(AnalysisTaskDocument)
            .filter(AnalysisTaskDocument.task_id == record.id)
            .all()
        ]
        has_frozen_attachments = (
            db.query(AnalysisTaskInputArtifactVersion)
            .filter(AnalysisTaskInputArtifactVersion.task_id == record.id)
            .first()
            is not None
        )
        attachment_context = build_task_attachment_context(
            db,
            task_id=record.id,
            company_id=record.company_id,
            storage=(
                get_artifact_processing_storage(get_settings())
                if has_frozen_attachments
                else None
            ),
        )
        memory = select_planning_memory(
            db,
            company_id=record.company_id,
            user_id=record.user_id,
            question=record.question,
            reranker=planner_memory_reranker(
                db,
                task_id=record.id,
                execution_id=getattr(execution.attempt, "execution_id", None),
                company_id=record.company_id,
                user_id=record.user_id,
            ),
        )
        context_snapshot = record.context_snapshot or {}
        append_workflow_event(
            db,
            attempt=execution.attempt,
            company_id=record.company_id,
            event_type="context_selected",
            node_name="planner",
            status="succeeded",
            details={
                "conversation": {
                    "snapshot_version": context_snapshot.get("version"),
                    "history_truncated": context_snapshot.get("history_truncated"),
                    "manifest": context_snapshot.get("context_manifest"),
                },
                **memory.manifests,
                "attachments": attachment_context.selection_manifest,
            },
        )
        _record_question_facts(db, record, execution)
        db.commit()
        workflow_kwargs: dict[str, Any] = {
            "conversation_context": record.context_snapshot,
            "planner_memory": memory.planner_memory,
            "attachment_context": attachment_context.planner_payload,
        }
        if memory.core_memory:
            workflow_kwargs["core_memory"] = memory.core_memory
        workflow_kwargs["document_ids"] = document_ids
        workflow_kwargs["tool_runtime"] = ToolRuntime(
            db=db,
            attempt=execution.attempt,
            context=ToolRuntimeContext(
                task_id=record.id,
                company_id=record.company_id,
                allowed_document_ids=frozenset(document_ids),
            ),
            breaker_store=redis_breaker_store(),
        )
        if record.data_source_id is not None and record.schema_snapshot_id is not None:
            source = (
                db.query(BusinessDataSource)
                .filter(BusinessDataSource.id == record.data_source_id)
                .first()
            )
            snapshot = (
                db.query(SchemaSnapshot)
                .filter(SchemaSnapshot.id == record.schema_snapshot_id)
                .first()
            )
            if (
                source is None
                or snapshot is None
                or snapshot.data_source_id != source.id
                or source.company_id != record.company_id
            ):
                raise RuntimeError("Analysis task has an invalid company data context")
            workflow_kwargs["business_data_source"] = source
            workflow_kwargs["schema_catalog"] = snapshot.catalog
            workflow_kwargs["suspected_data"] = open_suspicions(
                db, company_id=source.company_id, data_source_id=source.id
            )
        finished = finished_workflow_state(
            db, task_id=record.id, excluding_attempt_id=execution.attempt.id
        )
        if finished is not None:
            # W1-3a: the graph finished in an earlier attempt and only saving
            # failed; save again without running the model nodes a second time.
            workflow_result = _with_open_suspicions(db, record, finished)
        else:
            with (
                model_call_scope(
                    db,
                    task=record,
                    attempt=execution.attempt,
                    node_name="workflow",
                    prompt_version=get_prompt_registry().prompt_set_version,
                ),
                _maintain_execution_lease(execution),
            ):
                workflow_record = record
                workflow_result = run_analysis(
                    workflow_record.question,
                    workflow_record.user_id,
                    company_id=workflow_record.company_id,
                    stage_callback=lambda stage, node_name=None: _update_stage(
                        db, workflow_record, execution, stage, node_name
                    ),
                    checkpoint_callback=lambda completed_node, next_node, patch: (
                        _checkpoint_workflow_node(
                            db,
                            workflow_record,
                            execution,
                            completed_node,
                            next_node,
                            patch,
                        )
                    ),
                    cancel_check=lambda: _is_cancelled(
                        db, workflow_record, stop_at=stop_at
                    ),
                    resume_next_node=execution.resume_next_node,
                    resume_state=execution.resume_state,
                    **workflow_kwargs,
                )

        terminal_result = workflow_result.get("terminal_result") or {}
        if terminal_result.get("retryable"):
            raise RetryableAnalysisTaskError(
                terminal_result.get("error_code") or "retryable_workflow_failure"
            )

        if _stop_if_cancelled(db, record):
            return

        if workflow_result.get(
            "loop_stop_reason"
        ) == RETRY_BUDGET_INSUFFICIENT and _wait_for_budget(
            db, execution, RETRY_BUDGET_INSUFFICIENT
        ):
            return

        if _publish_after_failed_planning(db, execution, workflow_result):
            logger.warning(
                "Task %s could not plan again; published what it had", task_id
            )
            return

        _save_workflow_result(db, record, execution, workflow_result)
        db.refresh(record)
        logger.info("Task %s completed through LangGraph", task_id)

    except RetryableAnalysisTaskError as exc:
        db.rollback()
        db.expire_all()
        if execution is None:
            return
        exhausted = _retry_exhausted(
            db,
            task_id=task_id,
            retries=self.request.retries,
            max_retries=self.max_retries,
            exc=exc,
        )
        if exhausted is not None:
            if _finish_exhausted(db, execution, exhausted):
                return
            raise

        record = transition_execution(
            db,
            attempt=execution.attempt,
            task_status="retrying",
            stage="retrying",
            attempt_status="retrying",
            error_type=type(exc).__name__,
            error_message="分析服务暂时不可用。",
            recovery_instruction="retry_same_execution_scope",
            next_node=retry_resume_node(db, attempt=execution.attempt),
            retry_error_code=str(exc),
        )
        if record is None:
            return
        record.duration_ms = _duration_ms(db, record)
        _sync_assistant_message(
            db,
            record,
            status="running",
            content=RETRYING_WORKER_MESSAGE,
        )
        db.commit()
        raise self.retry(exc=exc, countdown=_retry_countdown(self.request.retries))
    except ExecutionLeaseLost as exc:
        # N-2: another worker owns the task now; record why and stop quietly.
        db.rollback()
        db.expire_all()
        if execution is not None:
            _record_lease_lost(db, execution.attempt, str(exc))
        return
    except ModelBudgetExceeded as exc:
        db.rollback()
        db.expire_all()
        if execution is None:
            return
        # Only its own budget: adding to that does not lift a monthly cap.
        if exc.layer == "task" and _wait_for_budget(db, execution, exc.code):
            return
        _finish_budget_exhausted(db, execution, exc.code)
        return
    except SoftTimeLimitExceeded:
        # Before `except Exception`: Celery's soft limit subclasses Exception.
        db.rollback()
        db.expire_all()
        if execution is None:
            return
        max_wall = get_settings().analysis_task_max_wall_seconds
        _finish_exhausted(
            db,
            execution,
            (
                "TaskDeadlineExceeded",
                f"分析任务单次执行超过总时限（{max_wall} 秒），已停止。",
                "task_budget_exhausted",
            ),
        )
        return
    except Exception as exc:
        if _is_retryable_exception(exc):
            db.rollback()
            db.expire_all()
            if execution is None:
                return
            retry_error = RetryableAnalysisTaskError(str(exc))
            exhausted = _retry_exhausted(
                db,
                task_id=task_id,
                retries=self.request.retries,
                max_retries=self.max_retries,
                exc=exc,
            )
            # W0-6: a spent retry budget is a stop reason too; it must not fall
            # through to the generic "failed without retry" path below.
            if exhausted is not None:
                outage = isinstance(exc, RetryableModelError)
                if _finish_exhausted(
                    db,
                    execution,
                    exhausted,
                    kept_reason="model_service_unavailable" if outage else None,
                ):
                    logger.warning(
                        "Task %s published what it had", task_id, exc_info=True
                    )
                return
            if exhausted is None:
                record = transition_execution(
                    db,
                    attempt=execution.attempt,
                    task_status="retrying",
                    stage="retrying",
                    attempt_status="retrying",
                    error_type=type(exc).__name__,
                    error_message="分析服务暂时不可用。",
                    recovery_instruction="retry_same_execution_scope",
                    next_node=retry_resume_node(db, attempt=execution.attempt),
                    retry_error_code=type(exc).__name__,
                )
                if record is None:
                    return
                record.duration_ms = _duration_ms(db, record)
                _sync_assistant_message(
                    db,
                    record,
                    status="running",
                    content=RETRYING_WORKER_MESSAGE,
                )
                db.commit()
                raise self.retry(
                    exc=retry_error, countdown=_retry_countdown(self.request.retries)
                )

        db.rollback()
        db.expire_all()
        if execution is None:
            return
        if isinstance(exc, PermanentModelError) and _publish_kept_result(
            db, execution, "model_service_unavailable"
        ):
            logger.warning("Task %s published what it had", task_id, exc_info=True)
            return
        logger.exception("Task %s failed without retry", task_id)
        current_task = db.get(AnalysisTask, execution.attempt.task_id)
        explanation, lease_lost = _explain_for_wrap_up(
            db,
            task=current_task,
            attempt=execution.attempt,
            status="failed",
            error_type=type(exc).__name__,
            result_data=current_task.result_data if current_task is not None else None,
        )
        if lease_lost:
            return

        record = transition_execution(
            db,
            attempt=execution.attempt,
            task_status="failed",
            stage="completed",
            attempt_status="failed",
            error_type=type(exc).__name__,
            error_message="分析任务执行失败。",
            recovery_instruction="terminal_failure",
            next_node=None,
        )
        if record is None:
            logger.info("Task %s was cancelled while handling an error", task_id)
            return
        if explanation is not None:
            record.result_data = {
                **(record.result_data or {}),
                "unfinished_explanation": explanation,
            }

        keep_extracted_state(db, task=record)
        record.duration_ms = _duration_ms(db, record)
        _sync_assistant_message(
            db,
            record,
            status="failed",
            content=GENERIC_WORKER_FAILURE_MESSAGE,
        )
        db.commit()
        raise
    finally:
        trace_scope.close()
        if request_id_token is not None:
            request_id_context.reset(request_id_token)
        if attempt_id_token is not None:
            execution_attempt_id_context.reset(attempt_id_token)
        if task_id_token is not None:
            task_id_context.reset(task_id_token)
        db.close()
