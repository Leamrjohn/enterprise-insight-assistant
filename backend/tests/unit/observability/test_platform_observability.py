"""Unit tests for platform-admin flag, CLI script, platform metrics, and Langfuse proxy."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from app.core.settings import Settings
from app.main import app
from app.modules.evaluation.models import DatasetRun, EvalScore
from app.modules.identity.models import User
from app.modules.observability import platform_service
from app.modules.observability.platform_service import (
    get_langfuse_status,
    get_langfuse_trace_detail,
    get_platform_read_db,
    list_langfuse_traces,
)
from app.modules.organizations.models import Company, CompanyMember
from app.modules.workflow.audit.model_call import ModelCallRecord
from app.modules.workflow.models import AnalysisTask
from fastapi import HTTPException
from pydantic import SecretStr

from scripts import set_platform_admin as cli_script

PLATFORM_PATHS = (
    "/platform/observability/overview",
    "/platform/observability/companies",
    "/platform/observability/evals",
    "/platform/observability/langfuse/status",
)


def _bind_platform_read_db(db_session):
    app.dependency_overrides[get_platform_read_db] = lambda: db_session.connection()


def _make_langfuse_settings(
    *,
    host: str = "http://langfuse-web:3000",
    public_url: str = "http://127.0.0.1:3002",
    pub: str = "pk-lf-test",
    sec: str = "sk-lf-super-secret-value",
    project_id: str = "proj-1",
) -> Settings:
    return Settings.model_construct(
        langfuse_host=host,
        langfuse_public_url=public_url,
        langfuse_public_key=pub,
        langfuse_secret_key=SecretStr(sec),
        langfuse_project_id=project_id,
    )


def _all_keys(obj: Any) -> set[str]:
    keys: set[str] = set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            keys.add(str(k))
            keys.update(_all_keys(v))
    elif isinstance(obj, list):
        for item in obj:
            keys.update(_all_keys(item))
    return keys


@pytest.mark.parametrize("role", ["owner", "admin"])
def test_company_admins_without_platform_flag_get_403_and_cannot_self_escalate(
    client, db_session, test_user, role: str
) -> None:
    _bind_platform_read_db(db_session)
    company = Company(name=f"non-padmin-{role}")
    db_session.add(company)
    db_session.flush()
    db_session.add(
        CompanyMember(
            user_id=test_user.id, company_id=company.id, role=role, status="approved"
        )
    )
    db_session.commit()

    # PATCH /auth/me cannot set is_platform_admin
    patch_resp = client.patch(
        "/auth/me", json={"name": "updated-name", "is_platform_admin": True}
    )
    assert patch_resp.status_code == 200
    assert patch_resp.json()["is_platform_admin"] is False
    db_session.refresh(test_user)
    assert test_user.is_platform_admin is False

    for path in PLATFORM_PATHS:
        assert client.get(path).status_code == 403
    assert client.get("/platform/observability/langfuse/traces").status_code == 403
    assert (
        client.get(
            "/platform/observability/langfuse/traces/0123456789abcdef0123456789abcdef"
        ).status_code
        == 403
    )


def test_platform_admin_permissions_do_not_escalate_company_role_and_revoke_immediately(
    client, db_session, test_user
) -> None:
    _bind_platform_read_db(db_session)
    company = Company(name="viewer-padmin-co")
    db_session.add(company)
    db_session.flush()
    db_session.add(
        CompanyMember(
            user_id=test_user.id,
            company_id=company.id,
            role="viewer",
            status="approved",
        )
    )
    test_user.is_platform_admin = True
    db_session.commit()

    # /auth/me exposes read-only is_platform_admin=True
    me = client.get("/auth/me")
    assert me.status_code == 200
    assert me.json()["is_platform_admin"] is True

    # Viewer + platform admin CAN read platform endpoints
    assert client.get("/platform/observability/overview").status_code == 200

    # Viewer + platform admin CANNOT access company-admin endpoints
    assert client.get("/company/members").status_code == 403
    assert client.get("/observability/task-metrics").status_code == 403
    assert client.get("/observability/tasks").status_code == 403

    # Deactivating user immediately yields 403 on platform endpoint
    test_user.is_active = False
    db_session.commit()
    assert client.get("/platform/observability/overview").status_code == 403

    # Re-activate then revoke platform flag -> immediate 403 on next request
    test_user.is_active = True
    test_user.is_platform_admin = False
    db_session.commit()
    assert client.get("/platform/observability/overview").status_code == 403


def test_cli_set_platform_admin_grant_revoke_and_missing_user(
    db_session, monkeypatch, capsys
) -> None:
    user = User(
        name="CLI Target",
        username="cli_padmin_user",
        api_key="cli-padmin-api-key",
    )
    db_session.add(user)
    db_session.commit()

    class _SessionCtx:
        def __enter__(self):
            return db_session

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(cli_script, "SessionLocal", lambda: _SessionCtx())

    assert cli_script.main(["--username", "cli_padmin_user"]) == 0
    out = capsys.readouterr().out
    assert "cli_padmin_user" in out and "True" in out
    db_session.refresh(user)
    assert user.is_platform_admin is True

    assert cli_script.main(["--username", "cli_padmin_user", "--revoke"]) == 0
    out = capsys.readouterr().out
    assert "cli_padmin_user" in out and "False" in out
    db_session.refresh(user)
    assert user.is_platform_admin is False

    assert cli_script.main(["--username", "does_not_exist_user"]) == 1


def test_platform_overview_companies_and_evals_whitelist_and_heldout_isolation(
    client, db_session, test_user, monkeypatch
) -> None:
    _bind_platform_read_db(db_session)
    now = datetime.now(UTC)
    co1 = Company(name="Alpha Corp")
    co2 = Company(name="Beta Corp")
    db_session.add_all([co1, co2])
    db_session.flush()
    db_session.add(
        CompanyMember(
            user_id=test_user.id, company_id=co1.id, role="viewer", status="approved"
        )
    )
    test_user.is_platform_admin = True

    t1 = AnalysisTask(
        user_id=test_user.id,
        company_id=co1.id,
        question="SUPER_SECRET_QUESTION_ALPHA",
        status="completed",
        stage="completed",
        duration_ms=120,
        created_at=now - timedelta(days=1),
    )
    t2 = AnalysisTask(
        user_id=test_user.id,
        company_id=co2.id,
        question="SUPER_SECRET_QUESTION_BETA",
        status="failed",
        stage="completed",
        duration_ms=450,
        created_at=now - timedelta(days=10),
    )
    db_session.add_all([t1, t2])
    db_session.flush()
    db_session.add(
        ModelCallRecord(
            task_id=t1.id,
            node_name="planner",
            provider="deepseek",
            model_name="deepseek-chat",
            prompt_tokens=10,
            completion_tokens=5,
            cost=Decimal("0.012500"),
            duration_ms=20,
            result_category="success",
        )
    )

    run = DatasetRun(
        run_id="run-platform-eval-1",
        dataset_name="business-eval",
        dataset_version="v1",
        dataset_sha256="a" * 64,
        git_commit="b8b8e9b",
        git_dirty=False,
        trace_id="fedcba9876543210fedcba9876543210",
        status="completed",
        total_cases=2,
        passed_cases=1,
        total_cost=Decimal("0.050000"),
        summary_json={"secret_note": "must-not-leak"},
    )
    db_session.add(run)
    db_session.flush()
    db_session.add_all(
        [
            EvalScore(
                dataset_run_id=run.id,
                case_id="secret-heldout-case-001",
                split="heldout",
                group_name="hybrid",
                task_id=t1.id,
                trace_id="0123456789abcdef0123456789abcdef",
                score_name="overall",
                score_value=1.0,
                passed=True,
                details_json={"sql": "SELECT secret"},
            ),
            EvalScore(
                dataset_run_id=run.id,
                case_id="dev-case-002",
                split="development",
                group_name="data_only",
                task_id=t2.id,
                trace_id="abcdef0123456789abcdef0123456789",
                score_name="overall",
                score_value=0.0,
                passed=False,
                details_json={"reason": "internal"},
            ),
        ]
    )
    db_session.commit()

    # Overview handles missing heartbeat dir gracefully without 500
    monkeypatch.setattr(
        platform_service, "HEARTBEAT_DIR", Path("/nonexistent/heartbeat/dir")
    )
    ov = client.get("/platform/observability/overview")
    assert ov.status_code == 200
    ov_json = ov.json()
    assert set(ov_json.keys()) == {
        "heartbeats",
        "tasks_inflight",
        "outbox_unclaimed",
        "outbox_oldest_age_seconds",
        "leases_expired",
        "tasks_stranded",
        "billing_records",
        "reserved_billing_stale",
    }
    assert all(
        hb["age_seconds"] is None and hb["status"] == "unavailable"
        for hb in ov_json["heartbeats"]
    )

    # Companies aggregate + days validation + strict whitelist keys
    assert (
        client.get("/platform/observability/companies", params={"days": 14}).status_code
        == 422
    )
    comp = client.get("/platform/observability/companies", params={"days": 7})
    assert comp.status_code == 200
    comp_json = comp.json()
    assert set(comp_json.keys()) == {"days", "items"}
    assert "SUPER_SECRET_QUESTION" not in comp.text
    by_id = {it["company_id"]: it for it in comp_json["items"]}
    assert by_id[co1.id]["total_tasks"] == 1
    assert by_id[co1.id]["model_cost"] == "0.012500"
    assert by_id[co2.id]["total_tasks"] == 0  # 10 days ago excluded by days=7
    assert set(by_id[co1.id].keys()) == {
        "company_id",
        "company_name",
        "total_tasks",
        "completed_tasks",
        "partial_tasks",
        "incomplete_tasks",
        "failed_tasks",
        "cancelled_tasks",
        "completion_rate",
        "duration_p95_ms",
        "model_cost",
    }

    # Evals aggregate only: NO case_id / task_id / trace_id / details_json / summary_json
    ev = client.get("/platform/observability/evals", params={"limit": 10})
    assert ev.status_code == 200
    ev_json = ev.json()
    assert "secret-heldout-case-001" not in ev.text
    assert "must-not-leak" not in ev.text
    forbidden_eval_keys = {
        "case_id",
        "task_id",
        "trace_id",
        "details_json",
        "summary_json",
        "score_value",
    }
    assert _all_keys(ev_json).isdisjoint(forbidden_eval_keys)
    run_out = next(r for r in ev_json["items"] if r["run_id"] == "run-platform-eval-1")
    assert set(run_out.keys()) == {
        "run_id",
        "dataset_name",
        "dataset_version",
        "git_commit",
        "git_dirty",
        "status",
        "total_cases",
        "passed_cases",
        "pass_rate",
        "total_cost",
        "started_at",
        "finished_at",
        "by_group",
        "by_split",
    }
    assert {
        (s["split"], s["passed_scores"], s["total_scores"]) for s in run_out["by_split"]
    } == {
        ("development", 0, 1),
        ("heldout", 1, 1),
    }


def test_langfuse_proxy_sanitization_errors_validation_and_secret_redaction(
    caplog,
) -> None:
    # 1. Not configured
    empty_settings = _make_langfuse_settings(host="", pub="", sec="")
    assert get_langfuse_status(settings=empty_settings).status == "not_configured"
    with pytest.raises(HTTPException) as exc_nc:
        list_langfuse_traces(settings=empty_settings)
    assert exc_nc.value.status_code == 503
    assert exc_nc.value.detail == "langfuse_not_configured"

    # 2. Invalid trace_id -> 422 before any network call
    cfg = _make_langfuse_settings()
    with pytest.raises(HTTPException) as exc_tid:
        get_langfuse_trace_detail("not-a-valid-trace-id", settings=cfg)
    assert exc_tid.value.status_code == 422

    # 3. 401 -> auth_error (status) / 502 (traces), secret never logged
    def _auth_fail(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"message": "Unauthorized"})

    with (
        caplog.at_level(logging.WARNING, logger=platform_service.__name__),
        httpx.Client(transport=httpx.MockTransport(_auth_fail)) as mock_c,
    ):
        assert get_langfuse_status(settings=cfg, client=mock_c).status == "auth_error"
        with pytest.raises(HTTPException) as exc_auth:
            list_langfuse_traces(settings=cfg, client=mock_c)
        assert exc_auth.value.status_code == 502
        assert exc_auth.value.detail == "langfuse_auth_error"
    assert "sk-lf-super-secret-value" not in caplog.text
    assert "Authorization" not in caplog.text

    # 4. Timeout -> unreachable (status) / 504 (traces)
    def _timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    with httpx.Client(transport=httpx.MockTransport(_timeout)) as mock_c:
        assert get_langfuse_status(settings=cfg, client=mock_c).status == "unreachable"
        with pytest.raises(HTTPException) as exc_to:
            list_langfuse_traces(settings=cfg, client=mock_c)
        assert exc_to.value.status_code == 504
        assert exc_to.value.detail == "langfuse_unreachable"

    # 5. Valid traces & detail: strips input/output/metadata, builds public ui_url
    trace_hex = "0123456789abcdef0123456789abcdef"

    def _ok(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/public/traces":
            if request.url.params.get("limit") == "1":
                return httpx.Response(200, json={"data": [], "meta": {}})
            assert request.url.params.get("page") == "2"
            assert request.url.params.get("limit") == "5"
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": trace_hex,
                            "name": "analysis.run",
                            "timestamp": "2026-12-15T05:00:00Z",
                            "latency": 1.25,
                            "totalCost": 0.004,
                            "usage": {"total": 321},
                            "level": "DEFAULT",
                            "input": {"prompt": "SECRET_PROMPT_TEXT"},
                            "output": {"answer": "SECRET_ANSWER_TEXT"},
                            "metadata": {"sql": "SELECT secret"},
                            "userId": "user-99",
                        }
                    ],
                    "meta": {"totalItems": 11, "totalPages": 3},
                },
            )
        return httpx.Response(
            200,
            json={
                "id": trace_hex,
                "name": "analysis.run",
                "timestamp": "2026-12-15T05:00:00Z",
                "latency": 1.25,
                "totalCost": 0.004,
                "usage": {"total": 321},
                "level": "DEFAULT",
                "input": "SECRET_TRACE_IN",
                "output": "SECRET_TRACE_OUT",
                "metadata": {"k": "SECRET_META"},
                "observations": [
                    {
                        "id": "obs-1",
                        "parentObservationId": None,
                        "type": "GENERATION",
                        "name": "planner",
                        "model": "deepseek-chat",
                        "startTime": "2026-12-15T05:00:00Z",
                        "endTime": "2026-12-15T05:00:01Z",
                        "latency": 0.8,
                        "usage": {"total": 200},
                        "calculatedTotalCost": 0.0,
                        "totalCost": 9.99,
                        "level": "DEFAULT",
                        "input": "SECRET_OBS_IN",
                        "output": "SECRET_OBS_OUT",
                        "metadata": {"raw": "SECRET_OBS_META"},
                    }
                ],
            },
        )

    with httpx.Client(transport=httpx.MockTransport(_ok)) as mock_c:
        assert get_langfuse_status(settings=cfg, client=mock_c).status == "ok"
        listed = list_langfuse_traces(page=2, limit=5, settings=cfg, client=mock_c)
        listed_dump = listed.model_dump()
        assert listed.total_items == 11 and listed.total_pages == 3
        assert (
            listed.items[0].ui_url
            == f"http://127.0.0.1:3002/project/proj-1/traces/{trace_hex}"
        )
        assert _all_keys(listed_dump).isdisjoint(
            {"input", "output", "metadata", "userId"}
        )
        assert "SECRET_" not in listed.model_dump_json()

        detail = get_langfuse_trace_detail(trace_hex, settings=cfg, client=mock_c)
        detail_dump = detail.model_dump()
        assert (
            detail.ui_url == f"http://127.0.0.1:3002/project/proj-1/traces/{trace_hex}"
        )
        assert len(detail.observations) == 1
        assert detail.observations[0].model == "deepseek-chat"
        assert detail.observations[0].total_cost == 0.0
        assert _all_keys(detail_dump).isdisjoint({"input", "output", "metadata"})
        assert "SECRET_" not in detail.model_dump_json()
