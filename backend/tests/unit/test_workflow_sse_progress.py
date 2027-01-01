"""Unit tests for D3-1 SSE workflow progress translator, stream, and endpoint."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from app.db.session import get_db
from app.main import app
from app.modules.organizations.access import get_current_company_context
from app.modules.workflow import sse_api
from app.modules.workflow.audit.events_models import WorkflowEvent
from app.modules.workflow.lifecycle.event_translator import (
    TERMINAL_TASK_STATUSES,
    TranslatedProgressEvent,
    translate_terminal_status,
    translate_workflow_event,
)
from app.modules.workflow.lifecycle.sse_stream import (
    TaskEventBatch,
    load_task_events_after,
    publish_task_event_wakeup,
    register_after_commit_wakeup,
    stream_task_progress,
)
from app.modules.workflow.sse_api import _parse_cursor
from fastapi import Depends
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import QueuePool


def _make_event(
    *,
    event_id: int = 1,
    event_type: str = "stage_started",
    node_name: str | None = None,
    tool_name: str | None = None,
    status: str | None = "running",
    error_code: str | None = None,
    details: dict | None = None,
) -> WorkflowEvent:
    return WorkflowEvent(
        id=event_id,
        task_id=42,
        execution_attempt_id=7,
        company_id=10,
        sequence=event_id,
        event_type=event_type,
        node_name=node_name,
        tool_name=tool_name,
        status=status,
        error_code=error_code,
        details=details or {},
        created_at=datetime(2026, 12, 29, 12, 0, 0, tzinfo=timezone.utc),
    )


def _parse_sse_frames(raw: str) -> list[dict]:
    frames: list[dict] = []
    for block in raw.split("\n\n"):
        if not block.strip():
            continue
        if all(line.startswith(":") for line in block.splitlines()):
            frames.append({"comment": block})
            continue
        frame: dict = {}
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith("id: "):
                frame["id"] = line[4:]
            elif line.startswith("event: "):
                frame["event"] = line[7:]
            elif line.startswith("data: "):
                data_lines.append(line[6:])
        if data_lines:
            frame["data"] = json.loads("\n".join(data_lines))
        frames.append(frame)
    return frames


class TestEventTranslator:
    @pytest.mark.parametrize(
        ("event_type", "node_name", "status", "details", "expected_message"),
        [
            ("execution_claimed", None, "running", {}, "任务已认领，正在准备分析…"),
            (
                "stage_started",
                "state_extract_node",
                "running",
                {},
                "正在理解问题与会话上下文…",
            ),
            (
                "stage_started",
                "planner_node",
                "running",
                {"stage": "planning"},
                "正在规划分析路径…",
            ),
            (
                "stage_started",
                "data_node",
                "running",
                {"stage": "querying_data"},
                "正在查询经营数据库…",
            ),
            (
                "stage_started",
                None,
                "running",
                {"stage": "querying_data"},
                "正在查询经营数据库…",
            ),
            (
                "stage_started",
                "knowledge_node",
                "running",
                {"stage": "retrieving_knowledge"},
                "正在检索相关公司制度文档…",
            ),
            (
                "stage_started",
                None,
                "running",
                {"stage": "searching_docs"},
                "正在检索相关公司制度文档…",
            ),
            (
                "stage_started",
                "reviewer_node",
                "running",
                {"stage": "composing_report"},
                "正在核对数据与引用依据…",
            ),
            (
                "stage_started",
                None,
                "running",
                {"stage": "reviewing"},
                "正在核对数据与引用依据…",
            ),
            (
                "stage_started",
                "saving_result",
                "running",
                {"stage": "saving_result"},
                "正在校验并生成最终结果…",
            ),
            ("node_observation", "data_node", "succeeded", {}, "经营数据查询完成"),
            ("node_observation", "knowledge_node", "succeeded", {}, "相关文档检索完成"),
            (
                "node_observation",
                "reviewer_node",
                "succeeded",
                {},
                "数据与引用核对完成",
            ),
            (
                "execution_transitioned",
                "data_node",
                "retrying",
                {},
                "遇到临时波动，正在自动重试…",
            ),
            ("execution_finished", "saving_result", "completed", {}, "分析已完成"),
            (
                "execution_finished",
                "saving_result",
                "awaiting_review",
                {},
                "已提交人工审核，等待审批",
            ),
            ("execution_finished", "saving_result", "partial", {}, "分析已部分完成"),
            ("execution_finished", "saving_result", "failed", {}, "分析未能完成"),
            ("execution_finished", "saving_result", "cancelled", {}, "分析已取消"),
        ],
    )
    def test_whitelist_translation(
        self,
        event_type: str,
        node_name: str | None,
        status: str | None,
        details: dict,
        expected_message: str,
    ):
        translated = translate_workflow_event(
            _make_event(
                event_id=15,
                event_type=event_type,
                node_name=node_name,
                status=status,
                details=details,
            )
        )
        assert translated is not None
        assert translated.event_id == 15
        assert translated.message == expected_message

    def test_never_leaks_internal_sql_tables_hosts_or_drafts(self):
        sensitive = {
            "sql": "SELECT secret_margin FROM internal_orders_v2 WHERE tenant = 10",
            "host": "postgres://10.0.0.9:5432/business_data",
            "draft": "未核验草稿：华东区疑似虚增收入 999 万",
            "column": "gross_margin_secret",
        }
        translated = translate_workflow_event(
            _make_event(
                event_id=21,
                event_type="stage_started",
                node_name="data_node",
                tool_name="sql_query_internal_orders_v2",
                status="running",
                error_code="psycopg_error_10.0.0.9",
                details=sensitive,
            )
        )
        assert translated is not None
        serialized = json.dumps(translated.to_dict(), ensure_ascii=False)
        for forbidden in (
            "SELECT",
            "secret_margin",
            "internal_orders_v2",
            "10.0.0.9",
            "business_data",
            "未核验草稿",
            "gross_margin_secret",
            "psycopg_error",
        ):
            assert forbidden not in serialized

    @pytest.mark.parametrize(
        ("event_type", "node_name", "status"),
        [
            ("question_facts", "planner", "observed"),
            ("plan_rule_shadow", "planner", "observed"),
            ("context_selected", "planner", "succeeded"),
            ("execution_write_rejected", "saving_result", "rejected"),
            ("checkpoint_resume_rejected", None, "running"),
            ("recovery_invalidation", "data_node", "retrying"),
            ("model_output_reused", "planner_node", "succeeded"),
            ("delivery_exhausted", "reconcile_stranded", "failed"),
            ("stage_started", "unknown_internal_node", "running"),
            ("execution_finished", "saving_result", "unknown_status"),
        ],
    )
    def test_unknown_or_internal_events_are_ignored(
        self, event_type: str, node_name: str | None, status: str | None
    ):
        assert (
            translate_workflow_event(
                _make_event(
                    event_type=event_type,
                    node_name=node_name,
                    status=status,
                )
            )
            is None
        )

    def test_terminal_status_fallback(self):
        assert translate_terminal_status("completed") == "分析已完成"
        assert translate_terminal_status("nonexistent") == "分析已结束"
        assert {
            "completed",
            "failed",
            "cancelled",
            "partial",
            "awaiting_review",
        } <= TERMINAL_TASK_STATUSES


class TestAfterCommitWakeup:
    def test_wakeup_publishes_only_after_commit_and_not_on_rollback(self):
        engine = create_engine("sqlite:///:memory:")
        SessionFactory = sessionmaker(bind=engine)
        published: list[int] = []

        with patch(
            "app.modules.workflow.lifecycle.sse_stream.publish_task_event_wakeup",
            side_effect=lambda tid, **_: published.append(tid) or True,
        ):
            db = SessionFactory()
            try:
                db.execute(text("SELECT 1"))
                register_after_commit_wakeup(db, 101)
                register_after_commit_wakeup(db, 101)
                assert published == []  # not published before commit

                db.rollback()
                assert published == []  # discarded on rollback

                db.execute(text("SELECT 1"))
                register_after_commit_wakeup(db, 202)
                register_after_commit_wakeup(db, 203)
                assert published == []

                db.commit()
                assert published == [202, 203]
            finally:
                db.close()

    def test_publish_wakeup_swallows_redis_connection_errors(self):
        assert publish_task_event_wakeup(99, redis_url="redis://127.0.0.1:1/0") is False


class TestSseStream:
    def test_replay_after_last_event_id_and_auto_close_on_terminal(self):
        all_events = [
            TranslatedProgressEvent(
                event_id=10,
                event_type="stage_started",
                stage="planning",
                status="running",
                message="正在规划分析路径…",
                created_at="2026-12-29T12:00:00+00:00",
                terminal=False,
            ),
            TranslatedProgressEvent(
                event_id=11,
                event_type="stage_started",
                stage="querying_data",
                status="running",
                message="正在查询经营数据库…",
                created_at="2026-12-29T12:00:01+00:00",
                terminal=False,
            ),
            TranslatedProgressEvent(
                event_id=12,
                event_type="task_finished",
                stage="completed",
                status="completed",
                message="分析已完成",
                created_at="2026-12-29T12:00:02+00:00",
                terminal=True,
            ),
        ]

        def fake_loader(company_id: int, task_id: int, after_id: int) -> TaskEventBatch:
            assert company_id == 10
            assert task_id == 42
            missed = [ev for ev in all_events if ev.event_id > after_id]
            cursor = max([after_id, *(ev.event_id for ev in missed)])
            return TaskEventBatch(
                events=missed,
                cursor_event_id=cursor,
                task_status="completed",
            )

        async def collect() -> str:
            chunks: list[str] = []
            async for chunk in stream_task_progress(
                company_id=10,
                task_id=42,
                after_event_id=10,
                load_events=fake_loader,
                redis_url="",
            ):
                chunks.append(chunk)
            return "".join(chunks)

        frames = _parse_sse_frames(asyncio.run(collect()))
        progress_frames = [f for f in frames if f.get("event") == "progress"]
        assert [f["id"] for f in progress_frames] == ["11", "12"]
        assert progress_frames[0]["data"]["message"] == "正在查询经营数据库…"
        assert frames[-1]["event"] == "done"
        assert frames[-1]["data"]["status"] == "completed"

    def test_degrades_to_db_polling_and_emits_keepalive_when_redis_unavailable(self):
        call_count = 0

        def fake_loader(company_id: int, task_id: int, after_id: int) -> TaskEventBatch:
            nonlocal call_count
            call_count += 1
            if call_count < 3:
                return TaskEventBatch(
                    events=[],
                    cursor_event_id=after_id,
                    task_status="running",
                )
            ev = TranslatedProgressEvent(
                event_id=50,
                event_type="task_finished",
                stage="completed",
                status="completed",
                message="分析已完成",
                created_at="2026-12-29T12:00:05+00:00",
                terminal=True,
            )
            return TaskEventBatch(
                events=[ev],
                cursor_event_id=50,
                task_status="completed",
            )

        async def collect() -> str:
            chunks: list[str] = []
            async for chunk in stream_task_progress(
                company_id=10,
                task_id=42,
                after_event_id=0,
                heartbeat_seconds=0.05,
                poll_interval_seconds=0.05,
                load_events=fake_loader,
                redis_url="redis://127.0.0.1:1/0",
            ):
                chunks.append(chunk)
            return "".join(chunks)

        frames = _parse_sse_frames(asyncio.run(collect()))
        assert any("comment" in f and ": keepalive" in f["comment"] for f in frames)
        assert any(f.get("event") == "progress" and f.get("id") == "50" for f in frames)
        assert frames[-1]["event"] == "done"


class TestSseEndpointAuthAndTenantIsolation:
    def test_cursor_precedence(self):
        assert _parse_cursor("25", 10) == 25
        assert _parse_cursor("invalid", 10) == 10
        assert _parse_cursor(None, 10) == 10
        assert _parse_cursor(None, None) == 0

    def test_unauthenticated_request_is_rejected(self):
        client = TestClient(app)
        response = client.get("/conversations/1/tasks/42/events")
        assert response.status_code == 401

    def test_cross_tenant_or_missing_task_returns_404(self):
        fake_ctx = SimpleNamespace(
            user=SimpleNamespace(id=1),
            company=SimpleNamespace(id=10),
            membership=SimpleNamespace(role="analyst"),
        )
        app.dependency_overrides[get_current_company_context] = lambda: fake_ctx
        try:
            with patch(
                "app.modules.workflow.sse_api.get_conversation_task_service",
                return_value=None,
            ):
                client = TestClient(app)
                response = client.get("/conversations/1/tasks/999/events")
                assert response.status_code == 404
        finally:
            app.dependency_overrides.pop(get_current_company_context, None)

    def test_authorized_client_receives_sse_stream_with_last_event_id(self):
        fake_ctx = SimpleNamespace(
            user=SimpleNamespace(id=1),
            company=SimpleNamespace(id=10),
            membership=SimpleNamespace(role="analyst"),
        )
        fake_task = SimpleNamespace(id=42, company_id=10, conversation_id=1)
        captured_cursor: list[int] = []

        async def fake_stream(**kwargs):
            captured_cursor.append(kwargs["after_event_id"])
            yield 'id: 31\nevent: progress\ndata: {"event_id":31,"type":"stage_started","stage":"querying_data","status":"running","message":"正在查询经营数据库…","created_at":null,"terminal":false}\n\n'
            yield 'event: done\ndata: {"task_id":42,"status":"completed","message":"分析已完成"}\n\n'

        app.dependency_overrides[get_current_company_context] = lambda: fake_ctx
        try:
            with (
                patch(
                    "app.modules.workflow.sse_api.get_conversation_task_service",
                    return_value=fake_task,
                ),
                patch(
                    "app.modules.workflow.sse_api.stream_task_progress",
                    side_effect=fake_stream,
                ),
            ):
                client = TestClient(app)
                response = client.get(
                    "/conversations/1/tasks/42/events",
                    headers={"Last-Event-ID": "30"},
                )
                assert response.status_code == 200
                assert response.headers["content-type"].startswith("text/event-stream")
                assert response.headers["cache-control"] == "no-cache"
                assert response.headers["x-accel-buffering"] == "no"
                assert captured_cursor == [30]
                frames = _parse_sse_frames(response.text)
                assert frames[0]["id"] == "31"
                assert frames[0]["data"]["message"] == "正在查询经营数据库…"
                assert frames[1]["event"] == "done"
        finally:
            app.dependency_overrides.pop(get_current_company_context, None)


def test_stream_holds_no_pool_connection_after_authorization() -> None:
    engine = create_engine(
        "sqlite://", poolclass=QueuePool, connect_args={"check_same_thread": False}
    )
    factory = sessionmaker(bind=engine)

    def _db():
        with factory() as db:
            yield db

    def _context(db: Session = Depends(get_db)):
        db.execute(text("SELECT 1"))  # authorization checks out a connection
        return SimpleNamespace(
            user=SimpleNamespace(id=1), company=SimpleNamespace(id=10)
        )

    def _task(db: Session, **_kwargs):
        db.execute(text("SELECT 1"))
        return SimpleNamespace(id=42)

    async def _stream(**_kwargs):
        yield f"held={engine.pool.checkedout()}"

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_current_company_context] = _context
    try:
        with (
            patch("app.modules.workflow.sse_api.get_conversation_task_service", _task),
            patch("app.modules.workflow.sse_api.stream_task_progress", _stream),
        ):
            response = TestClient(app).get("/conversations/1/tasks/42/events")
        assert response.text == "held=0"
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_requeued_task_is_not_ended_by_its_old_terminal_event() -> None:
    old = TranslatedProgressEvent(
        event_id=5,
        event_type="status_changed",
        stage=None,
        status="waiting_user",
        message="等待你确认后续操作",
        created_at=None,
        terminal=True,
    )
    statuses = iter(["queued", "running", "completed"])

    def loader(company_id: int, task_id: int, after_id: int) -> TaskEventBatch:
        events = [old] if after_id < 5 else []
        return TaskEventBatch(events, max(after_id, 5), next(statuses))

    async def collect() -> str:
        stream = stream_task_progress(
            company_id=10,
            task_id=42,
            poll_interval_seconds=0.01,
            load_events=loader,
            redis_url="",
        )
        return "".join([chunk async for chunk in stream])

    frames = _parse_sse_frames(asyncio.run(collect()))
    assert [f["event"] for f in frames] == ["progress", "done"]
    assert frames[-1]["data"]["status"] == "completed"
    assert next(statuses, None) is None  # it kept reading until the task ended


def test_task_status_is_read_before_events() -> None:
    """Events committed with a terminal status must not be missed."""
    reads: list[str] = []
    db = MagicMock()

    def _query(entity):
        reads.append("events" if entity is WorkflowEvent else "status")
        return MagicMock()

    db.query.side_effect = _query
    with patch("app.modules.workflow.lifecycle.sse_stream.set_tenant_scope"):
        load_task_events_after(10, 42, 0, session_factory=lambda: db)
    assert reads == ["status", "events"]


def test_progress_streams_are_capped_per_user_and_slots_are_returned() -> None:
    context = SimpleNamespace(
        user=SimpleNamespace(id=77), company=SimpleNamespace(id=10)
    )
    open_now: list[int] = []

    async def _stream(**_kwargs):
        open_now.append(sse_api._open_streams[77])
        yield ": ok\n\n"

    app.dependency_overrides[get_current_company_context] = lambda: context
    try:
        with (
            patch(
                "app.modules.workflow.sse_api.get_conversation_task_service",
                return_value=SimpleNamespace(id=42),
            ),
            patch("app.modules.workflow.sse_api.stream_task_progress", _stream),
        ):
            client = TestClient(app)
            url = "/conversations/1/tasks/42/events"
            sse_api._open_streams[77] = sse_api.MAX_STREAMS_PER_USER
            assert client.get(url).status_code == 429
            sse_api._open_streams[77] -= 1
            assert client.get(url).status_code == 200
            assert open_now == [sse_api.MAX_STREAMS_PER_USER]
            assert sse_api._open_streams[77] == sse_api.MAX_STREAMS_PER_USER - 1
    finally:
        sse_api._open_streams.pop(77, None)
        app.dependency_overrides.clear()
