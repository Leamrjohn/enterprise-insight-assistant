"""Transactional orchestration for conversation APIs."""

import math
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from app.core.config.snapshot import runtime_settings
from app.core.settings import get_settings
from app.core.tokenizer import count_tokens
from app.db.clock import database_now
from app.db.session import set_tenant_scope
from app.modules.analysis.planner.planning import (
    CONTEXT_TOO_LONG_TEXT,
    PlannerInputs,
    build_planning_system_prompt,
    planner_context,
)
from app.modules.conversations.idempotency import (
    ConversationMessageIdempotencyConflictError,
    acquire_idempotency_lock,
    build_conversation_message_fingerprint,
    is_idempotency_constraint_error,
    normalize_idempotency_key,
)
from app.modules.conversations.models import (
    Conversation,
    ConversationMessage,
    ConversationMessageIdempotencyRecord,
)
from app.modules.conversations.repository import (
    create_conversation,
    create_message,
    get_assistant_message_by_task_id,
    get_conversation_by_id,
    get_conversations,
    get_first_user_message,
    get_message_by_id,
    get_message_idempotency_record,
    get_messages,
    get_older_user_messages,
    get_recent_context_messages,
    touch_conversation,
)
from app.modules.conversations.review_hold import held_in_conversation, without_held
from app.modules.conversations.state import (
    DEPTH_SNAPSHOT_KEY,
    STATE_SNAPSHOT_KEY,
    freeze_state,
    refreeze_for_retry,
)
from app.modules.conversations.state_update import (
    STANDING_CONSTRAINT,
    still_standing,
    without_clock,
)
from app.modules.conversations.summary import (
    SUMMARY_SNAPSHOT_KEY,
    LoadedSummary,
    complete_through,
    load_summary,
)
from app.modules.conversations.summary_update import planner_summary
from app.modules.documents.models import Documents
from app.modules.documents.repository import (
    allowed_min_view_roles,
    visible_document_ids,
)
from app.modules.input_artifacts.repository import (
    get_ready_owned_input_artifact_versions,
)
from app.modules.organizations.access import CurrentCompanyContext
from app.modules.organizations.repository import (
    get_data_source,
    get_snapshot,
)
from app.modules.runtime.context.compressors import (
    ASSISTANT_REPLY_CHARS,
    HISTORY_RECENT_MESSAGES,
)
from app.modules.runtime.context.engine import ContextBudgetExceeded
from app.modules.runtime.context.engine import count_tokens as count_payload_tokens
from app.modules.runtime.context.policies.planner import PLANNER
from app.modules.workflow.delivery.outbox import create_analysis_task_event
from app.modules.workflow.models import AnalysisTask
from app.modules.workflow.repository import (
    BudgetApproval,
    cancel_task,
    close_answered_questions,
    create_task,
    extend_task_budget,
    get_task_by_id,
    get_task_document_ids,
    get_task_input_artifact_version_ids,
    lock_for_cancel,
    wrap_up_task,
)
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session


@dataclass(frozen=True)
class ConversationTaskBundle:
    task: AnalysisTask
    outbox_event_id: int
    user_message: ConversationMessage
    assistant_message: ConversationMessage
    excluded_documents: list[dict] = field(default_factory=list)
    replayed: bool = False


@dataclass(frozen=True)
class ConversationTaskRetryBundle:
    task: AnalysisTask
    outbox_event_id: int
    assistant_message: ConversationMessage


class ConversationDocumentScopeError(ValueError):
    """A requested document is not readable in the current company role."""


class ConversationInputArtifactScopeError(ValueError):
    """An attachment is unavailable, not ready, or not owned by the actor."""


class DataSourceNotReadyError(ValueError):
    """A conversation cannot run without an activated schema snapshot."""


def create_conversation_service(
    db: Session,
    *,
    context: CurrentCompanyContext,
    title: str | None,
    data_source_id: int | None = None,
) -> Conversation:
    source = (
        get_data_source(
            db, data_source_id=data_source_id, company_id=context.company.id
        )
        if data_source_id is not None
        else None
    )
    if source is None:
        raise ValueError("data source not found")
    if source.status != "ready" or source.active_schema_snapshot_id is None:
        raise DataSourceNotReadyError("该数据源尚未准备好，无法创建会话")
    try:
        conversation = create_conversation(
            db,
            user_id=context.user.id,
            title=title,
            company_id=context.company.id,
            data_source_id=data_source_id,
        )
        db.commit()
        db.refresh(conversation)
        return conversation
    except Exception:
        db.rollback()
        raise


def get_conversation_service(
    db: Session,
    *,
    conversation_id: int,
    context: CurrentCompanyContext,
) -> Conversation | None:
    return get_conversation_by_id(
        db,
        conversation_id=conversation_id,
        user_id=context.user.id,
        company_id=context.company.id,
    )


def get_conversations_service(
    db: Session, *, context: CurrentCompanyContext
) -> list[Conversation]:
    return get_conversations(db, user_id=context.user.id, company_id=context.company.id)


def get_conversation_messages_service(
    db: Session,
    *,
    conversation_id: int,
    context: CurrentCompanyContext,
) -> list[ConversationMessage] | None:
    conversation = get_conversation_service(
        db,
        conversation_id=conversation_id,
        context=context,
    )
    if conversation is None:
        return None
    return get_messages(db, conversation_id=conversation.id)


def get_conversation_task_service(
    db: Session,
    *,
    conversation_id: int,
    task_id: int,
    context: CurrentCompanyContext,
) -> AnalysisTask | None:
    """Return a task only through its owning current-company conversation."""
    conversation = get_conversation_service(
        db,
        conversation_id=conversation_id,
        context=context,
    )
    if conversation is None:
        return None
    task = get_task_by_id(db, task_id=task_id, user_id=context.user.id)
    if task is None or task.company_id != context.company.id:
        return None
    return task if task.conversation_id == conversation.id else None


