from types import SimpleNamespace

import pytest
from app.core import middleware, rate_limit
from app.core.config.settings import Settings
from app.modules.organizations.access import (
    CurrentCompanyContext,
    enforce_analysis_rate_limit,
    require_analysis_permission,
)
from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError
from redis.exceptions import ConnectionError as RedisConnectionError
from starlette.datastructures import Headers


@pytest.fixture
def client():
    app = FastAPI()
    app.middleware("http")(middleware.request_context_middleware)
    calls = {"login": 0}

    @app.post("/auth/login")
    def login(body: dict):
        calls["login"] += 1
        if body.get("password") != "right":
            raise HTTPException(status_code=401)
        return {"ok": True}

    @app.get("/ping")
    def get_ping():
        return {"ok": True}

    @app.post("/ping")
    def post_ping():
        return {"ok": True}

    @app.get("/health/live")
    def health_live():
        return {"ok": True}

    @app.get("/healthy")
    def healthy():
        return {"ok": True}

    backend = rate_limit.InMemoryRateLimitBackend(clock=lambda: 1_700_000_000.0)
    previous = rate_limit.set_rate_limit_backend(backend)
    try:
        yield TestClient(app), calls, backend
    finally:
        rate_limit.set_rate_limit_backend(previous)


def test_repeated_failed_logins_are_refused_before_the_password_check(client):
    http, calls, _ = client
    for _ in range(middleware.LOGIN_MAX_FAILURES):
        assert http.post("/auth/login", json={"password": "wrong"}).status_code == 401

    blocked = http.post("/auth/login", json={"password": "right"})

    assert blocked.status_code == 429
    assert int(blocked.headers["Retry-After"]) >= 1
    assert blocked.headers["X-Request-ID"]
    assert calls["login"] == middleware.LOGIN_MAX_FAILURES  # never reached the handler


def test_successful_logins_are_not_counted(client):
    http, _, _ = client
    for _ in range(middleware.LOGIN_MAX_FAILURES + 5):
        assert http.post("/auth/login", json={"password": "right"}).status_code == 200


def test_rotating_fake_api_keys_cannot_grow_the_store_without_bound():
    app = FastAPI()
    app.middleware("http")(middleware.request_context_middleware)

    @app.get("/ping")
    def ping():
        return {"ok": True}

    bounded = rate_limit.InMemoryRateLimitBackend(
        max_tracked_keys=50, clock=lambda: 1_700_000_000.0
    )
    previous = rate_limit.set_rate_limit_backend(bounded)
    try:
        with TestClient(app) as http:
            for i in range(200):
                http.get("/ping", headers={"X-API-Key": f"fake-{i}"})

        assert len(bounded) <= 50
        assert not any("fake-" in k for k in bounded.tracked_keys())
    finally:
        rate_limit.set_rate_limit_backend(previous)


def test_forwarded_for_header_does_not_reset_the_login_counter(client):
    http, _, _ = client
    for i in range(middleware.LOGIN_MAX_FAILURES):
        http.post(
            "/auth/login",
            json={"password": "wrong"},
            headers={"X-Forwarded-For": f"10.0.0.{i}"},
        )

    assert http.post("/auth/login", json={"password": "wrong"}).status_code == 429


def test_trusted_proxy_cidrs_extract_rightmost_untrusted_client_ip():
    def make_request(peer: str, *forwarded_headers: str) -> SimpleNamespace:
        raw = [
            (b"x-forwarded-for", value.encode("latin-1")) for value in forwarded_headers
        ]
        return SimpleNamespace(
            client=SimpleNamespace(host=peer), headers=Headers(raw=raw)
        )

    assert (
        rate_limit.extract_client_ip(
            make_request("10.0.0.2", "198.51.100.1, 203.0.113.5"),
            (),
        )
        == "10.0.0.2"
    )
    assert (
        rate_limit.extract_client_ip(
            make_request("10.0.0.2", "1.1.1.1, 203.0.113.5, 10.0.0.9"),
            ("10.0.0.0/8",),
        )
        == "203.0.113.5"
    )
    assert (
        rate_limit.extract_client_ip(
            make_request("192.0.2.10", "203.0.113.5"),
            ("10.0.0.0/8",),
        )
        == "192.0.2.10"
    )
    # Client-spoofed first X-Forwarded-For line cannot bypass proxy-appended second line.
    assert (
        rate_limit.extract_client_ip(
            make_request("10.0.0.2", "1.1.1.1", "203.0.113.5"),
            ("10.0.0.0/8",),
        )
        == "203.0.113.5"
    )


