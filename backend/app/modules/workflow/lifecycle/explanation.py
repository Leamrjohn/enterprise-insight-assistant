"""W4-4 (decision 38, #325): what an unfinished task tells the person who asked it.

Five parts: what was wanted, what was done, what was met, why it stopped, what to
do next.  ``done``, ``met`` and ``stopped`` always come from registered status and
reason codes in the journal.  When the feature switch is on and the task ends in a
Worker with explanation allowance and wall time remaining, the model rewrites
``wanted`` from the asker's own question and picks ``advice`` by key from code's
candidate table; on timeout, model error, invalid output or exhausted budget it
falls back to the code template.  Never add an error message, a document or table
name, a count or anything a source returned: the explanation is shown without the
checks a report passes.  A denied source reads like one that failed, so nobody
learns that something exists which they may not see.
"""

import inspect
import json
import re
from collections.abc import Mapping
from contextlib import suppress
from logging import getLogger
from typing import TYPE_CHECKING, Any

from app.core.config.snapshot import runtime_settings
from app.core.exceptions import PermanentModelError, RetryableModelError
from app.core.gateway.base import ModelGateway
from app.core.gateway.factory import get_model_gateway
from app.core.gateway.local import LocalModelGateway
from app.core.settings import get_settings
from app.db.errors import is_transient_database_error
from app.modules.analysis.planner.planning import CONTEXT_TOO_LONG_TEXT
from app.modules.runtime.context.engine import build_context
from app.modules.runtime.context.policies.unfinished_explanation import (
    UNFINISHED_EXPLANATION,
)
from app.modules.runtime.model_governance import (
    ExecutionLeaseLost,
    ModelBudgetExceeded,
    ModelCallCancelled,
    model_call_scope,
    model_context_scope,
    segment_after_attempt,
)
from app.modules.runtime.prompts import get_prompt_registry, inside_tag
from app.modules.workflow.lifecycle.checkpoint import WorkflowCheckpoint
from app.modules.workflow.lifecycle.coverage import ROUTE_SOURCES
from app.modules.workflow.lifecycle.execution import execution_wall_seconds
from app.modules.workflow.lifecycle.execution_attempt import TaskExecutionAttempt
from app.modules.workflow.orchestration.failure_kinds import failure_kind
from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy.orm import Session, object_session

if TYPE_CHECKING:
    from app.modules.workflow.models import AnalysisTask

logger = getLogger(__name__)

UNFINISHED_STATUSES = frozenset({"incomplete", "failed", "cancelled"})
MAX_QUESTION_CHARS = 200
MAX_WANTED_CHARS = 120
EXPLANATION_MAX_TIMEOUT_SECONDS = 20
MIN_EXPLANATION_TIMEOUT_SECONDS = 4
EXPLANATION_WALL_MARGIN_SECONDS = 5
_DEADLINE_REASONS = frozenset({"task_deadline_exceeded", "TaskDeadlineExceeded"})
_SKIP_MODEL_REASONS = _DEADLINE_REASONS | {
    "model_service_unavailable",
    "RetryableAnalysisTaskError",
    "RetryableModelError",
    "PermanentModelError",
    "DeliveryExhausted",
}
_EXPLANATION_KEYS = frozenset({"wanted", "done", "met", "stopped", "advice"})
_THOUSANDS_COMMA_RE = re.compile(r"(?<=\d),(?=\d{3}(?!\d))")
_NUMBER_TOKEN_RE = re.compile(r"\d+(?:\.\d+)?")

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
    # Without a kept answer publication says workflow_failed for both: read from
    # the journal then.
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
    "member_monthly_budget_exhausted": (
        "你本月的模型额度不够继续分析，所以停止。",
        "请联系公司所有者调整额度，或等下个月再提问。",
    ),
    "company_monthly_budget_exhausted": (
        "公司本月的模型额度不够继续分析，所以停止。",
        "请联系公司所有者，或等下个月再提问。",
    ),
    # Whose is not said: a company does not see the platform's usage.
    "monthly_budget_exhausted": (
        "本月的模型额度不够继续分析，所以停止。",
        "请联系管理员，或等下个月再提问。",
    ),
    "budget_approval_rejected": ("追加预算的申请没有获批，所以停止。", _NARROWER),
    "budget_approval_expired": (
        "追加预算的申请到期没有人处理，所以停止。",
        "请联系公司管理员后重新提问，或缩小问题范围。",
    ),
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