MAX_CONTEXT_MESSAGES = 8
_FIRST_QUESTION_REFERENCE = re.compile(
    r"(?:最开始|一开始|最初|最早|开头|第一[次轮条个句])[^，。？！,?!]{0,3}(?:问|说|提到|聊)"
)


def _without_retired(
    db: Session,
    *,
    context: CurrentCompanyContext,
    selected: list[int],
    allowed_ids: set[int],
) -> tuple[list[int], list[dict]]:
    """N-4 (option A): a page that loaded the list before a document was
    retired still asks; that document is left out and named.

    Only a document of this company that the user's role may see and that is
    merely retired is left out this way.  Any other id (another company's,
    missing, above the role) refuses the question as before and names nothing.
    """
    unknown = set(selected) - allowed_ids
    retired = (
        db.query(Documents)
        .filter(
            Documents.id.in_(sorted(unknown)),
            Documents.company_id == context.company.id,
            Documents.min_view_role.in_(allowed_min_view_roles(context.role)),
            Documents.retired_at.is_not(None),
        )
        .order_by(Documents.id)
        .all()
    )
    if {document.id for document in retired} != unknown:
        raise ConversationDocumentScopeError("所选文档不存在或当前用户无权检索")
    kept = [document_id for document_id in selected if document_id in allowed_ids]
    if not kept:
        names = "、".join(document.name for document in retired)
        raise ConversationDocumentScopeError(f"所选资料都已停用：{names}。请重新勾选。")
    return kept, [{"id": d.id, "name": d.name} for d in retired]


def _as_utc(value: datetime) -> datetime:
    return (
        value.replace(tzinfo=timezone.utc)
        if value.tzinfo is None
        else value.astimezone(timezone.utc)
    )


def _replay_bundle_from_record(
    db: Session,
    *,
    context: CurrentCompanyContext,
    record: ConversationMessageIdempotencyRecord,
    fingerprint: str,
) -> ConversationTaskBundle:
    if record.request_fingerprint != fingerprint:
        raise ConversationMessageIdempotencyConflictError(
            "幂等键已被不同消息内容使用。"
        )
    task = get_task_by_id(db, task_id=record.task_id, user_id=context.user.id)
    user_message = get_message_by_id(
        db, message_id=record.user_message_id, conversation_id=record.conversation_id
    )
    assistant_message = get_message_by_id(
        db,
        message_id=record.assistant_message_id,
        conversation_id=record.conversation_id,
    )
    if (
        task is None
        or task.company_id != context.company.id
        or user_message is None
        or assistant_message is None
    ):
        raise RuntimeError("idempotency record references missing task or message")
    return ConversationTaskBundle(
        task=task,
        outbox_event_id=0,
        user_message=user_message,
        assistant_message=assistant_message,
        excluded_documents=list(record.excluded_documents or []),
        replayed=True,
    )


def _upsert_message_idempotency_record(
    db: Session,
    *,
    existing: ConversationMessageIdempotencyRecord | None,
    company_id: int,
    user_id: int,
    conversation_id: int,
    idempotency_key: str,
    fingerprint: str,
    task: AnalysisTask,
    user_message: ConversationMessage,
    assistant_message: ConversationMessage,
    excluded_documents: list[dict],
    now: datetime,
) -> None:
    expires_at = _as_utc(now) + timedelta(hours=get_settings().idempotency_ttl_hours)
    if existing is not None:
        existing.conversation_id = conversation_id
        existing.request_fingerprint = fingerprint
        existing.task_id = task.id
        existing.user_message_id = user_message.id
        existing.assistant_message_id = assistant_message.id
        existing.excluded_documents = list(excluded_documents)
        existing.created_at = _as_utc(now)
        existing.expires_at = expires_at
        return
    db.add(
        ConversationMessageIdempotencyRecord(
            company_id=company_id,
            user_id=user_id,
            conversation_id=conversation_id,
            idempotency_key=idempotency_key,
            request_fingerprint=fingerprint,
            task_id=task.id,
            user_message_id=user_message.id,
            assistant_message_id=assistant_message.id,
            excluded_documents=list(excluded_documents),
            created_at=_as_utc(now),
            expires_at=expires_at,
        )
    )


