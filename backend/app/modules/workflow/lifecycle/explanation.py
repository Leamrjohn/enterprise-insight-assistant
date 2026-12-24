"""W4-4 (decision 38): what an unfinished task tells the person who asked it.

Five parts: what was wanted, what was done, what was met, why it stopped, what to
do next.  Every sentence is written here and picked by a registered code; the only
free text is the asker's own question.  Never add an error message, a document or
table name, a count or anything a source returned: the explanation is shown without
the checks a report passes.  A denied source reads like one that failed, so nobody
learns that something exists which they may not see.
"""

from collections.abc import Mapping
from logging import getLogger
from typing import TYPE_CHECKING, Any

from app.core.settings import get_settings
from app.modules.analysis.planner.planning import CONTEXT_TOO_LONG_TEXT
from app.modules.workflow.lifecycle.checkpoint import WorkflowCheckpoint
from app.modules.workflow.lifecycle.coverage import ROUTE_SOURCES
from app.modules.workflow.lifecycle.execution_attempt import TaskExecutionAttempt
from app.modules.workflow.orchestration.failure_kinds import failure_kind
from sqlalchemy.orm import Session, object_session

if TYPE_CHECKING:
    from app.modules.workflow.models import AnalysisTask

logger = getLogger(__name__)

UNFINISHED_STATUSES = frozenset({"incomplete", "failed", "cancelled"})
MAX_QUESTION_CHARS = 200

_SOURCES = {"data": ("经营数据", "查询"), "knowledge": ("公司资料", "检索")}

_LATER = "请稍后重新提问；多次出现时请联系管理员。"
_NARROWER = "把问题拆小，或缩小时间范围、指标和对象后重新提问。"
_MORE_EVIDENCE = "补充相关数据或资料，或换一种问法后重新提问。"

_NOT_ENOUGH = ("查到的依据不足以支持结论，系统不猜测答案，所以停止。", _MORE_EVIDENCE)
_NO_ATTEMPTS = ("尝试次数已达上限，所以停止。", _LATER)
_OUT_OF_TIME = ("本次分析超过了总时限，所以停止。", _NARROWER)
_INTERRUPTED = ("同一个步骤两次意外中断，所以停止重试。", _LATER)
_SERVICE_DOWN = ("分析服务暂时不可用，重试后仍未恢复，所以停止。", _LATER)
_UNEXPECTED = ("系统运行出错，已停止。", _LATER)

# Why a task stopped, by publication reason code or error type, and the advice.
STOPS: dict[str, tuple[str, str]] = {
    "cancelled": ("本次分析被取消。", "仍需要结果时，请重新提问。"),
    "human_review_rejected": (
        "审核人驳回了报告，所以没有发布。",
        "请查看驳回理由，调整后重新提问。",
    ),
    "deterministic_validation_failed": (
        "报告没有通过发布前的核对，为避免给出错误结论，没有发布。",
        "换一种更具体的问法重新提问；多次出现时请联系管理员。",
    ),
    "insufficient_evidence_empty_report": _NOT_ENOUGH,
    "insufficient_evidence_without_report": _NOT_ENOUGH,
    "workflow_failed": ("没有得到可以发布的结果，所以停止。", _MORE_EVIDENCE),
    # Read from the journal: publication says workflow_failed for both.
    "planning_too_long": (
        "问题或对话太长，一次分析放不下，所以停止。",
        "请缩小问题范围后重新提问。",
    ),
    "planning_failed": ("没能定下查询计划，所以停止。", _LATER),
    "unregistered_terminal_outcome": _UNEXPECTED,
    "retry_budget_insufficient": (
        "剩余的模型用量不够再完整试一轮，所以停止。",
        _NARROWER,
    ),
    "external_retry_budget_exhausted": (
        "重试次数已用完，仍没有得到可以发布的结果，所以停止。",
        _MORE_EVIDENCE,
    ),
    "repeated_failure": (
        "重试后遇到了同样的问题，再试也不会有新结果，所以停止。",
        _MORE_EVIDENCE,
    ),
    "model_budget_exhausted": ("本次分析的模型用量已用完，所以停止。", _NARROWER),
    "task_deadline_exceeded": _OUT_OF_TIME,
    "TaskDeadlineExceeded": _OUT_OF_TIME,
    "task_attempts_exhausted": _NO_ATTEMPTS,
    "TaskAttemptsExhausted": _NO_ATTEMPTS,
    "step_interrupted_twice": _INTERRUPTED,
    "StepInterruptedTwice": _INTERRUPTED,
    "DeliveryExhausted": _SERVICE_DOWN,
    "model_service_unavailable": _SERVICE_DOWN,
    "RetryableAnalysisTaskError": _SERVICE_DOWN,
    "RetryableModelError": _SERVICE_DOWN,
}
# Nothing may be said about what the sources held: a reviewer or the final check
# refused it.
_WITHHELD = {
    "human_review_rejected": "报告没有通过人工审核，内容不展示。",
    "deterministic_validation_failed": "整理出的内容没有通过核对，不展示。",
}


