"""Database-backed SSE progress stream with Redis Pub/Sub low-latency wakeups.

Design invariants:
1. PostgreSQL ``workflow_events`` is the single source of truth; clients replay
   missed events strictly by ``id > last_event_id``.
2. Redis Pub/Sub carries only a lightweight wakeup signal published *after*
   transaction commit (never inside an uncommitted transaction). If Redis is
   unavailable, both publishers and subscribers degrade gracefully to short-
   interval database polling without failing the request or dropping events.
3. Each database read opens and closes a short-lived Session so long-lived SSE
   connections never pin connections from the SQLAlchemy pool.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

import redis
import redis.asyncio as aioredis
from app.core.settings import get_settings
from app.db.session import SessionLocal, set_tenant_scope
from app.modules.workflow.audit.events_models import WorkflowEvent
from app.modules.workflow.lifecycle.event_translator import (
    TERMINAL_TASK_STATUSES,
    TranslatedProgressEvent,
    translate_terminal_status,
    translate_workflow_event,
)
from app.modules.workflow.models import AnalysisTask
from sqlalchemy import event as sa_event
from sqlalchemy.orm import Session, sessionmaker

logger = logging.getLogger(__name__)

_PENDING_NOTIFY_KEY = "_sse_pending_notify_task_ids"
_DEFAULT_HEARTBEAT_SECONDS = 15.0
_DEFAULT_POLL_INTERVAL_SECONDS = 1.0
_DEFAULT_MAX_STREAM_SECONDS = 1800.0
_REDIS_PUBLISH_TIMEOUT_SECONDS = 0.5


@dataclass(frozen=True)
class TaskEventBatch:
    """One incremental snapshot read from the database."""

    events: list[TranslatedProgressEvent]
    cursor_event_id: int
    task_status: str | None


EventLoader = Callable[[int, int, int], TaskEventBatch]
DisconnectChecker = Callable[[], Awaitable[bool]]


def task_event_channel(task_id: int) -> str:
    return f"workflow:task:{task_id}:events"


def publish_task_event_wakeup(
    task_id: int,
    *,
    redis_url: str | None = None,
) -> bool:
    """Best-effort Redis Pub/Sub wakeup after DB commit; never raises."""
    url = redis_url if redis_url is not None else get_settings().redis_url
    if not url:
        return False
    client: redis.Redis | None = None
    try:
        client = redis.Redis.from_url(
            url,
            socket_connect_timeout=_REDIS_PUBLISH_TIMEOUT_SECONDS,
            socket_timeout=_REDIS_PUBLISH_TIMEOUT_SECONDS,
            decode_responses=True,
        )
        client.publish(task_event_channel(task_id), "1")
        return True
    except Exception:
        logger.debug(
            "SSE Redis wakeup publish skipped; subscribers will fall back to DB polling",
            extra={"task_id": task_id},
            exc_info=True,
        )
        return False
    finally:
        if client is not None:
            with suppress(Exception):
                client.close()


def register_after_commit_wakeup(db: Session, task_id: int) -> None:
    """Queue a task_id to be published only after ``db`` commits."""
    pending = db.info.get(_PENDING_NOTIFY_KEY)
    if not isinstance(pending, set):
        pending = set()
        db.info[_PENDING_NOTIFY_KEY] = pending
    pending.add(task_id)


@sa_event.listens_for(Session, "after_commit")
def _publish_after_commit(session: Session) -> None:
    pending = session.info.pop(_PENDING_NOTIFY_KEY, None)
    if not pending:
        return
    for task_id in sorted(pending):
        publish_task_event_wakeup(task_id)


@sa_event.listens_for(Session, "after_rollback")
def _discard_after_rollback(session: Session) -> None:
    session.info.pop(_PENDING_NOTIFY_KEY, None)


@sa_event.listens_for(Session, "after_soft_rollback")
def _discard_after_soft_rollback(session: Session, _previous_transaction: Any) -> None:
    if not session.in_transaction():
        session.info.pop(_PENDING_NOTIFY_KEY, None)


def format_sse_frame(
    *,
    event_name: str,
    data: dict[str, Any],
    event_id: int | None = None,
) -> str:
    """Encode one standard SSE frame terminated by a blank line."""
    lines: list[str] = []
    if event_id is not None:
        lines.append(f"id: {event_id}")
    lines.append(f"event: {event_name}")
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    lines.append(f"data: {payload}")
    return "\n".join(lines) + "\n\n"


def load_task_events_after(
    company_id: int,
    task_id: int,
    after_event_id: int,
    *,
    session_factory: sessionmaker[Session] = SessionLocal,
) -> TaskEventBatch:
    """Read new allow-listed events and current task status in a short Session."""
    db = session_factory()
    try:
        set_tenant_scope(db, company_id)
        rows = (
            db.query(WorkflowEvent)
            .filter(
                WorkflowEvent.task_id == task_id,
                WorkflowEvent.company_id == company_id,
                WorkflowEvent.id > after_event_id,
            )
            .order_by(WorkflowEvent.id.asc())
            .all()
        )
        task_status = (
            db.query(AnalysisTask.status)
            .filter(
                AnalysisTask.id == task_id,
                AnalysisTask.company_id == company_id,
            )
            .scalar()
        )
        cursor = after_event_id
        translated: list[TranslatedProgressEvent] = []
        for row in rows:
            cursor = max(cursor, row.id)
            item = translate_workflow_event(row)
            if item is not None:
                translated.append(item)
        return TaskEventBatch(
            events=translated,
            cursor_event_id=cursor,
            task_status=task_status if isinstance(task_status, str) else None,
        )
    finally:
        db.close()


async def _open_redis_pubsub(
    redis_url: str,
    channel: str,
) -> tuple[aioredis.Redis, Any] | None:
    if not redis_url:
        return None
    client: aioredis.Redis | None = None
    pubsub: Any = None
    try:
        client = aioredis.from_url(
            redis_url,
            socket_connect_timeout=1.0,
            socket_timeout=2.0,
            decode_responses=True,
        )
        pubsub = client.pubsub()
        await pubsub.subscribe(channel)
        return client, pubsub
    except Exception:
        logger.debug(
            "SSE Redis subscribe unavailable; falling back to DB polling",
            extra={"channel": channel},
            exc_info=True,
        )
        if pubsub is not None:
            with suppress(Exception):
                await pubsub.aclose()
        if client is not None:
            with suppress(Exception):
                await client.aclose()
        return None


async def stream_task_progress(
    *,
    company_id: int,
    task_id: int,
    after_event_id: int = 0,
    heartbeat_seconds: float = _DEFAULT_HEARTBEAT_SECONDS,
    poll_interval_seconds: float = _DEFAULT_POLL_INTERVAL_SECONDS,
    max_duration_seconds: float = _DEFAULT_MAX_STREAM_SECONDS,
    is_disconnected: DisconnectChecker | None = None,
    load_events: EventLoader | None = None,
    redis_url: str | None = None,
) -> AsyncIterator[str]:
    """Yield SSE frames backed by ``workflow_events`` with Redis wakeup."""
    loader = load_events or load_task_events_after
    url = redis_url if redis_url is not None else get_settings().redis_url
    cursor = max(0, after_event_id)
    started_at = time.monotonic()
    last_emit_at = started_at

    redis_client: aioredis.Redis | None = None
    pubsub: Any = None
    opened = await _open_redis_pubsub(url, task_event_channel(task_id))
    if opened is not None:
        redis_client, pubsub = opened

    try:
        while True:
            if is_disconnected is not None and await is_disconnected():
                break

            batch = await asyncio.to_thread(loader, company_id, task_id, cursor)
            cursor = max(cursor, batch.cursor_event_id)

            terminal_status: str | None = None
            for ev in batch.events:
                yield format_sse_frame(
                    event_name="progress",
                    data=ev.to_dict(),
                    event_id=ev.event_id,
                )
                last_emit_at = time.monotonic()
                if ev.terminal and ev.status:
                    terminal_status = ev.status

            effective_status = batch.task_status or terminal_status
            if (
                effective_status is None
                or effective_status in TERMINAL_TASK_STATUSES
                or terminal_status is not None
            ):
                final_status = (
                    effective_status
                    if effective_status in TERMINAL_TASK_STATUSES
                    else (terminal_status or effective_status or "unknown")
                )
                yield format_sse_frame(
                    event_name="done",
                    data={
                        "task_id": task_id,
                        "status": final_status,
                        "message": translate_terminal_status(final_status),
                    },
                )
                break

            now = time.monotonic()
            if now - started_at >= max_duration_seconds:
                break

            until_heartbeat = max(0.05, heartbeat_seconds - (now - last_emit_at))
            wait_seconds = min(poll_interval_seconds, until_heartbeat)

            if pubsub is not None:
                try:
                    await pubsub.get_message(
                        ignore_subscribe_messages=True,
                        timeout=wait_seconds,
                    )
                except Exception:
                    logger.debug(
                        "SSE Redis pubsub dropped; degrading to DB polling",
                        extra={"task_id": task_id},
                        exc_info=True,
                    )
                    with suppress(Exception):
                        await pubsub.aclose()
                    if redis_client is not None:
                        with suppress(Exception):
                            await redis_client.aclose()
                    pubsub = None
                    redis_client = None
                    await asyncio.sleep(wait_seconds)
            else:
                await asyncio.sleep(wait_seconds)

            if time.monotonic() - last_emit_at >= heartbeat_seconds:
                yield ": keepalive\n\n"
                last_emit_at = time.monotonic()
    finally:
        if pubsub is not None:
            with suppress(Exception):
                await pubsub.aclose()
        if redis_client is not None:
            with suppress(Exception):
                await redis_client.aclose()