def create_conversation_task_service(
    db: Session,
    *,
    conversation_id: int,
    context: CurrentCompanyContext,
    content: str,
    document_ids: list[int] | None = None,
    artifact_version_ids: list[int] | None = None,
    analysis_depth: str = "point",
    request_id: str | None = None,
    idempotency_key: str | None = None,
) -> ConversationTaskBundle | None:
    normalized_key = normalize_idempotency_key(idempotency_key)
    selected_artifact_input = list(artifact_version_ids or [])
    fingerprint: str | None = None
    existing_idempotency: ConversationMessageIdempotencyRecord | None = None
    now: datetime | None = None

    if normalized_key is not None:
        fingerprint = build_conversation_message_fingerprint(
            company_id=context.company.id,
            user_id=context.user.id,
            conversation_id=conversation_id,
            content=content,
            document_ids=document_ids,
            artifact_version_ids=selected_artifact_input,
            analysis_depth=analysis_depth,
        )
        # Lock before reading idempotency state or admitting tasks so concurrent
        # double-clicks cannot falsely consume the last inflight admission slot.
        acquire_idempotency_lock(
            db,
            company_id=context.company.id,
            user_id=context.user.id,
            idempotency_key=normalized_key,
        )
        existing_idempotency = get_message_idempotency_record(
            db,
            company_id=context.company.id,
            user_id=context.user.id,
            idempotency_key=normalized_key,
        )
        now = database_now(db)
        if existing_idempotency is not None and _as_utc(
            existing_idempotency.expires_at
        ) > _as_utc(now):
            return _replay_bundle_from_record(
                db,
                context=context,
                record=existing_idempotency,
                fingerprint=fingerprint,
            )

    conversation = get_conversation_service(
        db,
        conversation_id=conversation_id,
        context=context,
    )
    if conversation is None:
        return None

    selected_document_ids = document_ids
    allowed_documents = (
        db.query(Documents)
        .filter(
            Documents.company_id == context.company.id,
            Documents.status == "completed",
            Documents.min_view_role.in_(allowed_min_view_roles(context.role)),
            Documents.retired_at.is_(None),
        )
        .all()
    )
    allowed_ids = {document.id for document in allowed_documents}
    excluded_documents: list[dict] = []
    if selected_document_ids is None:
        selected_document_ids = sorted(allowed_ids)
    elif not set(selected_document_ids).issubset(allowed_ids):
        selected_document_ids, excluded_documents = _without_retired(
            db,
            context=context,
            selected=selected_document_ids,
            allowed_ids=allowed_ids,
        )

    selected_artifact_version_ids = _resolve_ready_owned_artifact_version_ids(
        db,
        context=context,
        artifact_version_ids=artifact_version_ids or [],
    )

    try:
        user_message = create_message(
            db,
            conversation_id=conversation.id,
            role="user",
            content=content,
            status="completed",
        )
        settings = runtime_settings()
        complete_window = settings.complete_history_window_enabled
        messages = get_recent_context_messages(
            db,
            conversation_id=conversation_id,
            before_message_id=user_message.id,
            limit=(
                COMPLETE_WINDOW_FETCH if complete_window else MAX_CONTEXT_MESSAGES + 1
            ),
        )
        frozen_state = None
        if settings.conversation_state_mode != "off":
            # conversation_states has forced RLS; scope to the caller's company.
            set_tenant_scope(db, context.company.id)
            frozen_state = freeze_state(
                db, conversation_id=conversation.id, message_id=user_message.id
            )
            tracked_since, reads_since = _state_history(db, conversation.id)
            frozen_state["tracked_since_message_id"] = tracked_since or user_message.id
            frozen_state["reads_since_message_id"] = reads_since or user_message.id
        summary = None
        if settings.conversation_summary_mode != "off" and messages:
            # conversation_summaries has forced RLS too.
            set_tenant_scope(db, context.company.id)
            summary = load_summary(db, conversation.id)
        held = held_in_conversation(db, conversation.id)
        conversation_context_snapshot = None
        if complete_window:
            conversation_context_snapshot = _complete_history(
                db,
                messages,
                question=content,
                user_message=user_message,
                state=frozen_state,
                # A summary the Planner will not read promises nothing.
                summary=(
                    summary
                    if settings.conversation_summary_mode == "enforce" and not held
                    else None
                ),
            )
        if conversation_context_snapshot is None:
            conversation_context_snapshot = _with_older_history(
                db,
                build_conversation_context(messages[-(MAX_CONTEXT_MESSAGES + 1) :]),
                user_message=user_message,
                state=frozen_state,
                summary=summary,
            )
        if frozen_state is not None:
            conversation_context_snapshot[STATE_SNAPSHOT_KEY] = frozen_state
        if analysis_depth == "diagnostic":
            conversation_context_snapshot[DEPTH_SNAPSHOT_KEY] = analysis_depth
        missing_fields = _pending_missing_fields(db, conversation.id)
        if missing_fields:
            conversation_context_snapshot["clarification_missing_fields"] = (
                missing_fields
            )
        # W0-2a: no held draft reaches the Planner, in history or summary.
        conversation_context_snapshot = without_held(
            conversation_context_snapshot, held
        )
        if conversation.data_source_id is None:
            raise DataSourceNotReadyError("会话没有关联经营数据源")
        source = get_data_source(
            db,
            data_source_id=conversation.data_source_id,
            company_id=context.company.id,
        )
        if source is None or source.active_schema_snapshot_id is None:
            raise DataSourceNotReadyError("会话数据源没有可运行的契约快照")
        snapshot = get_snapshot(
            db,
            snapshot_id=source.active_schema_snapshot_id,
            data_source_id=source.id,
        )
        if snapshot is None:
            raise DataSourceNotReadyError("会话数据源的契约快照不存在")
        task = create_task(
            db,
            user_id=context.user.id,
            question=content,
            conversation_id=conversation.id,
            input_message_id=user_message.id,
            context_snapshot=conversation_context_snapshot,
            company_id=context.company.id,
            data_source_id=conversation.data_source_id,
            schema_snapshot_id=snapshot.id if snapshot else None,
            document_ids=selected_document_ids,
            input_artifact_version_ids=selected_artifact_version_ids,
            request_id=request_id,
        )
        for answered in close_answered_questions(
            db, conversation_id=conversation.id, answer_message_id=user_message.id
        ):
            question = get_assistant_message_by_task_id(db, task_id=answered.id)
            if question is not None:
                question.status = answered.status
        outbox_event = create_analysis_task_event(db, task_id=task.id)
        assistant_message = create_message(
            db,
            conversation_id=conversation.id,
            role="assistant",
            content=None,
            status="queued",
            analysis_task_id=task.id,
        )
        touch_conversation(db, conversation_id=conversation.id)
        if normalized_key is not None and fingerprint is not None:
            _upsert_message_idempotency_record(
                db,
                existing=existing_idempotency,
                company_id=context.company.id,
                user_id=context.user.id,
                conversation_id=conversation.id,
                idempotency_key=normalized_key,
                fingerprint=fingerprint,
                task=task,
                user_message=user_message,
                assistant_message=assistant_message,
                excluded_documents=excluded_documents,
                now=now or database_now(db),
            )
        try:
            db.commit()
        except IntegrityError as exc:
            if (
                normalized_key is not None
                and fingerprint is not None
                and is_idempotency_constraint_error(exc)
            ):
                db.rollback()
                set_tenant_scope(db, context.company.id)
                winner = get_message_idempotency_record(
                    db,
                    company_id=context.company.id,
                    user_id=context.user.id,
                    idempotency_key=normalized_key,
                )
                if winner is not None:
                    return _replay_bundle_from_record(
                        db,
                        context=context,
                        record=winner,
                        fingerprint=fingerprint,
                    )
            raise
        for record in (task, user_message, assistant_message):
            db.refresh(record)
        return ConversationTaskBundle(
            task=task,
            outbox_event_id=outbox_event.id,
            user_message=user_message,
            assistant_message=assistant_message,
            excluded_documents=excluded_documents,
        )
    except Exception:
        db.rollback()
        raise


