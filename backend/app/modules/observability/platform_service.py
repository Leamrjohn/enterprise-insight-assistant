"""Platform-level aggregate observability queries and sanitized Langfuse proxy."""

from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from datetime import time as dt_time
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
from app.core.heartbeat import HEARTBEAT_DIR
from app.core.settings import Settings, get_settings
from app.modules.observability.metrics_exporter import (
    HEARTBEATS,
    INFLIGHT_STATUSES,
    QUERIES,
    UNCLAIMED_OUTBOX_STATUSES,
    heartbeat_age_seconds,
    read_only_engine,
)
from app.modules.observability.platform_schemas import (
    EvalGroupSummaryOut,
    EvalSplitSummaryOut,
    HeartbeatStatusOut,
    LangfuseObservationOut,
    LangfuseStatusOut,
    LangfuseTraceDetailOut,
    LangfuseTraceListOut,
    LangfuseTraceSummaryOut,
    PlatformCompaniesOut,
    PlatformCompanyMetricOut,
    PlatformEvalRunOut,
    PlatformEvalsOut,
    PlatformOverviewOut,
)
from app.modules.observability.service import SHOWN_STATUS, as_utc
from fastapi import HTTPException
from sqlalchemy import Connection, Engine, text

logger = logging.getLogger(__name__)

_TRACE_ID_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_LANGFUSE_TIMEOUT_SECONDS = 3.0
# The exporter also reads database health, which the overview does not show (#415).
_OVERVIEW_QUERIES = (
    "tasks_inflight",
    "outbox_unclaimed",
    "leases_expired",
    "tasks_stranded",
    "billing",
    "reserved_billing_stale",
)

_ro_engine_lock = threading.Lock()
_ro_engine: Engine | None = None


def get_platform_read_only_engine() -> Engine:
    """Lazily initialize and reuse a single read-only engine across requests."""
    global _ro_engine
    if _ro_engine is None:
        with _ro_engine_lock:
            if _ro_engine is None:
                _ro_engine = read_only_engine()
    return _ro_engine


def get_platform_read_db() -> Iterator[Connection]:
    with get_platform_read_only_engine().connect() as connection:
        yield connection


def _cost_str(value: object) -> str:
    return str(Decimal(str(value))) if value is not None else "0"


def get_platform_overview(
    conn: Connection, *, heartbeat_dir: Path | None = None
) -> PlatformOverviewOut:
    results = {
        name: list(conn.execute(QUERIES[name]).all()) for name in _OVERVIEW_QUERIES
    }
    hb_dir = heartbeat_dir if heartbeat_dir is not None else HEARTBEAT_DIR
    now = time.time()
    heartbeats: list[HeartbeatStatusOut] = []
    for process in HEARTBEATS:
        age = heartbeat_age_seconds(hb_dir, process, now) if hb_dir.is_dir() else None
        heartbeats.append(
            HeartbeatStatusOut(
                process=process,
                age_seconds=round(age, 2) if age is not None else None,
                status="ok" if age is not None else "unavailable",
            )
        )

    inflight_counts = {str(s): int(c) for s, c in results["tasks_inflight"]}
    tasks_inflight = {s: inflight_counts.get(s, 0) for s in INFLIGHT_STATUSES}

    outbox_rows = {
        str(s): (int(c), float(a)) for s, c, a in results["outbox_unclaimed"]
    }
    outbox_unclaimed = {
        s: outbox_rows.get(s, (0, 0.0))[0] for s in UNCLAIMED_OUTBOX_STATUSES
    }
    oldest_age = max((age for _, age in outbox_rows.values()), default=0.0)

    billing = {str(s): int(c) for s, c in results["billing"]}
    return PlatformOverviewOut(
        heartbeats=heartbeats,
        tasks_inflight=tasks_inflight,
        outbox_unclaimed=outbox_unclaimed,
        outbox_oldest_age_seconds=round(oldest_age, 2),
        leases_expired=int(results["leases_expired"][0][0]),
        tasks_stranded=int(results["tasks_stranded"][0][0]),
        billing_records=billing,
        reserved_billing_stale=int(results["reserved_billing_stale"][0][0]),
    )