_MORE_EVIDENCE_CANDIDATES = {
    "data_only": "可以先只问具体时间、区域或对象的经营数据指标，暂不追问原因或制度依据。",
    "check_scope": "请确认问题中的时间范围、区域或业务对象在当前经营数据与公司资料覆盖范围内后重新提问。",
    "specific_terms": "换用更明确的指标名称、时间区间或资料主题后重新提问。",
}
_NARROWER_CANDIDATES = {
    "single_scope": "先只看单个时间段或单一区域的核心指标，拿到结果后再逐步追问对比。",
    "split_steps": "把数据统计和原因分析拆成两次提问，先查数据再结合结果追问原因。",
}
_REASON_CANDIDATES: dict[str, dict[str, str]] = {
    "deterministic_validation_failed": {
        "single_metric": "先只询问单一指标和明确时间段的数据；多次出现时请联系管理员。",
    },
    "planning_too_long": {
        "fresh_conversation": "请精简问题描述，或新开一个会话只保留当前问题后重新提问。",
    },
    "planning_failed": {
        "direct_question": "请用一句直接的话写清要查询的时间、对象和指标后重新提问；多次出现时请联系管理员。",
    },
}


def _truncate_question(question: str) -> str:
    asked = " ".join(question.split())
    if len(asked) > MAX_QUESTION_CHARS:
        return asked[:MAX_QUESTION_CHARS] + "…"
    return asked


def _template_and_reason(
    *, question: str, reason: str | None, journal: Mapping[str, Any]
) -> tuple[dict[str, Any], str | None]:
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

    asked = _truncate_question(question)
    stopped, advice = STOPS.get(reason or "", _UNEXPECTED)
    return (
        {
            "wanted": f"回答你的问题：{asked}",
            "done": done or ["没有留下已完成步骤的记录。"],
            "met": [withheld] if withheld else met or ["没有留下可以说明的查询结果。"],
            "stopped": stopped,
            "advice": advice,
        },
        reason,
    )


def explain_unfinished(
    *, question: str, reason: str | None, journal: Mapping[str, Any]
) -> dict[str, Any]:
    """The five parts; ``journal`` is what ``_journal`` read, possibly empty."""
    note, _ = _template_and_reason(question=question, reason=reason, journal=journal)
    return note


def advice_candidates(reason: str | None) -> dict[str, str]:
    """Code-owned candidate advice options for ``reason``; ``default`` is first."""
    _, default_advice = STOPS.get(reason or "", _UNEXPECTED)
    candidates = {"default": default_advice}
    if reason in _REASON_CANDIDATES:
        candidates.update(_REASON_CANDIDATES[reason])
    elif default_advice == _MORE_EVIDENCE:
        candidates.update(_MORE_EVIDENCE_CANDIDATES)
    elif default_advice == _NARROWER:
        candidates.update(_NARROWER_CANDIDATES)
    return candidates


def render_explanation_prompt(payload: Mapping[str, Any]) -> str:
    """Render the XML-tagged user prompt from policy-whitelisted fields only."""

    def block(tag: str, value: Any) -> str:
        text = (
            value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        )
        return f"<{tag}>{inside_tag(tag, text)}</{tag}>"

    return "\n".join(
        [
            block("question", payload["question"]),
            block("progress", payload["progress"]),
            block("advice_candidates", payload["advice_candidates"]),
        ]
    )


def _normalized_numbers(text: str) -> set[str]:
    cleaned = _THOUSANDS_COMMA_RE.sub("", text)
    tokens: set[str] = set()
    for raw in _NUMBER_TOKEN_RE.findall(cleaned):
        if "." in raw:
            whole, frac = raw.split(".", 1)
            frac = frac.rstrip("0")
            norm_whole = whole.lstrip("0") or "0"
            tokens.add(f"{norm_whole}.{frac}" if frac else norm_whole)
        else:
            tokens.add(raw.lstrip("0") or "0")
    return tokens