def _with_older_history(
    db: Session,
    snapshot: dict,
    *,
    user_message: ConversationMessage,
    state: dict | None,
    summary: LoadedSummary | None,
) -> dict:
    """``snapshot`` plus what is kept of the messages before its history.

    ``state``, the frozen one, gets the requests it does not hold itself (#266).
    """
    # N-15: a message the length budget left out counts as outside the
    # window, so the standing-requirement scan and the summary still see it.
    # Nothing shown at all: every earlier message is outside the window.
    history_start = oldest_shown_message_id(snapshot) or user_message.id
    older = get_older_user_messages(
        db,
        conversation_id=user_message.conversation_id,
        before_message_id=history_start,
    )
    standing_constraints = find_standing_constraints(older)
    if standing_constraints:
        snapshot["standing_constraints"] = standing_constraints
    if snapshot.get("history_truncated") and _FIRST_QUESTION_REFERENCE.search(
        user_message.content or ""
    ):
        first_msg = get_first_user_message(
            db,
            conversation_id=user_message.conversation_id,
            before_message_id=history_start,
        )
        if first_msg is not None:
            first_content = (first_msg.content or "").strip()
            if first_content:
                snapshot["initial_user_question"] = {
                    "id": first_msg.id,
                    "content": first_content[:MAX_STANDING_CONSTRAINT_CHARS],
                }
    if state is not None:
        state["standing_constraints"] = find_standing_constraints(
            older,
            max_chars=None,
            keep=lambda item: bool(outside_state([item], state, state["state"])),
        )
    if summary is not None:
        snapshot[SUMMARY_SNAPSHOT_KEY] = {
            "version": summary.version,
            "items": planner_summary(
                summary.summary,
                window_start_id=history_start,
                keep_partly_outside=bool(snapshot.get("history_complete")),
            ),
        }
    return snapshot


def _complete_history(
    db: Session,
    messages: list[ConversationMessage],
    *,
    question: str,
    user_message: ConversationMessage,
    state: dict | None,
    summary: LoadedSummary | None,
) -> dict | None:
    """#302: a history with no message missing, or None when that cannot be
    promised and the task must use the usual window.

    The Planner's own assembly has the last word: a prompt that would not fit, or
    would only fit without the summary, promises nothing.
    """
    window = build_complete_context(
        messages, question=question, summary=summary.summary if summary else {}
    )
    if window is None:
        return None
    snapshot = _with_older_history(
        db, window, user_message=user_message, state=state, summary=summary
    )
    history = {k: v for k, v in snapshot.items() if k != SUMMARY_SNAPSHOT_KEY}
    if state and runtime_settings().conversation_state_mode == "enforce":
        history = with_state(history, state, state["state"])
    items = snapshot.get(SUMMARY_SNAPSHOT_KEY, {}).get("items")
    try:
        sent, _manifest = planner_context(
            question,
            PlannerInputs(history, None, None, None, None, history_summary=items),
        )
    except ContextBudgetExceeded:
        return None
    kept = (sent.conversation_context or {}).get("history_complete")
    return snapshot if kept else None


def cancel_conversation_task_service(
    db: Session,
    *,
    conversation_id: int,
    task_id: int,
    context: CurrentCompanyContext,
    request_id: str | None = None,
) -> AnalysisTask | None:
    """Cancel a non-terminal conversation task and update its assistant message."""
    task = get_conversation_task_service(
        db,
        conversation_id=conversation_id,
        task_id=task_id,
        context=context,
    )
    if task is None:
        return None
    try:
        refusal = lock_for_cancel(db, task)
        if refusal is not None:
            db.rollback()
            raise ValueError(refusal)
        cancel_task(db, task)
        assistant_message = get_assistant_message_by_task_id(db, task_id=task.id)
        if assistant_message is not None:
            assistant_message.status = "cancelled"
            assistant_message.content = "本次分析已取消。"
        touch_conversation(db, conversation_id=conversation_id)
        db.commit()
        db.refresh(task)
        return task
    except Exception:
        db.rollback()
        raise