def test_trusted_proxy_cidrs_setting_validates_networks():
    settings = Settings(
        database_password="x",
        business_database_password="y",
        trusted_proxy_cidrs=["10.0.0.1/8", "192.168.1.0/24"],
    )
    assert settings.trusted_proxy_cidrs == ["10.0.0.0/8", "192.168.1.0/24"]

    with pytest.raises(ValidationError):
        Settings(
            database_password="x",
            business_database_password="y",
            trusted_proxy_cidrs=["not-a-cidr"],
        )


def test_parallel_failed_logins_cannot_slip_past_the_limit():
    import asyncio

    import httpx

    app = FastAPI()
    app.middleware("http")(middleware.request_context_middleware)
    calls = {"login": 0}

    @app.post("/auth/login")
    async def slow_login():
        calls["login"] += 1
        await asyncio.sleep(0.05)  # like a slow password hash
        raise HTTPException(status_code=401)

    async def burst():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as http:
            return await asyncio.gather(
                *(http.post("/auth/login", json={}) for _ in range(50))
            )

    previous = rate_limit.set_rate_limit_backend(
        rate_limit.InMemoryRateLimitBackend(clock=lambda: 1_700_000_000.0)
    )
    try:
        responses = asyncio.run(burst())
    finally:
        rate_limit.set_rate_limit_backend(previous)

    assert calls["login"] <= middleware.LOGIN_MAX_FAILURES
    assert (
        sum(r.status_code == 429 for r in responses)
        >= 50 - middleware.LOGIN_MAX_FAILURES
    )


def _bearer(user_id: int) -> dict[str, str]:
    from app.modules.identity.authentication import create_access_token

    token, _ = create_access_token(user=SimpleNamespace(id=user_id, auth_version=1))
    return {"Authorization": f"Bearer {token}"}


def _allowed(http, headers=lambda i: {}, path="/ping", method="GET", tries=400) -> int:
    return sum(
        http.request(method, path, headers=headers(i)).status_code != 429
        for i in range(tries)
    )


def test_read_and_write_buckets_are_isolated_per_user_and_purpose(client):
    http, _, _ = client
    one, two = _bearer(1), _bearer(2)

    # Read bucket allows 300/min; write bucket stays separate at 100/min.
    assert _allowed(http, lambda i: one, path="/ping", method="GET", tries=320) == 300
    assert http.post("/ping", headers=one).status_code == 200
    assert _allowed(http, lambda i: two, path="/ping", method="POST", tries=120) == 100
    assert http.get("/ping", headers=two).status_code == 200
    # Anonymous NAT write allowance stays 100/min (never crushed to 30/min).
    assert _allowed(http, path="/ping", method="POST", tries=120) == 100


@pytest.mark.parametrize(
    "headers",
    [
        lambda i: {},
        lambda i: {"X-API-Key": f"fake-{i}"},
        lambda i: {"Authorization": f"Bearer fake-{i}"},
    ],
)
def test_made_up_credentials_share_the_hosts_allowance(client, headers):
    http, _, _ = client
    assert _allowed(http, headers, path="/ping", method="POST", tries=130) == 100
    assert _allowed(http, headers, path="/ping", method="GET", tries=330) == 300


def test_health_checks_are_never_limited(client):
    http, _, _ = client
    assert _allowed(http, path="/health/live", tries=350) == 350
    assert _allowed(http, path="/healthy", tries=350) == 300


def test_reapplying_shares_the_password_guess_limit(client):
    http, _, _ = client
    path = "/auth/membership-applications/reapply"

    @http.app.post(path)
    def reapply():
        raise HTTPException(status_code=409)

    for _ in range(middleware.LOGIN_MAX_FAILURES):
        assert http.post(path, json={}).status_code == 409

    assert http.post(path, json={}).status_code == 429
    assert http.post("/auth/login", json={"password": "right"}).status_code == 429


