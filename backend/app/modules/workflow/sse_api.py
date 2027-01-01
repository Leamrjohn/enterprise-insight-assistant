"""SSE endpoint for real-time Chinese workflow progress events."""

from __future__ import annotations

import threading
from collections import Counter
from typing import Annotated

from app.db.session import get_db
from app.modules.conversations.service import get_conversation_task_service
from app.modules.organizations.access import (
    CurrentCompanyContext,
    get_current_company_context,
)
from app.modules.workflow.lifecycle.sse_stream import stream_task_progress
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from starlette.types import Receive, Scope, Send

router = APIRouter(tags=["workflow-sse"])

MAX_STREAMS_PER_USER = 3
# shortcut: counted per API process; move to Redis if the API runs several.
_open_streams: Counter[int] = Counter()
_open_streams_lock = threading.Lock()


class _SlotStreamingResponse(StreamingResponse):
    """Give the user's stream slot back however the response ends."""

    user_id: int

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            with _open_streams_lock:
                _open_streams[self.user_id] -= 1


def _parse_cursor(
    last_event_id: str | None,
    after_event_id: int | None,
) -> int:
    """Resolve the replay cursor; Last-Event-ID takes precedence on reconnect."""
    if last_event_id is not None:
        raw = last_event_id.strip()
        if raw.isdigit():
            return int(raw)
    if after_event_id is not None and after_event_id >= 0:
        return after_event_id
    return 0


@router.get("/conversations/{conversation_id}/tasks/{task_id}/events")
def stream_conversation_task_events_endpoint(
    conversation_id: int,
    task_id: int,
    request: Request,
    last_event_id: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
    after_event_id: Annotated[int | None, Query(ge=0)] = None,
    context: CurrentCompanyContext = Depends(get_current_company_context),
    db: Session = Depends(get_db),
) -> StreamingResponse:
    """Stream allow-listed Chinese progress updates for a task owned by the caller."""
    task = get_conversation_task_service(
        db,
        conversation_id=conversation_id,
        task_id=task_id,
        context=context,
    )
    if task is None:
        raise HTTPException(status_code=404, detail="task not found")

    cursor = _parse_cursor(last_event_id, after_event_id)
    company_id = context.company.id
    user_id = context.user.id
    resolved_task_id = task.id
    # get_db only closes after the stream ends; give the connection back now.
    # The auth dependencies share this Session, so this releases theirs too.
    db.close()

    with _open_streams_lock:
        if _open_streams[user_id] >= MAX_STREAMS_PER_USER:
            raise HTTPException(status_code=429, detail="too many progress streams")
        _open_streams[user_id] += 1

    response = _SlotStreamingResponse(
        stream_task_progress(
            company_id=company_id,
            task_id=resolved_task_id,
            after_event_id=cursor,
            is_disconnected=request.is_disconnected,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
    response.user_id = user_id
    return response