def resume_waiting_task_service(
    db: Session,
    *,
    conversation_id: int,
    task_id: int,
    context: CurrentCompanyContext,
    extend: bool,
    approval: BudgetApproval | None = None,
) -> tuple[AnalysisTask, int | None] | None:
    """W4-3 (#341): the user's answer to a task that spent its budget: go on with
    one more budget segment, or end with what it has.  The same task is queued
    again; returns it and its outbox event, or no event while the segment waits
    for an admin.  With their ``approval``, ``context`` is still the user's."""
    task = get_conversation_task_service(
        db,
        conversation_id=conversation_id,
        task_id=task_id,
        context=context,
    )
    if task is None:
        return None
    if extend:
        # As for a retry: new model calls may read them again.
        _require_documents_still_usable(
            db,
            context=context,
            document_ids=get_task_document_ids(db, task_id=task.id),
        )
        _resolve_ready_owned_artifact_version_ids(
            db,
            context=context,
            artifact_version_ids=get_task_input_artifact_version_ids(
                db, task_id=task.id
            ),
        )
    try:
        if not extend:
            wrap_up_task(db, task)
        elif not extend_task_budget(
            db, task, company_id=context.company.id, approval=approval
        ):
            touch_conversation(db, conversation_id=conversation_id)
            db.commit()
            db.refresh(task)
            return task, None
        assistant_message = get_assistant_message_by_task_id(db, task_id=task.id)
        if assistant_message is not None:
            assistant_message.status = "queued"
            assistant_message.content = None
        outbox_event = create_analysis_task_event(db, task_id=task.id)
        touch_conversation(db, conversation_id=conversation_id)
        db.commit()
        db.refresh(task)
        return task, outbox_event.id
    except Exception:
        db.rollback()
        raise


def _stopped_early(task: AnalysisTask) -> bool:
    """W0-4: a result cut short by a spent budget or time may be retried; it is
    completed with a kept report (partial before decision 42 step 2a-2),
    incomplete without one."""
    data = task.result_data or {}
    reason = (data.get("publication") or {}).get("reason_code") or data.get("type")
    if reason == "human_review_approved":
        # Approval overwrote it; the stop reason stays on the terminal result (#385).
        reason = (data.get("terminal_result") or {}).get("reason")
    return task.status in {"completed", "partial", "incomplete"} and reason in {
        "model_budget_exhausted",
        "member_monthly_budget_exhausted",
        "company_monthly_budget_exhausted",
        "monthly_budget_exhausted",
        "task_deadline_exceeded",
        "task_attempts_exhausted",
        "step_interrupted_twice",
        "model_service_unavailable",
        # Not planning_too_long: the same question would not fit again (#257).
        "planning_failed",
    }


def _context_too_long_failure(task: AnalysisTask) -> bool:
    """Issue #257: planning or plan review refused before calling the model
    because the prompt did not fit; retrying reuses the same question and
    frozen context, so it will fail again."""
    if task.status != "failed":
        return False
    data = task.result_data or {}
    terminal = data.get("terminal_result")
    if isinstance(terminal, dict):
        code = terminal.get("error_code")
        if code == "planner_context_budget_exceeded":
            return True
        if code == "semantic_review_failed" and (
            data.get("answer") == CONTEXT_TOO_LONG_TEXT
            or task.result_summary == CONTEXT_TOO_LONG_TEXT
        ):
            return True
    return False


def task_can_retry(task: AnalysisTask) -> bool:
    """Whether retrying this task is allowed and useful (Issues #252, #257)."""
    if _context_too_long_failure(task):
        return False
    return task.status in {"failed", "cancelled"} or _stopped_early(task)


def retry_conversation_task_service(
    db: Session,
    *,
    conversation_id: int,
    task_id: int,
    context: CurrentCompanyContext,
    request_id: str | None = None,
) -> ConversationTaskRetryBundle | None:
    """Create a linked retry without mutating the original terminal task."""
    original = get_conversation_task_service(
        db,
        conversation_id=conversation_id,
        task_id=task_id,
        context=context,
    )
    if original is None:
        return None
    # W0-13: two concurrent retries of one task leave one retry.
    db.refresh(original, with_for_update=True)
    already = db.query(AnalysisTask.id).filter(
        AnalysisTask.parent_task_id == original.id
    )
    if db.query(already.exists()).scalar():
        db.rollback()
        raise ValueError(f"task {task_id} has already been retried")
    if _context_too_long_failure(original):
        raise ValueError(
            f"task {task_id} failed because context is too long and cannot be retried"
        )
    if original.status not in {"failed", "cancelled"} and not _stopped_early(original):
        raise ValueError(
            f"task {task_id} cannot be retried from status {original.status}"
        )
    if original.data_source_id is None or original.schema_snapshot_id is None:
        raise ValueError("task does not have a reusable execution scope")

    document_ids = get_task_document_ids(db, task_id=original.id)
    _require_documents_still_usable(db, context=context, document_ids=document_ids)
    artifact_version_ids = _resolve_ready_owned_artifact_version_ids(
        db,
        context=context,
        artifact_version_ids=get_task_input_artifact_version_ids(
            db, task_id=original.id
        ),
    )
    try:
        # conversation_states has forced RLS; scope to the caller's company.
        set_tenant_scope(db, context.company.id)
        task = create_task(
            db,
            user_id=context.user.id,
            question=original.question,
            conversation_id=conversation_id,
            # Frozen before a review may have held or rejected a report since.
            context_snapshot=refreeze_for_retry(
                db,
                without_held(
                    original.context_snapshot,
                    held_in_conversation(db, conversation_id),
                ),
                conversation_id=conversation_id,
                original_task_id=original.id,
            ),
            company_id=context.company.id,
            data_source_id=original.data_source_id,
            schema_snapshot_id=original.schema_snapshot_id,
            document_ids=document_ids,
            input_artifact_version_ids=artifact_version_ids,
            parent_task_id=original.id,
            request_id=request_id,
        )
        outbox_event = create_analysis_task_event(db, task_id=task.id)
        assistant_message = create_message(
            db,
            conversation_id=conversation_id,
            role="assistant",
            content=None,
            status="queued",
            analysis_task_id=task.id,
        )
        touch_conversation(db, conversation_id=conversation_id)
        db.commit()
        for record in (task, assistant_message):
            db.refresh(record)
        return ConversationTaskRetryBundle(
            task=task,
            outbox_event_id=outbox_event.id,
            assistant_message=assistant_message,
        )
    except Exception:
        db.rollback()
        raise