def get_platform_companies(
    conn: Connection, *, days: int | None = None
) -> PlatformCompaniesOut:
    params: dict[str, Any] = {}
    task_time_filter = ""
    mc_time_filter = ""
    if days is not None:
        start_date = datetime.now(UTC).date() - timedelta(days=days - 1)
        params["since"] = datetime.combine(start_date, dt_time.min, tzinfo=UTC)
        task_time_filter = "AND t.created_at >= :since"
        mc_time_filter = "AND t.created_at >= :since"

    rows = conn.execute(
        text(
            f"""
            WITH task_agg AS (
                SELECT
                    t.company_id,
                    COUNT(*) AS total_tasks,
                    COUNT(*) FILTER (WHERE {SHOWN_STATUS} = 'completed') AS completed_tasks,
                    COUNT(*) FILTER (WHERE {SHOWN_STATUS} = 'partial') AS partial_tasks,
                    COUNT(*) FILTER (WHERE t.status = 'incomplete') AS incomplete_tasks,
                    COUNT(*) FILTER (WHERE t.status = 'failed') AS failed_tasks,
                    COUNT(*) FILTER (WHERE t.status = 'cancelled') AS cancelled_tasks,
                    PERCENTILE_DISC(0.95) WITHIN GROUP (ORDER BY t.duration_ms)
                        FILTER (WHERE t.duration_ms IS NOT NULL) AS duration_p95_ms
                FROM analysis_tasks t
                WHERE t.company_id IS NOT NULL {task_time_filter}
                GROUP BY t.company_id
            ),
            cost_agg AS (
                SELECT
                    t.company_id,
                    COALESCE(SUM(mc.cost), 0) AS model_cost
                FROM model_call_records mc
                JOIN analysis_tasks t ON t.id = mc.task_id
                WHERE t.company_id IS NOT NULL {mc_time_filter}
                GROUP BY t.company_id
            )
            SELECT
                c.id AS company_id,
                c.name AS company_name,
                COALESCE(ta.total_tasks, 0) AS total_tasks,
                COALESCE(ta.completed_tasks, 0) AS completed_tasks,
                COALESCE(ta.partial_tasks, 0) AS partial_tasks,
                COALESCE(ta.incomplete_tasks, 0) AS incomplete_tasks,
                COALESCE(ta.failed_tasks, 0) AS failed_tasks,
                COALESCE(ta.cancelled_tasks, 0) AS cancelled_tasks,
                ta.duration_p95_ms,
                COALESCE(ca.model_cost, 0) AS model_cost
            FROM companies c
            LEFT JOIN task_agg ta ON ta.company_id = c.id
            LEFT JOIN cost_agg ca ON ca.company_id = c.id
            ORDER BY COALESCE(ta.total_tasks, 0) DESC, c.id ASC
            """
        ),
        params,
    ).all()

    items: list[PlatformCompanyMetricOut] = []
    for row in rows:
        comp, part = int(row.completed_tasks), int(row.partial_tasks)
        inc = int(row.incomplete_tasks)
        fail, canc = int(row.failed_tasks), int(row.cancelled_tasks)
        terminal = comp + part + inc + fail + canc
        items.append(
            PlatformCompanyMetricOut(
                company_id=int(row.company_id),
                company_name=row.company_name,
                total_tasks=int(row.total_tasks),
                completed_tasks=comp,
                partial_tasks=part,
                incomplete_tasks=inc,
                failed_tasks=fail,
                cancelled_tasks=canc,
                completion_rate=(comp / terminal if terminal else 0.0),
                duration_p95_ms=(
                    int(row.duration_p95_ms)
                    if row.duration_p95_ms is not None
                    else None
                ),
                model_cost=_cost_str(row.model_cost),
            )
        )
    return PlatformCompaniesOut(days=days, items=items)


