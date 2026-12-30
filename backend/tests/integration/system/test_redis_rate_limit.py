"""Integration tests against real Redis for fixed-window bucketed rate limiting."""

from __future__ import annotations

import socket
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import app.modules.conversations.api as conversations_api
import pytest
from app.core import middleware, rate_limit
from app.core.config.settings import get_settings
from app.db.session import set_tenant_scope
from app.modules.identity.models import User
from app.modules.organizations.models import (
    BusinessDataSource,
    Company,
    CompanyMember,
    SchemaSnapshot,
)
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from redis import Redis
from sqlalchemy.orm import Session


@pytest.fixture
def real_redis_prefix() -> str:
    prefix = f"test:rl:{uuid4().hex}:"
    client = Redis.from_url(get_settings().redis_url)
    try:
        assert client.ping() is True
        yield prefix
    finally:
        keys = client.keys(f"{prefix}*")
        if keys:
            client.delete(*keys)
        client.close()


def test_real_redis_concurrent_burst_never_exceeds_limit(
    real_redis_prefix: str,
) -> None:
    backend = rate_limit.RedisRateLimitBackend(
        key_prefix=real_redis_prefix, clock=lambda: 1_700_000_000.0
    )
    try:

        def hit(_: int) -> bool:
            return backend.consume(
                "rl:write:ip:203.0.113.10", limit=10, window_seconds=60
            ).allowed

        with ThreadPoolExecutor(max_workers=16) as pool:
            results = list(pool.map(hit, range(40)))

        assert sum(results) == 10
        assert results.count(False) == 30
    finally:
        backend.close()


def test_real_redis_fixed_window_expires_and_resets(
    real_redis_prefix: str,
) -> None:
    backend = rate_limit.RedisRateLimitBackend(key_prefix=real_redis_prefix)
    redis_client = Redis.from_url(get_settings().redis_url)
    try:
        # Start early in a 2-second bucket so the 3 probes share one window.
        while time.time() % 2 > 1.2:
            time.sleep(0.05)
        first = backend.consume("rl:write:ip:203.0.113.11", limit=2, window_seconds=2)
        second = backend.consume("rl:write:ip:203.0.113.11", limit=2, window_seconds=2)
        blocked = backend.consume("rl:write:ip:203.0.113.11", limit=2, window_seconds=2)

        assert first.allowed is True
        assert second.allowed is True
        assert blocked.allowed is False
        assert blocked.retry_after >= 1
        assert redis_client.ttl(first.window_key) > 0

        time.sleep(2.1)

        after_reset = backend.consume(
            "rl:write:ip:203.0.113.11", limit=2, window_seconds=2
        )
        assert after_reset.allowed is True
        assert after_reset.count == 1
    finally:
        backend.close()
        redis_client.close()


def test_real_redis_multiple_clients_share_counters_and_login_guard(
    real_redis_prefix: str,
) -> None:
    worker_a = rate_limit.RedisRateLimitBackend(
        key_prefix=real_redis_prefix, clock=lambda: 1_700_000_000.0
    )
    worker_b = rate_limit.RedisRateLimitBackend(
        key_prefix=real_redis_prefix, clock=lambda: 1_700_000_000.0
    )
    try:
        assert worker_a.consume("rl:write:user:7", limit=4, window_seconds=60).allowed
        assert worker_b.consume("rl:write:user:7", limit=4, window_seconds=60).allowed
        assert worker_a.consume("rl:write:user:7", limit=4, window_seconds=60).allowed
        assert worker_b.consume("rl:write:user:7", limit=4, window_seconds=60).allowed
        denied = worker_a.consume("rl:write:user:7", limit=4, window_seconds=60)
        assert denied.allowed is False

        # Login guard reservation + refund across separate backend instances.
        app = FastAPI()
        app.middleware("http")(middleware.request_context_middleware)

        @app.post("/auth/login")
        def login(body: dict):
            if body.get("password") != "right":
                raise HTTPException(status_code=401)
            return {"ok": True}

        rate_limit.set_rate_limit_backend(worker_a)
        with TestClient(app) as client_a:
            for _ in range(5):
                assert (
                    client_a.post("/auth/login", json={"password": "wrong"}).status_code
                    == 401
                )
            assert (
                client_a.post("/auth/login", json={"password": "right"}).status_code
                == 200
            )

        rate_limit.set_rate_limit_backend(worker_b)
        with TestClient(app) as client_b:
            for _ in range(5):
                assert (
                    client_b.post("/auth/login", json={"password": "wrong"}).status_code
                    == 401
                )
            assert (
                client_b.post("/auth/login", json={"password": "right"}).status_code
                == 429
            )
    finally:
        worker_a.close()
        worker_b.close()


