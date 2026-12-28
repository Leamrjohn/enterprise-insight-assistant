"""Integration tests for POST /conversations/{id}/messages Idempotency-Key."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier, Event
from time import monotonic, sleep
from uuid import uuid4

import app.modules.conversations.api as conversations_api
import app.modules.conversations.service as conversation_service
import app.modules.workflow.repository as workflow_repository
import pytest
from app.core.settings import get_settings
from app.db.clock import database_now
from app.db.session import SessionLocal, set_tenant_scope
from app.main import app
from app.modules.conversations.idempotency import (
    _IDEMPOTENCY_LOCK_NAMESPACE,
    _lock_key,
)
from app.modules.conversations.models import (
    Conversation,
    ConversationMessage,
    ConversationMessageIdempotencyRecord,
)
from app.modules.documents.models import Documents
from app.modules.identity.authentication import get_current_user
from app.modules.identity.models import User
from app.modules.organizations.access import CurrentCompanyContext
from app.modules.organizations.models import (
    BusinessDataSource,
    Company,
    CompanyMember,
    SchemaSnapshot,
)
from app.modules.workflow.delivery.outbox_models import AnalysisTaskOutboxEvent
from app.modules.workflow.models import AnalysisTask
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session
from tests.integration.conversations.test_conversations import (
    _setup_company_data_source,
)
from tests.integration.conversations.test_unreviewed_report_repro import (
    SECRET,
    _hold,
)

pytestmark = pytest.mark.usefixtures("platform_admin")


def _create_company_conversation(
    client: TestClient,
    db_session: Session,
    user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[int, int, list[int]]:
    source_id = _setup_company_data_source(client, db_session, user)
    conversation_id = client.post(
        "/conversations", json={"title": "幂等测试会话", "data_source_id": source_id}
    ).json()["id"]
    published_events: list[int] = []
    monkeypatch.setattr(
        conversations_api,
        "publish_analysis_task_event",
        lambda db, *, event_id: published_events.append(event_id) or True,
    )
    return source_id, conversation_id, published_events


def test_send_message_with_idempotency_key_creates_once_and_replays_200(
    client: TestClient,
    db_session: Session,
    test_user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, conversation_id, published_events = _create_company_conversation(
        client, db_session, test_user, monkeypatch
    )
    conversation = db_session.get(Conversation, conversation_id)
    assert conversation is not None and conversation.company_id is not None

    retired_doc = Documents(
        name="旧手册.txt",
        content="旧规则",
        source="manual",
        status="completed",
        min_view_role="any",
        uploaded_by_user_id=test_user.id,
        company_id=conversation.company_id,
        retired_at=database_now(db_session),
    )
    live_doc = Documents(
        name="新手册.txt",
        content="新规则",
        source="manual",
        status="completed",
        min_view_role="any",
        uploaded_by_user_id=test_user.id,
        company_id=conversation.company_id,
    )
    db_session.add_all((retired_doc, live_doc))
    db_session.flush()

    key = f"msg-{uuid4().hex}"
    first = client.post(
        f"/conversations/{conversation_id}/messages",
        headers={"Idempotency-Key": key},
        json={
            "content": "华东区 6 月销售额是多少？",
            "document_ids": [live_doc.id, retired_doc.id],
        },
    )
    assert first.status_code == 202
    first_body = first.json()

    replay = client.post(
        f"/conversations/{conversation_id}/messages",
        headers={"Idempotency-Key": f"  {key}  "},
        json={
            "content": "华东区 6 月销售额是多少？",
            "document_ids": [retired_doc.id, live_doc.id],
        },
    )
    assert replay.status_code == 200
    assert replay.headers.get("Idempotency-Replayed") == "true"
    replay_body = replay.json()

    assert replay_body["task_id"] == first_body["task_id"]
    assert replay_body["user_message"]["id"] == first_body["user_message"]["id"]
    assert (
        replay_body["assistant_message"]["id"] == first_body["assistant_message"]["id"]
    )
    assert replay_body["excluded_documents"] == [
        {"id": retired_doc.id, "name": "旧手册.txt"}
    ]
    assert len(published_events) == 1
    assert db_session.query(AnalysisTask).count() == 1
    assert db_session.query(ConversationMessage).count() == 2
    assert db_session.query(AnalysisTaskOutboxEvent).count() == 1
    assert db_session.query(ConversationMessageIdempotencyRecord).count() == 1


def test_send_message_idempotency_conflict_and_cross_conversation_409(
    client: TestClient,
    db_session: Session,
    test_user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_id, conv_a, _ = _create_company_conversation(
        client, db_session, test_user, monkeypatch
    )
    conv_b = client.post(
        "/conversations", json={"title": "另一个会话", "data_source_id": source_id}
    ).json()["id"]

    key = f"conflict-{uuid4().hex}"
    created = client.post(
        f"/conversations/{conv_a}/messages",
        headers={"Idempotency-Key": key},
        json={"content": "问题一"},
    )
    assert created.status_code == 202

    changed_content = client.post(
        f"/conversations/{conv_a}/messages",
        headers={"Idempotency-Key": key},
        json={"content": "问题二"},
    )
    assert changed_content.status_code == 409
    assert changed_content.json()["code"] == "idempotency_key_conflict"

    other_conv = client.post(
        f"/conversations/{conv_b}/messages",
        headers={"Idempotency-Key": key},
        json={"content": "问题一"},
    )
    assert other_conv.status_code == 409
    assert other_conv.json()["code"] == "idempotency_key_conflict"
    assert db_session.query(AnalysisTask).count() == 1


@pytest.mark.parametrize("bad_key", ["", "   ", "x" * 129])
def test_send_message_invalid_idempotency_key_returns_unified_422(
    client: TestClient,
    db_session: Session,
    test_user: User,
    monkeypatch: pytest.MonkeyPatch,
    bad_key: str,
) -> None:
    _, conversation_id, _ = _create_company_conversation(
        client, db_session, test_user, monkeypatch
    )
    resp = client.post(
        f"/conversations/{conversation_id}/messages",
        headers={"Idempotency-Key": bad_key},
        json={"content": "测试问题"},
    )
    assert resp.status_code == 422
    body = resp.json()
    assert body["code"] == "invalid_idempotency_key"
    assert "Idempotency-Key" in body["message"]


def test_send_message_failed_request_does_not_occupy_idempotency_key(
    client: TestClient,
    db_session: Session,
    test_user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, conversation_id, _ = _create_company_conversation(
        client, db_session, test_user, monkeypatch
    )
    key = f"retry-after-err-{uuid4().hex}"

    refused = client.post(
        f"/conversations/{conversation_id}/messages",
        headers={"Idempotency-Key": key},
        json={"content": "问文档", "document_ids": [999_999_999]},
    )
    assert refused.status_code == 422

    accepted = client.post(
        f"/conversations/{conversation_id}/messages",
        headers={"Idempotency-Key": key},
        json={"content": "问经营数据"},
    )
    assert accepted.status_code == 202
    assert db_session.query(AnalysisTask).count() == 1


def test_send_message_expired_idempotency_key_updates_in_place_without_delete(
    client: TestClient,
    db_session: Session,
    test_user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, conversation_id, _ = _create_company_conversation(
        client, db_session, test_user, monkeypatch
    )
    key = f"expired-{uuid4().hex}"
    first = client.post(
        f"/conversations/{conversation_id}/messages",
        headers={"Idempotency-Key": key},
        json={"content": "第一次提问"},
    )
    assert first.status_code == 202

    record = db_session.query(ConversationMessageIdempotencyRecord).one()
    record.expires_at = database_now(db_session) - timedelta(seconds=10)
    db_session.flush()

    second = client.post(
        f"/conversations/{conversation_id}/messages",
        headers={"Idempotency-Key": key},
        json={"content": "过期后新提问"},
    )
    assert second.status_code == 202
    assert second.json()["task_id"] != first.json()["task_id"]
    assert db_session.query(ConversationMessageIdempotencyRecord).count() == 1
    db_session.refresh(record)
    assert record.task_id == second.json()["task_id"]


def test_send_message_user_scope_isolation(
    client: TestClient,
    db_session: Session,
    test_user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_id, conv_1, _ = _create_company_conversation(
        client, db_session, test_user, monkeypatch
    )
    conv_1_row = db_session.get(Conversation, conv_1)
    assert conv_1_row is not None and conv_1_row.company_id is not None

    other_user = User(name="analyst-2", api_key=f"other-{uuid4().hex}")
    db_session.add(other_user)
    db_session.flush()
    db_session.add(
        CompanyMember(
            company_id=conv_1_row.company_id,
            user_id=other_user.id,
            role="analyst",
            status="approved",
        )
    )
    db_session.flush()

    key = f"shared-uuid-{uuid4().hex}"
    first = client.post(
        f"/conversations/{conv_1}/messages",
        headers={"Idempotency-Key": key},
        json={"content": "用户1的问题"},
    )
    assert first.status_code == 202

    app.dependency_overrides[get_current_user] = lambda: other_user
    try:
        conv_2 = client.post(
            "/conversations", json={"title": "用户2会话", "data_source_id": source_id}
        ).json()["id"]
        second = client.post(
            f"/conversations/{conv_2}/messages",
            headers={"Idempotency-Key": key},
            json={"content": "用户2的问题"},
        )
        assert second.status_code == 202
        assert second.json()["task_id"] != first.json()["task_id"]
    finally:
        app.dependency_overrides[get_current_user] = lambda: test_user


def _setup_real_pg_scope() -> dict[str, int]:
    suffix = uuid4().hex
    setup = SessionLocal()
    try:
        user = User(name=f"idem-race-{suffix}", api_key=f"idem-race-{suffix}")
        company = Company(name=f"idem-company-{suffix}")
        setup.add_all((user, company))
        setup.flush()
        set_tenant_scope(setup, company.id)
        member = CompanyMember(
            company_id=company.id,
            user_id=user.id,
            role="analyst",
            status="approved",
        )
        source = BusinessDataSource(
            company_id=company.id,
            name="business-db",
            connection_config={"host": "db", "database": "business", "user": "ro"},
            credential_env_var="BUSINESS_DATABASE_PASSWORD",
        )
        setup.add_all((member, source))
        setup.flush()
        snapshot = SchemaSnapshot(
            company_id=company.id,
            data_source_id=source.id,
            fingerprint="a" * 64,
            catalog={"tables": {}},
            discovered_by_user_id=user.id,
        )
        setup.add(snapshot)
        setup.flush()
        source.active_schema_snapshot_id = snapshot.id
        source.status = "ready"
        conversation = Conversation(
            user_id=user.id,
            company_id=company.id,
            data_source_id=source.id,
            title="并发双击测试会话",
        )
        setup.add(conversation)
        setup.commit()
        return {
            "user_id": user.id,
            "company_id": company.id,
            "source_id": source.id,
            "snapshot_id": snapshot.id,
            "conversation_id": conversation.id,
        }
    finally:
        setup.close()


def _cleanup_real_pg_scope(ids: dict[str, int]) -> None:
    cleanup = SessionLocal()
    try:
        set_tenant_scope(cleanup, ids["company_id"])
        cleanup.query(ConversationMessageIdempotencyRecord).filter(
            ConversationMessageIdempotencyRecord.company_id == ids["company_id"]
        ).delete()
        task_ids = [
            row[0]
            for row in cleanup.query(AnalysisTask.id)
            .filter(AnalysisTask.company_id == ids["company_id"])
            .all()
        ]
        if task_ids:
            cleanup.query(AnalysisTaskOutboxEvent).filter(
                AnalysisTaskOutboxEvent.task_id.in_(task_ids)
            ).delete(synchronize_session=False)
        cleanup.query(ConversationMessage).filter(
            ConversationMessage.conversation_id == ids["conversation_id"]
        ).delete()
        cleanup.query(AnalysisTask).filter(
            AnalysisTask.company_id == ids["company_id"]
        ).delete()
        cleanup.query(Conversation).filter(
            Conversation.id == ids["conversation_id"]
        ).delete()
        source = cleanup.get(BusinessDataSource, ids["source_id"])
        if source is not None:
            source.active_schema_snapshot_id = None
            cleanup.flush()
        cleanup.query(SchemaSnapshot).filter(
            SchemaSnapshot.id == ids["snapshot_id"]
        ).delete()
        cleanup.query(BusinessDataSource).filter(
            BusinessDataSource.id == ids["source_id"]
        ).delete()
        cleanup.query(CompanyMember).filter(
            CompanyMember.company_id == ids["company_id"]
        ).delete()
        cleanup.query(Company).filter(Company.id == ids["company_id"]).delete()
        cleanup.query(User).filter(User.id == ids["user_id"]).delete()
        cleanup.commit()
    finally:
        cleanup.close()


def _build_context(db: Session, ids: dict[str, int]) -> CurrentCompanyContext:
    set_tenant_scope(db, ids["company_id"])
    user = db.get(User, ids["user_id"])
    company = db.get(Company, ids["company_id"])
    member = (
        db.query(CompanyMember)
        .filter(
            CompanyMember.company_id == ids["company_id"],
            CompanyMember.user_id == ids["user_id"],
        )
        .one()
    )
    assert user is not None and company is not None
    return CurrentCompanyContext(user=user, company=company, membership=member)


def test_concurrent_double_click_at_last_admission_slot_with_real_postgres(
    migrated_test_database: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two real PG sessions racing with 1 inflight slot left: one 202, one 200 replay, never 429."""
    ids = _setup_real_pg_scope()
    setup = SessionLocal()
    try:
        # Occupy 1 of 2 allowed company inflight slots before the double-click.
        setup.add(
            AnalysisTask(
                user_id=ids["user_id"],
                company_id=ids["company_id"],
                data_source_id=ids["source_id"],
                schema_snapshot_id=ids["snapshot_id"],
                conversation_id=ids["conversation_id"],
                question="已占用名额的在途任务",
                status="queued",
                stage="queued",
            )
        )
        setup.commit()
    finally:
        setup.close()

    settings = get_settings().model_copy(
        update={
            "analysis_task_company_inflight_limit": 2,
            "analysis_task_global_inflight_limit": 100,
        }
    )
    monkeypatch.setattr(workflow_repository, "get_settings", lambda: settings)

    key = f"pg-race-{uuid4().hex}"
    lock_objid = _lock_key(
        company_id=ids["company_id"], user_id=ids["user_id"], idempotency_key=key
    )
    first_paused = Event()
    release_first = Event()
    real_create_event = conversation_service.create_analysis_task_event

    def pause_after_admit(db: Session, *, task_id: int):
        event = real_create_event(db, task_id=task_id)
        if not first_paused.is_set():
            first_paused.set()
            assert release_first.wait(timeout=10)
        return event

    monkeypatch.setattr(
        conversation_service, "create_analysis_task_event", pause_after_admit
    )

    def run_request() -> tuple[int, bool]:
        db = SessionLocal()
        try:
            ctx = _build_context(db, ids)
            bundle = conversation_service.create_conversation_task_service(
                db,
                conversation_id=ids["conversation_id"],
                context=ctx,
                content="只剩一个名额时的并发双击",
                idempotency_key=key,
            )
            assert bundle is not None
            return bundle.task.id, bundle.replayed
        finally:
            db.close()

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            future_a = pool.submit(run_request)
            assert first_paused.wait(timeout=10)

            future_b = pool.submit(run_request)
            watcher = SessionLocal()
            try:
                deadline = monotonic() + 5.0
                waiting = 0
                while monotonic() < deadline:
                    waiting = watcher.execute(
                        text(
                            "SELECT count(*) FROM pg_locks "
                            "WHERE locktype = 'advisory' "
                            "AND NOT granted "
                            "AND classid = :ns AND objid = :objid"
                        ),
                        {"ns": _IDEMPOTENCY_LOCK_NAMESPACE, "objid": lock_objid},
                    ).scalar_one()
                    if waiting >= 1:
                        break
                    sleep(0.02)
                assert waiting >= 1, "expected session B to wait on advisory lock"
            finally:
                watcher.close()
                release_first.set()

            task_a, replayed_a = future_a.result(timeout=10)
            task_b, replayed_b = future_b.result(timeout=10)

        assert task_a == task_b
        assert sorted((replayed_a, replayed_b)) == [False, True]

        verify = SessionLocal()
        try:
            # Forced RLS hides rows until tenant scope is set.
            assert verify.query(ConversationMessageIdempotencyRecord).count() == 0
            set_tenant_scope(verify, ids["company_id"])
            tasks_count = (
                verify.query(AnalysisTask)
                .filter(AnalysisTask.company_id == ids["company_id"])
                .count()
            )
            records_count = (
                verify.query(ConversationMessageIdempotencyRecord)
                .filter(
                    ConversationMessageIdempotencyRecord.company_id == ids["company_id"]
                )
                .count()
            )
            assert tasks_count == 2  # 1 pre-existing + 1 created by double-click
            assert records_count == 1
        finally:
            verify.close()
    finally:
        release_first.set()
        _cleanup_real_pg_scope(ids)