def get_platform_evals(conn: Connection, *, limit: int = 20) -> PlatformEvalsOut:
    """Return aggregate-only evaluation run metrics (never case_id/task_id/trace_id)."""
    run_rows = conn.execute(
        text(
            """
            SELECT id, run_id, dataset_name, dataset_version, git_commit, git_dirty,
                   status, total_cases, passed_cases, total_cost, started_at, finished_at
            FROM dataset_runs
            ORDER BY started_at DESC, id DESC
            LIMIT :limit
            """
        ),
        {"limit": limit},
    ).all()
    if not run_rows:
        return PlatformEvalsOut(items=[])

    run_ids = [int(r.id) for r in run_rows]
    group_rows = conn.execute(
        text(
            """
            SELECT dataset_run_id, group_name, split,
                   COUNT(*) AS total_scores,
                   COUNT(*) FILTER (WHERE passed IS TRUE) AS passed_scores
            FROM eval_scores
            WHERE dataset_run_id = ANY(:run_ids)
            GROUP BY dataset_run_id, group_name, split
            ORDER BY dataset_run_id, split, group_name
            """
        ),
        {"run_ids": run_ids},
    ).all()
    split_rows = conn.execute(
        text(
            """
            SELECT dataset_run_id, split,
                   COUNT(*) AS total_scores,
                   COUNT(*) FILTER (WHERE passed IS TRUE) AS passed_scores
            FROM eval_scores
            WHERE dataset_run_id = ANY(:run_ids)
            GROUP BY dataset_run_id, split
            ORDER BY dataset_run_id, split
            """
        ),
        {"run_ids": run_ids},
    ).all()

    groups_by_run: dict[int, list[EvalGroupSummaryOut]] = {}
    for row in group_rows:
        total, passed = int(row.total_scores), int(row.passed_scores)
        groups_by_run.setdefault(int(row.dataset_run_id), []).append(
            EvalGroupSummaryOut(
                group_name=row.group_name,
                split=row.split,
                total_scores=total,
                passed_scores=passed,
                pass_rate=(passed / total if total else 0.0),
            )
        )

    splits_by_run: dict[int, list[EvalSplitSummaryOut]] = {}
    for row in split_rows:
        total, passed = int(row.total_scores), int(row.passed_scores)
        splits_by_run.setdefault(int(row.dataset_run_id), []).append(
            EvalSplitSummaryOut(
                split=row.split,
                total_scores=total,
                passed_scores=passed,
                pass_rate=(passed / total if total else 0.0),
            )
        )

    items: list[PlatformEvalRunOut] = []
    for row in run_rows:
        total_cases, passed_cases = int(row.total_cases), int(row.passed_cases)
        items.append(
            PlatformEvalRunOut(
                run_id=row.run_id,
                dataset_name=row.dataset_name,
                dataset_version=row.dataset_version,
                git_commit=row.git_commit,
                git_dirty=bool(row.git_dirty),
                status=row.status,
                total_cases=total_cases,
                passed_cases=passed_cases,
                pass_rate=(passed_cases / total_cases if total_cases else 0.0),
                total_cost=(
                    _cost_str(row.total_cost) if row.total_cost is not None else None
                ),
                started_at=row.started_at,
                finished_at=row.finished_at,
                by_group=groups_by_run.get(int(row.id), []),
                by_split=splits_by_run.get(int(row.id), []),
            )
        )
    return PlatformEvalsOut(items=items)


def _langfuse_config(settings: Settings) -> tuple[str, str, str, str, str] | None:
    host = settings.langfuse_host.strip().rstrip("/")
    pub_key = settings.langfuse_public_key.strip()
    sec_key = settings.langfuse_secret_key.get_secret_value().strip()
    if not host or not pub_key or not sec_key:
        return None
    public_url = (settings.langfuse_public_url.strip() or host).rstrip("/")
    project_id = settings.langfuse_project_id.strip()
    return host, public_url, pub_key, sec_key, project_id


def _build_trace_ui_url(public_url: str, project_id: str | None, trace_id: str) -> str:
    safe_trace = quote(trace_id, safe="")
    if project_id:
        return f"{public_url}/project/{quote(project_id, safe='')}/traces/{safe_trace}"
    return f"{public_url}/traces/{safe_trace}"