def _require_documents_still_usable(
    db: Session, *, context: CurrentCompanyContext, document_ids: list[int]
) -> None:
    """N-4: a retry re-checks the original task's documents against the user's
    current role and retirement; it never runs on a document gone since.

    Only retired documents the user may still see are named; one they may no
    longer see, or that is gone, is not described at all.
    """
    if not document_ids:
        return
    missing = set(document_ids) - visible_document_ids(
        db,
        company_id=context.company.id,
        user_id=context.user.id,
        document_ids=document_ids,
    )
    if not missing:
        return
    retired = [
        name
        for (name,) in db.query(Documents.name)
        .filter(
            Documents.id.in_(sorted(missing)),
            Documents.company_id == context.company.id,
            Documents.min_view_role.in_(allowed_min_view_roles(context.role)),
            Documents.retired_at.is_not(None),
        )
        .order_by(Documents.id)
        .all()
    ]
    parts = [f"原任务用到的资料已停用：{'、'.join(retired)}"] if retired else []
    if len(retired) < len(missing):
        parts.append("另有资料已删除或你已无权查看")
    raise ConversationDocumentScopeError("；".join(parts) + "。无法重试，请重新提问。")


def _resolve_ready_owned_artifact_version_ids(
    db: Session,
    *,
    context: CurrentCompanyContext,
    artifact_version_ids: list[int],
) -> list[int]:
    if not artifact_version_ids:
        return []
    if any(
        isinstance(version_id, bool)
        or not isinstance(version_id, int)
        or version_id <= 0
        for version_id in artifact_version_ids
    ) or len(set(artifact_version_ids)) != len(artifact_version_ids):
        raise ConversationInputArtifactScopeError("附件版本标识无效")
    available_ids = {
        version.id
        for version in get_ready_owned_input_artifact_versions(
            db,
            version_ids=artifact_version_ids,
            company_id=context.company.id,
            uploaded_by_user_id=context.user.id,
        )
    }
    if set(artifact_version_ids) != available_ids:
        raise ConversationInputArtifactScopeError(
            "所选附件不存在、尚未处理完成或当前用户无权使用"
        )
    return artifact_version_ids


MAX_CONTEXT_CHARS = 6000
MAX_CONTEXT_MESSAGE_CHARS = 2000
MIN_CONTEXT_FRAGMENT_CHARS = 1000
COMPRESS_HISTORY_AT = 0.8
COMPRESSED_ASSISTANT_CHARS = 400
MAX_STANDING_CONSTRAINTS = 5
MAX_STANDING_CONSTRAINT_CHARS = 200


def _pending_missing_fields(db: Session, conversation_id: int) -> list[str] | None:
    """What the system's question still lacks, when no task used an answer to it.

    A failed or cancelled task did not use the user's answer, so it is skipped;
    any other later task means the question was already dealt with.  Only a
    question back has missing fields, and it keeps them once answered (#262).
    """
    latest = (
        db.query(AnalysisTask.clarification_missing_fields)
        .filter(
            AnalysisTask.conversation_id == conversation_id,
            AnalysisTask.status.not_in(("failed", "cancelled")),
        )
        .order_by(AnalysisTask.id.desc())
        .first()
    )
    return latest.clarification_missing_fields if latest else None


def _state_history(db: Session, conversation_id: int) -> tuple[int | None, int | None]:
    """The question of the conversation's first task that froze a state (M7), and
    of the first one since the state also records what it has read (#266)."""

    def first(key: str):
        value = AnalysisTask.context_snapshot[(STATE_SNAPSHOT_KEY, key)]
        return func.min(value.as_integer())

    tracked_since, reads_since = (
        db.query(first("message_id"), first("reads_since_message_id"))
        .filter(
            AnalysisTask.conversation_id == conversation_id,
            AnalysisTask.context_snapshot.has_key(STATE_SNAPSHOT_KEY),
        )
        .one()
    )
    return tracked_since, reads_since


def outside_state(items: list[dict], frozen: dict, state: dict) -> list[dict]:
    """#266: what of the regex-found requests ``state`` does not hold.

    For a message it tracked before it recorded what it read, that is unknown:
    nothing is shown, or a withdrawn request could come back.
    """
    tracked_since = frozen.get("tracked_since_message_id", 0)
    # A snapshot frozen before #266 has recorded nothing yet.
    reads_since = frozen.get("reads_since_message_id", math.inf)
    kept = []
    for item in items:
        if tracked_since <= item["id"] < reads_since:
            continue
        content = still_standing(state, item["id"], item["content"])
        if content:
            content = content[:MAX_STANDING_CONSTRAINT_CHARS]
            kept.append({"id": item["id"], "content": content})
    return kept


def with_state(context: dict, frozen: dict, state: dict) -> dict:
    """The history the Planner reads in enforce: ``state``, and beside it only the
    regex-found requests it does not hold."""
    context = dict(context)
    found = context.pop("standing_constraints", None) or []
    # Snapshots frozen before #266 have no list of their own.
    outside = outside_state(frozen.get("standing_constraints", found), frozen, state)
    if outside:
        context["standing_constraints"] = outside
    context["conversation_state"] = without_clock(state)
    return context