def parse_explanation_output(
    raw: str,
    *,
    base: Mapping[str, Any],
    candidates: Mapping[str, str],
    question: str | None = None,
) -> dict[str, Any] | None:
    """Merge validated model ``wanted`` and candidate ``advice`` into ``base``."""
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    raw_wanted = data.get("wanted")
    advice_key = data.get("advice")
    if not isinstance(raw_wanted, str) or not isinstance(advice_key, str):
        return None
    wanted = " ".join(raw_wanted.split())
    if not wanted or len(wanted) > MAX_WANTED_CHARS or advice_key not in candidates:
        return None
    if question is not None and not (
        _normalized_numbers(wanted) <= _normalized_numbers(question)
    ):
        return None
    return {
        "wanted": wanted,
        "done": list(base["done"]),
        "met": list(base["met"]),
        "stopped": base["stopped"],
        "advice": candidates[advice_key],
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


def resolve_stop_reason(
    *,
    status: str,
    error_type: str | None = None,
    result_data: Mapping[str, Any] | None = None,
) -> str | None:
    """Why a task with ``status`` ended, from registered stop codes only."""
    if status == "cancelled":
        return "cancelled"
    result = result_data or {}
    codes = (
        error_type,
        (result.get("publication") or {}).get("reason_code"),
        (result.get("answer_result") or {}).get("reason_code"),
    )
    return next((code for code in codes if code in STOPS), None)


def stop_reason(task: "AnalysisTask") -> str | None:
    """Why the task ended.  A cancelled task keeps the error of the retry it was
    waiting for, so its status speaks first."""
    return resolve_stop_reason(
        status=task.status,
        error_type=task.error_type,
        result_data=task.result_data,
    )


def _supports_kwarg(method: object, name: str) -> bool:
    if not callable(method):
        return False
    try:
        return name in inspect.signature(method).parameters
    except (TypeError, ValueError):
        return False


def _ask_explanation_gateway(
    gateway: ModelGateway,
    *,
    prompt: str,
    system_prompt: str,
    timeout_seconds: int,
) -> str:
    kwargs: dict[str, Any] = {
        "system_prompt": system_prompt,
        "json_mode": True,
    }
    if _supports_kwarg(gateway.chat, "timeout_override"):
        kwargs["timeout_override"] = timeout_seconds
    if _supports_kwarg(gateway.chat, "fallback_on_timeout"):
        kwargs["fallback_on_timeout"] = True
    if _supports_kwarg(gateway.chat, "max_retries"):
        kwargs["max_retries"] = 0
    return gateway.chat(prompt, **kwargs)


def build_task_unfinished_explanation(
    db: Session,
    *,
    task: "AnalysisTask",
    attempt: TaskExecutionAttempt,
    status: str,
    error_type: str | None = None,
    result_data: Mapping[str, Any] | None = None,
    remaining_wall_seconds: float | None = None,
    gateway: ModelGateway | None = None,
) -> dict[str, Any] | None:
    """Build the five-part explanation while the Worker wraps up an unfinished task.

    Returns ``None`` when the switch is off or the task was cancelled; returns the
    code template whenever the task timed out, lacks explanation allowance, or the
    model call fails or returns invalid output.
    """
    if (
        not runtime_settings().unfinished_explanation_enabled
        or status not in UNFINISHED_STATUSES
        or status == "cancelled"
    ):
        return None
    reason = resolve_stop_reason(
        status=status, error_type=error_type, result_data=result_data
    )
    journal: dict[str, Any] = {}
    if hasattr(db, "query"):
        try:
            with db.begin_nested():
                journal = _journal(db, task_id=task.id)
        except SoftTimeLimitExceeded:
            with suppress(Exception):
                db.rollback()
            return explain_unfinished(question=task.question, reason=reason, journal={})
        except Exception as exc:
            if is_transient_database_error(exc):
                raise
            logger.exception("Task %s journal could not be read", task.id)
            return None

    base, effective_reason = _template_and_reason(
        question=task.question, reason=reason, journal=journal
    )
    budget = getattr(task, "model_budget_snapshot", None) or {}
    if "unfinished_explanation_max_calls" not in budget or bool(
        {reason, effective_reason, error_type} & _SKIP_MODEL_REASONS
    ):
        return base

    settings = get_settings()
    if remaining_wall_seconds is None:
        try:
            spent = (
                execution_wall_seconds(
                    db, task_id=task.id, after_attempt_id=segment_after_attempt(budget)
                )
                if hasattr(db, "query")
                else 0.0
            )
        except SoftTimeLimitExceeded:
            with suppress(Exception):
                db.rollback()
            return base
        remaining_wall_seconds = settings.analysis_task_max_wall_seconds - spent
    timeout_seconds = min(
        EXPLANATION_MAX_TIMEOUT_SECONDS,
        int(remaining_wall_seconds - EXPLANATION_WALL_MARGIN_SECONDS),
    )
    if timeout_seconds < MIN_EXPLANATION_TIMEOUT_SECONDS:
        return base

    candidates = advice_candidates(effective_reason)
    registry = get_prompt_registry()
    system_prompt = registry.text("workflow.unfinished_explanation")
    build = build_context(
        UNFINISHED_EXPLANATION,
        {
            "system": system_prompt,
            "question": _truncate_question(task.question),
            "progress": {
                "done": base["done"],
                "met": base["met"],
                "stopped": base["stopped"],
            },
            "advice_candidates": candidates,
        },
    )
    if not build.fits:
        return base

    try:
        resolved_gateway = gateway if gateway is not None else get_model_gateway()
        if isinstance(resolved_gateway, LocalModelGateway):
            return base
        with (
            model_call_scope(
                db,
                task=task,
                attempt=attempt,
                node_name=UNFINISHED_EXPLANATION.node,
                prompt_version=registry.prompt_set_version,
            ),
            model_context_scope(build.manifest),
        ):
            raw = _ask_explanation_gateway(
                resolved_gateway,
                prompt=render_explanation_prompt(build.payload),
                system_prompt=system_prompt,
                timeout_seconds=timeout_seconds,
            )
    except SoftTimeLimitExceeded:
        with suppress(Exception):
            db.rollback()
        logger.info(
            "Task %s unfinished explanation hit soft time limit; using template",
            task.id,
        )
        return base
    except ExecutionLeaseLost:
        raise
    except (
        RetryableModelError,
        PermanentModelError,
        ModelBudgetExceeded,
        ModelCallCancelled,
        ValueError,
    ) as exc:
        logger.info(
            "Task %s unfinished explanation fell back to template: %s",
            task.id,
            type(exc).__name__,
        )
        return base
    except Exception as exc:
        if is_transient_database_error(exc):
            raise
        logger.exception(
            "Task %s unfinished explanation failed unexpectedly; using template",
            task.id,
        )
        return base

    refined = parse_explanation_output(
        raw, base=base, candidates=candidates, question=task.question
    )
    return refined if refined is not None else base


def _valid_saved_explanation(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict) or set(value) != _EXPLANATION_KEYS:
        return None
    for key in ("wanted", "stopped", "advice"):
        if not isinstance(value[key], str) or not value[key].strip():
            return None
    for key in ("done", "met"):
        items = value[key]
        if (
            not isinstance(items, list)
            or not items
            or not all(isinstance(item, str) and item.strip() for item in items)
        ):
            return None
    return value


def explain_task(task: "AnalysisTask") -> dict[str, Any] | None:
    """The explanation of a task that ended without finishing, else None.

    Uses the explanation saved at Worker wrap-up when valid; falls back to the
    code template for tasks that ended without a Worker, timed out, cancelled, or
    predated the switch.  A failure here never costs the task view.
    """
    if (
        not get_settings().unfinished_explanation_enabled
        or task.status not in UNFINISHED_STATUSES
    ):
        return None
    if task.status != "cancelled" and isinstance(task.result_data, dict):
        saved = _valid_saved_explanation(task.result_data.get("unfinished_explanation"))
        if saved is not None:
            return saved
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