def test_unique_constraint_fallback_replays_200_when_advisory_lock_bypassed(
    migrated_test_database: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bypass advisory lock so both sessions miss initial lookup and hit unique constraint."""
    ids = _setup_real_pg_scope()
    monkeypatch.setattr(
        conversation_service,
        "acquire_idempotency_lock",
        lambda db, *, company_id, user_id, idempotency_key: None,
    )

    lookup_barrier = Barrier(2)
    real_get_record = conversation_service.get_message_idempotency_record

    def sync_initial_lookup(
        db: Session, *, company_id: int, user_id: int, idempotency_key: str
    ):
        found = real_get_record(
            db, company_id=company_id, user_id=user_id, idempotency_key=idempotency_key
        )
        if found is None:
            lookup_barrier.wait(timeout=10)
        return found

    monkeypatch.setattr(
        conversation_service, "get_message_idempotency_record", sync_initial_lookup
    )

    constraint_checks: list[bool] = []
    real_check = conversation_service.is_idempotency_constraint_error

    def spy_constraint_check(exc) -> bool:
        matched = real_check(exc)
        constraint_checks.append(matched)
        return matched

    monkeypatch.setattr(
        conversation_service, "is_idempotency_constraint_error", spy_constraint_check
    )

    key = f"fallback-race-{uuid4().hex}"

    def run_request() -> tuple[int, bool]:
        db = SessionLocal()
        try:
            ctx = _build_context(db, ids)
            bundle = conversation_service.create_conversation_task_service(
                db,
                conversation_id=ids["conversation_id"],
                context=ctx,
                content="唯一约束兜底验证",
                idempotency_key=key,
            )
            assert bundle is not None
            return bundle.task.id, bundle.replayed
        finally:
            db.close()

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            future_a = pool.submit(run_request)
            future_b = pool.submit(run_request)
            task_a, replayed_a = future_a.result(timeout=10)
            task_b, replayed_b = future_b.result(timeout=10)

        assert task_a == task_b
        assert sorted((replayed_a, replayed_b)) == [False, True]
        assert constraint_checks == [True]
    finally:
        _cleanup_real_pg_scope(ids)


def test_send_message_replay_hides_unreviewed_report_draft(
    client: TestClient,
    db_session: Session,
    test_user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, conversation_id, _ = _create_company_conversation(
        client, db_session, test_user, monkeypatch
    )
    key = f"held-replay-{uuid4().hex}"
    created = client.post(
        f"/conversations/{conversation_id}/messages",
        headers={"Idempotency-Key": key},
        json={"content": "为什么8月销售额下降？"},
    )
    assert created.status_code == 202
    created_body = created.json()

    task = db_session.get(AnalysisTask, created_body["task_id"])
    assistant_msg = db_session.get(
        ConversationMessage, created_body["assistant_message"]["id"]
    )
    assert task is not None and assistant_msg is not None
    _hold(db_session, task, assistant_msg)

    replay = client.post(
        f"/conversations/{conversation_id}/messages",
        headers={"Idempotency-Key": key},
        json={"content": "为什么8月销售额下降？"},
    )
    assert replay.status_code == 200
    assert SECRET not in replay.text
    assert replay.json()["assistant_message"]["content"] != SECRET
    # DB row stays intact; only the serialized response masks the held draft.
    db_session.refresh(assistant_msg)
    assert assistant_msg.content == SECRET