def explain_unfinished(
    *, question: str, reason: str | None, journal: Mapping[str, Any]
) -> dict[str, Any]:
    """The five parts; ``journal`` is what ``_journal`` read, possibly empty."""
    history = [s for s in journal.get("loop_history") or [] if isinstance(s, dict)]
    if reason != "human_review_rejected" and (
        journal.get("review_outcome") == "validation_failed"
        or any(step.get("reason") == "validation_failure" for step in history)
    ):
        withheld: str | None = _WITHHELD["deterministic_validation_failed"]
    else:
        withheld = _WITHHELD.get(reason or "")

    route = journal.get("route")
    done, met = [], []
    if route or history:
        done.append("理解问题，定下查询计划。")
    for source, (name, verb) in _SOURCES.items():
        status, code = _last_result(source, journal, history)
        if status is not None:
            done.append(f"尝试{verb}{name}。")
            met.append(_met(name, verb, status, code))
        elif source in ROUTE_SOURCES.get(route or "", ()):
            met.append(f"{verb}{name}这一步没有完成。")
    if withheld or journal.get("review_outcome"):
        done.append("核对查到的内容。")
    if reason == "workflow_failed" and not route:
        if journal.get("planning_too_long"):
            reason = "planning_too_long"
        elif journal.get("planning_failed") and not met:
            reason = "planning_failed"

    asked = " ".join(question.split())
    if len(asked) > MAX_QUESTION_CHARS:
        asked = asked[:MAX_QUESTION_CHARS] + "…"
    stopped, advice = STOPS.get(reason or "", _UNEXPECTED)
    return {
        "wanted": f"回答你的问题：{asked}",
        "done": done or ["没有留下已完成步骤的记录。"],
        "met": [withheld] if withheld else met or ["没有留下可以说明的查询结果。"],
        "stopped": stopped,
        "advice": advice,
    }


def _last_result(
    source: str, journal: Mapping[str, Any], history: list[dict]
) -> tuple[str | None, str | None]:
    """A source's status and code.  A retry or a new plan clears the result; the
    history still knows the source was read."""
    status = journal.get(f"{source}_status")
    if status not in (None, "not_run"):
        return status, journal.get(f"{source}_code")
    for step in reversed(history):
        if step.get(f"{source}_status") not in (None, "not_run"):
            return step[f"{source}_status"], None
    return None, None


def _met(name: str, verb: str, status: str, code: str | None) -> str:
    # Only a failure needs its code: what was found may carry one too.  "Confirmed
    # none" is an answer nobody reviewed, so it reads as "not enough" like the rest.
    kind = (failure_kind(code) or status) if status == "failed" else status
    if kind == "insufficient_evidence":
        return f"{name}没有提供足够回答这个问题的依据。"
    if kind == "timeout":
        return f"{verb}{name}超时。"
    if kind == "ready":
        return f"{name}查到了内容，但没有形成可以发布的结论。"
    return f"{name}这次没有取到可用的结果。"


def _journal(db: Session, *, task_id: int) -> dict[str, Any]:
    """Codes and statuses of the newest saved graph state.  Only these fields leave
    the database, so nothing a source returned can reach the text."""
    state = WorkflowCheckpoint.state_patch["workflow_state"]
    row = (
        db.query(
            state["plan"]["route"].astext.label("route"),
            state["data_result"]["status"].astext.label("data_status"),
            state["data_result"]["error_code"].astext.label("data_code"),
            state["knowledge_result"]["status"].astext.label("knowledge_status"),
            state["knowledge_result"]["error_code"].astext.label("knowledge_code"),
            state["review_result"]["review_outcome"].astext.label("review_outcome"),
            (state["planner_failure"]["answer"].astext == CONTEXT_TOO_LONG_TEXT).label(
                "planning_too_long"
            ),
            state["planner_failure"]["code"]
            .astext.is_not(None)
            .label("planning_failed"),
            state["loop_history"].label("loop_history"),
        )
        .join(
            TaskExecutionAttempt,
            WorkflowCheckpoint.execution_attempt_id == TaskExecutionAttempt.id,
        )
        .filter(TaskExecutionAttempt.task_id == task_id, state.is_not(None))
        .order_by(WorkflowCheckpoint.id.desc())
        .first()
    )
    return dict(row._mapping) if row is not None else {}


def stop_reason(task: "AnalysisTask") -> str | None:
    """Why the task ended.  A cancelled task keeps the error of the retry it was
    waiting for, so its status speaks first."""
    if task.status == "cancelled":
        return "cancelled"
    result = task.result_data or {}
    codes = (
        task.error_type,
        (result.get("publication") or {}).get("reason_code"),
        (result.get("answer_result") or {}).get("reason_code"),
    )
    return next((code for code in codes if code in STOPS), None)


def explain_task(task: "AnalysisTask") -> dict[str, Any] | None:
    """The explanation of a task that ended without finishing, else None.

    Made when the task is read, not when it ends: tasks end in many places, some
    without a Worker.  It is an extra, so a failure here never costs the task view.
    """
    if (
        not get_settings().unfinished_explanation_enabled
        or task.status not in UNFINISHED_STATUSES
    ):
        return None
    db = object_session(task)
    if db is None:
        return None
    try:
        # A failed query must not abort the caller's transaction.
        with db.begin_nested():
            journal = _journal(db, task_id=task.id)
        return explain_unfinished(
            question=task.question, reason=stop_reason(task), journal=journal
        )
    except Exception:
        logger.exception("Task %s could not be explained", task.id)
        return None