def test_analysis_rate_limit_enforces_user_and_company_buckets(monkeypatch):
    settings = Settings(
        database_password="x",
        business_database_password="y",
        rate_limit_analysis_max_requests=2,
        rate_limit_company_analysis_max_requests=3,
    )
    monkeypatch.setattr(rate_limit, "get_settings", lambda: settings)

    current_user_id = {"value": 1}

    def fake_permission() -> CurrentCompanyContext:
        return SimpleNamespace(
            user=SimpleNamespace(id=current_user_id["value"]),
            company=SimpleNamespace(id=42),
            membership=SimpleNamespace(role="analyst", status="approved"),
        )  # type: ignore[return-value]

    app = FastAPI()
    app.dependency_overrides[require_analysis_permission] = fake_permission

    @app.post("/analyze")
    def analyze(
        context: CurrentCompanyContext = Depends(require_analysis_permission),
    ):
        enforce_analysis_rate_limit(context)
        return {"user_id": context.user.id, "company_id": context.company.id}

    with TestClient(app) as http:
        assert http.post("/analyze").status_code == 200
        assert http.post("/analyze").status_code == 200
        user_limited = http.post("/analyze")
        assert user_limited.status_code == 429
        assert int(user_limited.headers["Retry-After"]) >= 1

        # Second user in the same company has 1 company slot left before hitting 3.
        current_user_id["value"] = 2
        assert http.post("/analyze").status_code == 200
        company_limited = http.post("/analyze")
        assert company_limited.status_code == 429
        assert int(company_limited.headers["Retry-After"]) >= 1


def test_redis_backend_cools_down_on_outage_and_logs_counter_reset_on_recovery(
    monkeypatch,
):
    now_wall = {"t": 1200.0}
    now_mono = {"t": 10.0}
    warnings: list[str] = []
    monkeypatch.setattr(
        rate_limit.logger,
        "warning",
        lambda msg, *args: warnings.append(msg % args if args else msg),
    )

    class FlakyRedis:
        def __init__(self) -> None:
            self.fail = True
            self.eval_calls = 0
            self.counts: dict[str, int] = {}

        def eval(self, script: str, numkeys: int, *args):
            self.eval_calls += 1
            if self.fail:
                raise RedisConnectionError("redis down")
            key = str(args[0])
            limit = int(args[1])
            current = self.counts.get(key, 0)
            if current >= limit:
                return [0, current]
            self.counts[key] = current + 1
            return [1, current + 1]

    fake_redis = FlakyRedis()
    backend = rate_limit.RedisRateLimitBackend(
        client=fake_redis,
        cooldown_seconds=5.0,
        clock=lambda: now_wall["t"],
        monotonic=lambda: now_mono["t"],
    )

    # First call fails on Redis, enters 5s cooldown, counts in local memory.
    d1 = backend.consume("rl:write:ip:1.2.3.4", limit=2, window_seconds=60)
    assert d1.allowed is True
    assert fake_redis.eval_calls == 1

    # Calls inside cooldown skip Redis completely and enforce limit locally.
    now_mono["t"] = 12.0
    d2 = backend.consume("rl:write:ip:1.2.3.4", limit=2, window_seconds=60)
    d3 = backend.consume("rl:write:ip:1.2.3.4", limit=2, window_seconds=60)
    assert d2.allowed is True
    assert d3.allowed is False
    assert fake_redis.eval_calls == 1  # never waited on Redis during cooldown

    # Cooldown expires and Redis recovers: local counters reset on switchback.
    fake_redis.fail = False
    now_mono["t"] = 16.0
    d4 = backend.consume("rl:write:ip:1.2.3.4", limit=2, window_seconds=60)
    assert d4.allowed is True
    assert d4.count == 1
    assert fake_redis.eval_calls == 2

    assert any("cooling down" in msg for msg in warnings)
    assert any("recovered" in msg and "reset" in msg for msg in warnings)