def test_real_redis_outage_cooldown_fallback_and_recovery(
    real_redis_prefix: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        unused_port = sock.getsockname()[1]

    warnings: list[str] = []
    monkeypatch.setattr(
        rate_limit.logger,
        "warning",
        lambda msg, *args: warnings.append(msg % args if args else msg),
    )
    unreachable_url = f"redis://127.0.0.1:{unused_port}/0"
    now_mono = {"t": 100.0}
    backend = rate_limit.RedisRateLimitBackend(
        redis_url=unreachable_url,
        cooldown_seconds=5.0,
        key_prefix=real_redis_prefix,
        monotonic=lambda: now_mono["t"],
    )
    try:
        # Unreachable Redis triggers cooldown + local fallback enforcement.
        d1 = backend.consume("rl:write:ip:198.51.100.2", limit=2, window_seconds=60)
        assert d1.allowed is True

        # Inside cooldown window: fast local enforcement without waiting on Redis socket.
        started = time.monotonic()
        now_mono["t"] = 102.0
        d2 = backend.consume("rl:write:ip:198.51.100.2", limit=2, window_seconds=60)
        d3 = backend.consume("rl:write:ip:198.51.100.2", limit=2, window_seconds=60)
        elapsed = time.monotonic() - started
        assert d2.allowed is True
        assert d3.allowed is False
        assert elapsed < 0.1

        # Point client back to live Redis and advance past cooldown.
        backend.close()
        backend._redis_url = get_settings().redis_url
        now_mono["t"] = 106.0
        recovered = backend.consume(
            "rl:write:ip:198.51.100.2", limit=2, window_seconds=60
        )
        assert recovered.allowed is True
        assert recovered.count == 1

        assert any("cooling down" in msg for msg in warnings)
        assert any("recovered" in msg and "reset" in msg for msg in warnings)
    finally:
        backend.close()


def test_real_redis_company_analysis_rate_limit_end_to_end(
    client: TestClient,
    db_session: Session,
    test_user: User,
    real_redis_prefix: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    company = Company(name=f"rl-company-{uuid4().hex}")
    db_session.add(company)
    db_session.flush()
    db_session.add(
        CompanyMember(
            company_id=company.id,
            user_id=test_user.id,
            role="analyst",
            status="approved",
        )
    )
    set_tenant_scope(db_session, company.id)
    source = BusinessDataSource(
        company_id=company.id,
        name="rl-business-db",
        connection_config={"host": "db", "database": "business", "user": "readonly"},
        credential_env_var="BUSINESS_DATABASE_PASSWORD",
    )
    db_session.add(source)
    db_session.flush()
    snapshot = SchemaSnapshot(
        company_id=company.id,
        data_source_id=source.id,
        fingerprint="a" * 64,
        catalog={"tables": {}},
        discovered_by_user_id=test_user.id,
    )
    db_session.add(snapshot)
    db_session.flush()
    source.active_schema_snapshot_id = snapshot.id
    source.status = "ready"
    db_session.flush()

    created = client.post(
        "/conversations",
        json={"title": "redis rate limit", "data_source_id": source.id},
    )
    assert created.status_code == 201
    conversation_id = created.json()["id"]

    settings = get_settings().model_copy(
        update={
            "rate_limit_read_max_requests": 300,
            "rate_limit_max_requests": 100,
            "rate_limit_analysis_max_requests": 10,
            "rate_limit_company_analysis_max_requests": 2,
        }
    )
    monkeypatch.setattr(rate_limit, "get_settings", lambda: settings)
    monkeypatch.setattr(
        conversations_api, "publish_analysis_task_event", lambda db, *, event_id: True
    )

    backend = rate_limit.RedisRateLimitBackend(
        key_prefix=real_redis_prefix, clock=lambda: 1_700_000_000.0
    )
    rate_limit.set_rate_limit_backend(backend)
    try:
        r1 = client.post(
            f"/conversations/{conversation_id}/messages", json={"content": "q1"}
        )
        r2 = client.post(
            f"/conversations/{conversation_id}/messages", json={"content": "q2"}
        )
        r3 = client.post(
            f"/conversations/{conversation_id}/messages", json={"content": "q3"}
        )

        assert r1.status_code == 202
        assert r2.status_code == 202
        assert r3.status_code == 429
        assert r3.json()["code"] == "rate_limited"
        assert int(r3.headers["Retry-After"]) >= 1
    finally:
        backend.close()
