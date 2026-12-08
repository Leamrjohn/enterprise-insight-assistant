import pytest
from app.core import middleware
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient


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
    def ping():
        return {"ok": True}

    middleware._rate_limit_store.clear()
    middleware._login_failure_store.clear()
    yield TestClient(app), calls
    middleware._rate_limit_store.clear()
    middleware._login_failure_store.clear()


def test_repeated_failed_logins_are_refused_before_the_password_check(client):
    http, calls = client
    for _ in range(middleware.LOGIN_MAX_FAILURES):
        assert http.post("/auth/login", json={"password": "wrong"}).status_code == 401

    blocked = http.post("/auth/login", json={"password": "right"})

    assert blocked.status_code == 429
    assert calls["login"] == middleware.LOGIN_MAX_FAILURES  # never reached the handler


def test_successful_logins_are_not_counted(client):
    http, _ = client
    for _ in range(middleware.LOGIN_MAX_FAILURES + 5):
        assert http.post("/auth/login", json={"password": "right"}).status_code == 200


def test_rotating_fake_api_keys_cannot_grow_the_store_without_bound(
    client, monkeypatch
):
    http, _ = client
    monkeypatch.setattr(middleware, "MAX_TRACKED_KEYS", 50)
    for i in range(200):
        http.get("/ping", headers={"X-API-Key": f"fake-{i}"})

    assert len(middleware._rate_limit_store) <= 50
    assert not any(k.startswith("fake-") for k in middleware._rate_limit_store)


def test_forwarded_for_header_does_not_reset_the_login_counter(client):
    http, _ = client
    for i in range(middleware.LOGIN_MAX_FAILURES):
        http.post(
            "/auth/login",
            json={"password": "wrong"},
            headers={"X-Forwarded-For": f"10.0.0.{i}"},
        )

    assert http.post("/auth/login", json={"password": "wrong"}).status_code == 429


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

    responses = asyncio.run(burst())

    assert calls["login"] <= middleware.LOGIN_MAX_FAILURES
    assert (
        sum(r.status_code == 429 for r in responses)
        >= 50 - middleware.LOGIN_MAX_FAILURES
    )