def test_redis_cooldown_starts_after_slow_failure():
    now_mono = {"t": 10.0}

    class SlowFailingRedis:
        def __init__(self) -> None:
            self.eval_calls = 0

        def eval(self, script: str, numkeys: int, *args):
            self.eval_calls += 1
            now_mono["t"] += 6.0  # failure itself lasted longer than cooldown
            raise RedisConnectionError("redis timeout")

    fake_redis = SlowFailingRedis()
    backend = rate_limit.RedisRateLimitBackend(
        client=fake_redis,
        cooldown_seconds=5.0,
        clock=lambda: 1200.0,
        monotonic=lambda: now_mono["t"],
    )

    backend.consume("rl:write:ip:1.2.3.4", limit=2, window_seconds=60)
    assert fake_redis.eval_calls == 1

    # Immediately following request must still be inside the 5s cooldown window.
    backend.consume("rl:write:ip:1.2.3.4", limit=2, window_seconds=60)
    assert fake_redis.eval_calls == 1

    # Refund path also starts cooldown after the slow failure finishes.
    now_mono["t"] = 30.0
    backend.refund("rl:login-fail:ip:1.2.3.4:100")
    assert fake_redis.eval_calls == 2
    backend.consume("rl:write:ip:1.2.3.4", limit=2, window_seconds=60)
    assert fake_redis.eval_calls == 2


def test_fallback_login_failure_keys_are_isolated_from_general_key_eviction():
    backend = rate_limit.InMemoryRateLimitBackend(
        max_tracked_keys=3,
        max_tracked_login_keys=2,
        clock=lambda: 1_700_000_000.0,
    )
    login_key = "rl:login-fail:ip:203.0.113.9"
    for _ in range(2):
        assert backend.consume(login_key, limit=2, window_seconds=900).allowed is True
    assert backend.consume(login_key, limit=2, window_seconds=900).allowed is False

    # Flood general keys far beyond max_tracked_keys.
    for i in range(20):
        backend.consume(f"rl:read:ip:198.51.100.{i}", limit=10, window_seconds=60)

    # Blocked login key must remain evicted-free and still rejected.
    assert backend.consume(login_key, limit=2, window_seconds=900).allowed is False


@pytest.mark.parametrize(
    "path,service_attr",
    [
        ("/conversations/1/tasks/1/retry", "retry_conversation_task_service"),
        ("/conversations/1/tasks/1/extend-budget", "resume_waiting_task_service"),
    ],
)
def test_retry_and_extend_budget_enforce_analysis_rate_limit(
    monkeypatch, path, service_attr
):
    from app.db.session import get_db
    from app.modules.conversations import api as conversations_api

    settings = Settings(
        database_password="x",
        business_database_password="y",
        rate_limit_analysis_max_requests=1,
        rate_limit_company_analysis_max_requests=10,
    )
    monkeypatch.setattr(rate_limit, "get_settings", lambda: settings)

    def fake_permission() -> CurrentCompanyContext:
        return SimpleNamespace(
            user=SimpleNamespace(id=77),
            company=SimpleNamespace(id=88),
            membership=SimpleNamespace(role="analyst", status="approved"),
        )  # type: ignore[return-value]

    def fake_service(*args, **kwargs):
        raise ValueError("reached service")

    monkeypatch.setattr(conversations_api, service_attr, fake_service)

    app = FastAPI()
    app.middleware("http")(middleware.request_context_middleware)
    app.include_router(conversations_api.router)
    app.dependency_overrides[require_analysis_permission] = fake_permission
    app.dependency_overrides[get_db] = lambda: object()

    previous = rate_limit.set_rate_limit_backend(
        rate_limit.InMemoryRateLimitBackend(clock=lambda: 1_700_000_000.0)
    )
    try:
        with TestClient(app) as http:
            first = http.post(path)
            assert first.status_code == 409  # passed rate limit, hit fake_service

            limited = http.post(path)
            assert limited.status_code == 429
            assert int(limited.headers["Retry-After"]) >= 1
    finally:
        rate_limit.set_rate_limit_backend(previous)