def find_standing_constraints(
    messages: list[ConversationMessage],
    *,
    max_chars: int | None = MAX_STANDING_CONSTRAINT_CHARS,
    keep: Callable[[dict], bool] = lambda item: True,
) -> list[dict]:
    """Requests from messages too old to fit the history, newest kept first.

    Worded by code, not summarized by a model, so the user's words stay exact.
    """
    found = []
    for message in reversed(messages):
        content = (message.content or "").strip()
        if message.role == "user" and STANDING_CONSTRAINT.search(content):
            item = {"id": message.id, "content": content[:max_chars]}
            if keep(item):
                found.append(item)
        if len(found) == MAX_STANDING_CONSTRAINTS:
            break
    return list(reversed(found))


def estimate_conversation_tokens(text: str) -> int:
    """Use the configured-family tokenizer for deterministic history selection."""
    return count_tokens(text)


def _token_limited_prefix(content: str, max_tokens: int) -> str:
    """Return the longest character prefix that fits the history token budget."""
    low, high = 0, len(content)
    while low < high:
        middle = (low + high + 1) // 2
        if estimate_conversation_tokens(content[:middle]) <= max_tokens:
            low = middle
        else:
            high = middle - 1
    return content[:low]


def oldest_shown_message_id(context: dict) -> int | None:
    """The oldest message the history actually shows, after length limits."""
    return min((m["id"] for m in context.get("messages") or []), default=None)


def context_window_start(messages: list) -> int | None:
    """N-15: like summary_update.window_start, but a message the length
    budget leaves out also counts as outside the window; None when nothing is.
    """
    shown = oldest_shown_message_id(
        build_conversation_context(messages[-MAX_CONTEXT_MESSAGES:])
    )
    oldest = next((m.id for m in messages if (m.content or "").strip()), None)
    if shown is None or oldest is None or oldest >= shown:
        return None
    return shown


# #302.  A message costs the prompt at least its JSON wrapper, so no window can
# hold this many.
COMPLETE_WINDOW_FETCH = 100
# Prompt tokens left for what is not known when the window is cut: standing
# constraints, the state, the date and feedback.  _complete_history checks the
# ones known by then with the Planner's own assembly.
COMPLETE_WINDOW_RESERVE = 150
# The summary starts once the history fills the first share of the window's room,
# then leaves only the newest messages within the second share unsummarized.  The
# gap is what lets a question asked before the next summary is saved still find
# every message in the window or in the summary.
SUMMARIZE_ABOVE = 0.7
SUMMARY_KEEP = 0.3


def _window_room(question: str = "", summary_texts: list[str] | None = None) -> int:
    """Tokens the Planner's prompt has left for history."""
    fixed = {
        "system": build_planning_system_prompt(history_complete=True),
        "question": question,
        "history_summary": summary_texts or [],
    }
    return (
        PLANNER.available_tokens - count_payload_tokens(fixed) - COMPLETE_WINDOW_RESERVE
    )


def _newest_that_fit(
    messages: list, *, room: int, reply_chars: int, share: float = 1
) -> list[dict]:
    """The longest run of the newest messages within ``share`` of both limits.

    The text itself stays within context_history_max_tokens; ``room`` counts each
    message as the Planner's compression can leave it (JSON wrapper included, a
    reply older than the latest exchange cut short).  User text is never cut.
    """
    max_text_tokens = runtime_settings().context_history_max_tokens * share
    window: list[dict] = []
    text_tokens = prompt_tokens = 0
    for message in reversed(messages):
        original = (message.content or "").strip()
        reply = message.role == "assistant"
        content = original[:reply_chars] if reply else original
        shown = {
            "id": message.id,
            "role": message.role,
            "content": content,
            "content_truncated": len(content) < len(original),
        }
        smallest = shown
        if reply and len(window) >= HISTORY_RECENT_MESSAGES:
            smallest = {**shown, "content": content[:ASSISTANT_REPLY_CHARS]}
        text_tokens += count_tokens(content)
        prompt_tokens += count_payload_tokens(smallest) + 1  # the list's comma
        if text_tokens > max_text_tokens or prompt_tokens > room * share:
            break
        window.append(shown)
    return window[::-1]


def _with_content(messages: list) -> list:
    return [m for m in messages if (m.content or "").strip()]


def build_complete_context(
    messages: list, *, question: str, summary: dict
) -> dict | None:
    """#302: the history cut by tokens alone, or None when a message it leaves out
    is not in ``summary`` either.

    ``messages`` are the newest COMPLETE_WINDOW_FETCH ones: as many as that means
    older ones may exist that nobody looked at.
    """
    all_fetched = len(messages) < COMPLETE_WINDOW_FETCH
    messages = _with_content(messages)
    room = _window_room(question, [item["text"] for item in summary.get("items", [])])
    window: list[dict] = []
    for reply_chars in (MAX_CONTEXT_MESSAGE_CHARS, COMPRESSED_ASSISTANT_CHARS):
        window = _newest_that_fit(messages, room=room, reply_chars=reply_chars)
        if len(window) == len(messages):
            break
    if messages and not window:
        return None  # even the latest message does not fit; the summary is no stand-in
    if len(window) == len(messages) and not all_fetched:
        return None  # nothing here shows whether the summary reaches the older ones
    summarized = complete_through(summary)
    if any(m.id > summarized for m in messages[: len(messages) - len(window)]):
        return None
    return {
        "version": "3.0",
        "messages": window,
        "history_complete": True,
        "context_manifest": {
            "version": "conversation-context/v3",
            "limits": {
                "max_tokens": runtime_settings().context_history_max_tokens,
                "room_tokens": room,
            },
            "summarized_through": summarized,
            "message_ids": [m["id"] for m in window],
        },
    }