def _as_float(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def _as_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _extract_total_tokens(obj: dict[str, Any]) -> int | None:
    usage = obj.get("usage")
    if isinstance(usage, dict):
        total = _as_int(usage.get("total"))
        if total is None:
            total = _as_int(usage.get("totalTokens"))
        if total is not None:
            return total
    return _as_int(obj.get("totalTokens"))


def _latency_ms(obj: dict[str, Any]) -> float | None:
    latency = _as_float(obj.get("latency"))
    return round(latency * 1000.0, 2) if latency is not None else None


def _langfuse_get(
    path: str,
    *,
    params: dict[str, Any] | None = None,
    settings: Settings | None = None,
    client: httpx.Client | None = None,
) -> tuple[dict[str, Any], str, str]:
    cfg = _langfuse_config(settings or get_settings())
    if cfg is None:
        raise HTTPException(status_code=503, detail="langfuse_not_configured")
    host, public_url, pub_key, sec_key, project_id = cfg
    url = f"{host}{path}"
    try:
        if client is not None:
            response = client.get(
                url, params=params, auth=(pub_key, sec_key), follow_redirects=False
            )
        else:
            with httpx.Client(
                timeout=_LANGFUSE_TIMEOUT_SECONDS, follow_redirects=False
            ) as managed:
                response = managed.get(url, params=params, auth=(pub_key, sec_key))
    except (httpx.TimeoutException, httpx.RequestError):
        logger.warning("Langfuse request failed for path=%s", path)
        raise HTTPException(status_code=504, detail="langfuse_unreachable") from None

    if response.status_code in (401, 403):
        logger.warning(
            "Langfuse authentication rejected for path=%s status=%s",
            path,
            response.status_code,
        )
        raise HTTPException(status_code=502, detail="langfuse_auth_error")
    if response.status_code == 404:
        raise HTTPException(status_code=404, detail="langfuse_trace_not_found")
    if response.status_code != 200:
        logger.warning(
            "Langfuse upstream error for path=%s status=%s", path, response.status_code
        )
        raise HTTPException(status_code=502, detail="langfuse_upstream_error")
    try:
        payload = response.json()
    except ValueError:
        raise HTTPException(status_code=502, detail="langfuse_upstream_error") from None
    if not isinstance(payload, dict):
        raise HTTPException(status_code=502, detail="langfuse_upstream_error")
    return payload, public_url, project_id


def get_langfuse_status(
    *, settings: Settings | None = None, client: httpx.Client | None = None
) -> LangfuseStatusOut:
    cfg = _langfuse_config(settings or get_settings())
    if cfg is None:
        return LangfuseStatusOut(status="not_configured", ui_url=None)
    host, public_url, pub_key, sec_key, _ = cfg
    try:
        if client is not None:
            response = client.get(
                f"{host}/api/public/traces",
                params={"limit": 1},
                auth=(pub_key, sec_key),
                follow_redirects=False,
            )
        else:
            with httpx.Client(
                timeout=_LANGFUSE_TIMEOUT_SECONDS, follow_redirects=False
            ) as managed:
                response = managed.get(
                    f"{host}/api/public/traces",
                    params={"limit": 1},
                    auth=(pub_key, sec_key),
                )
    except (httpx.TimeoutException, httpx.RequestError):
        return LangfuseStatusOut(status="unreachable", ui_url=public_url)

    if response.status_code in (401, 403):
        return LangfuseStatusOut(status="auth_error", ui_url=public_url)
    if response.status_code == 200:
        return LangfuseStatusOut(status="ok", ui_url=public_url)
    return LangfuseStatusOut(status="unreachable", ui_url=public_url)


def list_langfuse_traces(
    *,
    page: int = 1,
    limit: int = 20,
    name: str | None = None,
    from_timestamp: datetime | None = None,
    to_timestamp: datetime | None = None,
    settings: Settings | None = None,
    client: httpx.Client | None = None,
) -> LangfuseTraceListOut:
    params: dict[str, Any] = {"page": page, "limit": limit}
    if name:
        params["name"] = name
    if from_timestamp is not None:
        params["fromTimestamp"] = as_utc(from_timestamp).isoformat()
    if to_timestamp is not None:
        params["toTimestamp"] = as_utc(to_timestamp).isoformat()

    payload, public_url, default_project_id = _langfuse_get(
        "/api/public/traces", params=params, settings=settings, client=client
    )
    raw_data = payload.get("data")
    raw_items: list[Any] = raw_data if isinstance(raw_data, list) else []
    raw_meta = payload.get("meta")
    meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}

    items: list[LangfuseTraceSummaryOut] = []
    for raw in raw_items:
        if not isinstance(raw, dict) or not raw.get("id"):
            continue
        tid = str(raw["id"])
        proj = (
            str(raw["projectId"])
            if isinstance(raw.get("projectId"), str) and raw.get("projectId")
            else default_project_id
        )
        items.append(
            LangfuseTraceSummaryOut(
                id=tid,
                name=str(raw["name"]) if raw.get("name") is not None else None,
                timestamp=(
                    str(raw["timestamp"]) if raw.get("timestamp") is not None else None
                ),
                latency_ms=_latency_ms(raw),
                total_cost=_as_float(raw.get("totalCost")),
                total_tokens=_extract_total_tokens(raw),
                level=str(raw["level"]) if raw.get("level") is not None else None,
                ui_url=_build_trace_ui_url(public_url, proj, tid),
            )
        )
    return LangfuseTraceListOut(
        items=items,
        page=page,
        limit=limit,
        total_items=_as_int(meta.get("totalItems")),
        total_pages=_as_int(meta.get("totalPages")),
    )