def summary_window_start(messages: list) -> int | None:
    """#302: the oldest message the summary need not cover yet; None when the
    history is still short enough to be sent whole."""
    messages = _with_content(messages)
    room = _window_room()

    def newest(share: float) -> list[dict]:
        return _newest_that_fit(
            messages, room=room, reply_chars=COMPRESSED_ASSISTANT_CHARS, share=share
        )

    if len(newest(SUMMARIZE_ABOVE)) == len(messages):
        return None
    kept = newest(SUMMARY_KEEP)
    return kept[0]["id"] if kept else messages[-1].id


def build_conversation_context(
    messages: list[ConversationMessage],
    *,
    max_chars: int = MAX_CONTEXT_CHARS,
    max_message_chars: int = MAX_CONTEXT_MESSAGE_CHARS,
    min_fragment_chars: int = MIN_CONTEXT_FRAGMENT_CHARS,
    max_tokens: int | None = None,
    max_messages: int = MAX_CONTEXT_MESSAGES,
) -> dict:
    if max_tokens is None:
        max_tokens = runtime_settings().context_history_max_tokens
    if max_chars <= 0:
        raise ValueError("max_chars must be greater than 0")

    if max_message_chars <= 0:
        raise ValueError("max_message_chars must be greater than 0")

    if min_fragment_chars <= 0:
        raise ValueError("min_fragment_chars must be greater than 0")

    if min_fragment_chars > min(max_chars, max_message_chars):
        raise ValueError(
            "min_fragment_chars cannot exceed the available message budget"
        )

    if max_tokens <= 0:
        raise ValueError("max_tokens must be greater than 0")

    if max_messages <= 0:
        raise ValueError("max_messages must be greater than 0")

    selected_messages = []
    manifest_fragments = []
    used_chars = 0
    used_tokens = 0
    history_truncated = False
    message_limit = min(max_chars, max_message_chars)
    budget_exhausted = False
    considered_messages = 0
    recent = [m for m in messages[-max_messages:] if (m.content or "").strip()]
    compress_assistant = (
        sum(estimate_conversation_tokens((m.content or "").strip()) for m in recent)
        >= max_tokens * COMPRESS_HISTORY_AT
    )

    for message in reversed(messages):
        original_content = (message.content or "").strip()
        if not original_content:
            continue

        if considered_messages >= max_messages:
            manifest_fragments.append(
                {
                    "message_id": message.id,
                    "original_chars": len(original_content),
                    "selected_chars": 0,
                    "selected_tokens": 0,
                    "decision": "omitted",
                    "reason": "message_count_limit",
                }
            )
            history_truncated = True
            continue

        considered_messages += 1

        if budget_exhausted:
            manifest_fragments.append(
                {
                    "message_id": message.id,
                    "original_chars": len(original_content),
                    "selected_chars": 0,
                    "selected_tokens": 0,
                    "decision": "omitted",
                    "reason": "context_budget_exhausted",
                }
            )
            continue

        assistant_compressed = compress_assistant and message.role == "assistant"
        content = original_content[
            : min(message_limit, COMPRESSED_ASSISTANT_CHARS)
            if assistant_compressed
            else message_limit
        ]
        truncated = len(content) < len(original_content)
        remaining_chars = max_chars - used_chars
        remaining_tokens = max_tokens - used_tokens

        if (
            len(content) <= remaining_chars
            and (content_tokens := estimate_conversation_tokens(content))
            <= remaining_tokens
        ):
            selected_messages.append(
                {
                    "id": message.id,
                    "role": message.role,
                    "content": content,
                    "content_truncated": truncated,
                }
            )
            manifest_fragments.append(
                {
                    "message_id": message.id,
                    "original_chars": len(original_content),
                    "selected_chars": len(content),
                    "selected_tokens": content_tokens,
                    "decision": "truncated" if truncated else "selected",
                    "reason": (
                        "assistant_compressed"
                        if truncated and assistant_compressed
                        else "per_message_char_limit"
                        if truncated
                        else "within_budget"
                    ),
                }
            )
            used_chars += len(content)
            used_tokens += content_tokens
            history_truncated = history_truncated or truncated
            continue

        fragment = content[:remaining_chars]
        fragment = _token_limited_prefix(fragment, remaining_tokens)
        if len(fragment) >= min_fragment_chars:
            fragment_tokens = estimate_conversation_tokens(fragment)
            selected_messages.append(
                {
                    "id": message.id,
                    "role": message.role,
                    "content": fragment,
                    "content_truncated": True,
                }
            )
            manifest_fragments.append(
                {
                    "message_id": message.id,
                    "original_chars": len(original_content),
                    "selected_chars": len(fragment),
                    "selected_tokens": fragment_tokens,
                    "decision": "truncated",
                    "reason": "context_budget",
                }
            )
            used_chars += len(fragment)
            used_tokens += fragment_tokens
            history_truncated = True
            budget_exhausted = True
            continue

        reason = (
            "token_budget_exhausted"
            if estimate_conversation_tokens(content) > remaining_tokens
            else "context_char_budget_exhausted"
        )
        manifest_fragments.append(
            {
                "message_id": message.id,
                "original_chars": len(original_content),
                "selected_chars": 0,
                "selected_tokens": 0,
                "decision": "omitted",
                "reason": reason,
            }
        )
        history_truncated = True
        budget_exhausted = True

    return {
        "version": "2.0",
        "messages": list(reversed(selected_messages)),
        "history_truncated": history_truncated,
        "context_manifest": {
            "version": "conversation-context/v2",
            "limits": {
                "max_chars": max_chars,
                "max_message_chars": max_message_chars,
                "min_fragment_chars": min_fragment_chars,
                "max_tokens": max_tokens,
                "max_messages": max_messages,
            },
            "selected_content_chars": used_chars,
            "selected_content_tokens": used_tokens,
            "fragments": list(reversed(manifest_fragments)),
        },
    }