def get_langfuse_trace_detail(
    trace_id: str,
    *,
    settings: Settings | None = None,
    client: httpx.Client | None = None,
) -> LangfuseTraceDetailOut:
    if not _TRACE_ID_RE.fullmatch(trace_id):
        raise HTTPException(
            status_code=422, detail="trace_id must be 32 hex characters"
        )
    payload, public_url, default_project_id = _langfuse_get(
        f"/api/public/traces/{trace_id}", settings=settings, client=client
    )
    tid = str(payload.get("id") or trace_id)
    proj = (
        str(payload["projectId"])
        if isinstance(payload.get("projectId"), str) and payload.get("projectId")
        else default_project_id
    )
    raw_observations = payload.get("observations")
    raw_obs: list[Any] = raw_observations if isinstance(raw_observations, list) else []
    observations: list[LangfuseObservationOut] = []
    for raw in raw_obs:
        if not isinstance(raw, dict) or not raw.get("id"):
            continue
        calc_cost = _as_float(raw.get("calculatedTotalCost"))
        obs_cost = (
            calc_cost if calc_cost is not None else _as_float(raw.get("totalCost"))
        )
        observations.append(
            LangfuseObservationOut(
                id=str(raw["id"]),
                parent_observation_id=(
                    str(raw["parentObservationId"])
                    if raw.get("parentObservationId") is not None
                    else None
                ),
                type=str(raw["type"]) if raw.get("type") is not None else None,
                name=str(raw["name"]) if raw.get("name") is not None else None,
                model=str(raw["model"]) if raw.get("model") is not None else None,
                start_time=(
                    str(raw["startTime"]) if raw.get("startTime") is not None else None
                ),
                end_time=(
                    str(raw["endTime"]) if raw.get("endTime") is not None else None
                ),
                latency_ms=_latency_ms(raw),
                total_tokens=_extract_total_tokens(raw),
                total_cost=obs_cost,
                level=str(raw["level"]) if raw.get("level") is not None else None,
            )
        )
    return LangfuseTraceDetailOut(
        id=tid,
        name=str(payload["name"]) if payload.get("name") is not None else None,
        timestamp=(
            str(payload["timestamp"]) if payload.get("timestamp") is not None else None
        ),
        latency_ms=_latency_ms(payload),
        total_cost=_as_float(payload.get("totalCost")),
        total_tokens=_extract_total_tokens(payload),
        level=str(payload["level"]) if payload.get("level") is not None else None,
        ui_url=_build_trace_ui_url(public_url, proj, tid),
        observations=observations,
    )
