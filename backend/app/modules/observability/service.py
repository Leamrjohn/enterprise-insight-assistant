"""Aggregate only persisted, non-sensitive task telemetry for one company."""

from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from app.modules.observability.schemas import (
    DailyTaskMetricOut,
    FailureReasonCountOut,
    ObservabilityTaskItemOut,
    ObservabilityTaskListOut,
    TaskMetricsOut,
    TaskTraceEventOut,
    TaskTraceModelCallOut,
    TaskTraceOut,
    TaskTraceToolCallOut,
)
from sqlalchemy import text
from sqlalchemy.orm import Session

TRACE_RECORD_LIMIT = 500

# Decision 42 step 2a-2: a partial answer is a completed task.  Statistics, the
# task list and its filter keep showing it as partial, like tasks from before.
# needs_clarification is waiting_user in rows from before that status.
SHOWN_STATUS = """CASE
    WHEN t.status = 'completed'
     AND t.result_data->'answer_result'->>'kind' = 'partial_answer'
    THEN 'partial'
    WHEN t.status = 'needs_clarification' THEN 'waiting_user'
    ELSE t.status END"""

_METRICS_TASK_SELECT = f"""
    SELECT
        COUNT(*) AS total_tasks,
        COUNT(*) FILTER (WHERE {SHOWN_STATUS} = 'completed') AS completed_tasks,
        COUNT(*) FILTER (WHERE {SHOWN_STATUS} = 'partial') AS partial_tasks,
        COUNT(*) FILTER (WHERE t.status = 'incomplete') AS incomplete_tasks,
        COUNT(*) FILTER (WHERE t.status = 'failed') AS failed_tasks,
        COUNT(*) FILTER (WHERE t.status = 'cancelled') AS cancelled_tasks,
        COALESCE(SUM(GREATEST(t.attempt_count - 1, 0)), 0) AS retry_count,
        PERCENTILE_DISC(0.5) WITHIN GROUP (ORDER BY t.duration_ms)
            FILTER (WHERE t.duration_ms IS NOT NULL) AS duration_p50_ms,
        PERCENTILE_DISC(0.95) WITHIN GROUP (ORDER BY t.duration_ms)
            FILTER (WHERE t.duration_ms IS NOT NULL) AS duration_p95_ms,
        COUNT(*) FILTER (
            WHERE jsonb_typeof(t.result_data) = 'object'
              AND jsonb_typeof(t.result_data->'knowledge_result') = 'object'
              AND (t.result_data->'knowledge_result') ? 'status'
              AND jsonb_typeof(t.result_data->'knowledge_result'->'status') <> 'null'
        ) AS measured_knowledge,
        COUNT(*) FILTER (
            WHERE jsonb_typeof(t.result_data) = 'object'
              AND jsonb_typeof(t.result_data->'knowledge_result') = 'object'
              AND jsonb_typeof(t.result_data->'knowledge_result'->'status') = 'string'
              AND t.result_data->'knowledge_result'->>'status' = 'succeeded'
        ) AS sufficient_knowledge,
        COUNT(*) FILTER (
            WHERE jsonb_typeof(t.result_data) = 'object'
              AND jsonb_typeof(t.result_data->'review_result') = 'object'
              AND jsonb_typeof(t.result_data->'review_result'->'validation') = 'object'
              AND (t.result_data->'review_result'->'validation') ? 'citations_valid'
        ) AS measured_citations,
        COUNT(*) FILTER (
            WHERE jsonb_typeof(t.result_data) = 'object'
              AND jsonb_typeof(t.result_data->'review_result') = 'object'
              AND jsonb_typeof(t.result_data->'review_result'->'validation') = 'object'
              AND jsonb_typeof(
                  t.result_data->'review_result'->'validation'->'citations_valid'
              ) = 'boolean'
              AND t.result_data->'review_result'->'validation'->>'citations_valid' = 'false'
        ) AS failed_citations
    FROM analysis_tasks t
"""

_TASK_ITEM_SELECT = f"""
    SELECT
        t.id, t.conversation_id, t.data_source_id,
        ds.name AS data_source_name,
        {SHOWN_STATUS} AS status, t.stage, t.error_type, t.attempt_count, t.duration_ms,
        COALESCE(m.model_calls, 0) AS model_calls,
        COALESCE(m.model_tokens, 0) AS model_tokens,
        COALESCE(m.model_cost, 0) AS model_cost,
        t.created_at, t.started_at, t.completed_at
    FROM analysis_tasks t
    LEFT JOIN business_data_sources ds
        ON ds.id = t.data_source_id AND ds.company_id = t.company_id
    LEFT JOIN LATERAL (
        SELECT
            COUNT(*) AS model_calls,
            COALESCE(SUM(mc.prompt_tokens + mc.completion_tokens), 0) AS model_tokens,
            COALESCE(SUM(mc.cost), 0) AS model_cost
        FROM model_call_records mc
        WHERE mc.task_id = t.id
    ) m ON TRUE
"""


def as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _cost_str(value: object) -> str:
    return str(Decimal(str(value))) if value is not None else "0"


def _extract_model_call_telemetry(
    resource_usage: object,
) -> dict[str, str | int | None]:
    if not isinstance(resource_usage, dict):
        return {
            "served_model": None,
            "prompt_cache_hit_tokens": None,
            "prompt_cache_miss_tokens": None,
        }
    raw_served = resource_usage.get("served_model")
    served_model = (
        raw_served.strip()
        if isinstance(raw_served, str) and raw_served.strip()
        else None
    )
    raw_hit = resource_usage.get("prompt_cache_hit_tokens")
    hit_tokens = (
        raw_hit
        if isinstance(raw_hit, int) and not isinstance(raw_hit, bool) and raw_hit >= 0
        else None
    )
    raw_miss = resource_usage.get("prompt_cache_miss_tokens")
    miss_tokens = (
        raw_miss
        if isinstance(raw_miss, int)
        and not isinstance(raw_miss, bool)
        and raw_miss >= 0
        else None
    )
    return {
        "served_model": served_model,
        "prompt_cache_hit_tokens": hit_tokens,
        "prompt_cache_miss_tokens": miss_tokens,
    }


def _row_to_task_item(row: Any) -> ObservabilityTaskItemOut:
    data = dict(row._mapping)
    data["model_cost"] = _cost_str(data["model_cost"])
    return ObservabilityTaskItemOut.model_validate(data)


def get_company_task_metrics(
    db: Session, *, company_id: int, days: int | None = None
) -> TaskMetricsOut:
    params: dict[str, Any] = {"company_id": company_id}
    where_sql = "WHERE t.company_id = :company_id"
    start_date = None
    if days is not None:
        start_date = datetime.now(UTC).date() - timedelta(days=days - 1)
        params["since"] = datetime.combine(start_date, time.min, tzinfo=UTC)
        where_sql += " AND t.created_at >= :since"

    agg = db.execute(text(f"{_METRICS_TASK_SELECT} {where_sql}"), params).one()
    completed, partial = int(agg.completed_tasks), int(agg.partial_tasks)
    incomplete = int(agg.incomplete_tasks)
    failed, cancelled = int(agg.failed_tasks), int(agg.cancelled_tasks)
    # Decision 42: incomplete is terminal; partial_rate counts partial answers only.
    terminal = completed + partial + incomplete + failed + cancelled

    mc = db.execute(
        text(
            f"""
            SELECT COUNT(mc.id) AS model_calls,
                   COALESCE(SUM(mc.prompt_tokens + mc.completion_tokens), 0) AS model_tokens,
                   COALESCE(SUM(mc.cost), 0) AS model_cost
            FROM model_call_records mc
            JOIN analysis_tasks t ON t.id = mc.task_id
            {where_sql}
            """
        ),
        params,
    ).one()

    reason_rows = db.execute(
        text(
            f"""
            SELECT COALESCE(NULLIF(t.error_type, ''), 'unknown') AS reason, COUNT(*) AS cnt
            FROM analysis_tasks t
            {where_sql} AND t.status = 'failed'
            GROUP BY 1 ORDER BY cnt DESC, reason ASC
            """
        ),
        params,
    ).all()
    failure_reasons = [
        FailureReasonCountOut(reason=row.reason, count=int(row.cnt))
        for row in reason_rows
    ]

    daily: list[DailyTaskMetricOut] = []
    if days is not None and start_date is not None:
        daily_rows = db.execute(
            text(
                f"""
                SELECT (t.created_at AT TIME ZONE 'UTC')::date AS day,
                       COUNT(*) AS total_tasks,
                       COUNT(*) FILTER (WHERE {SHOWN_STATUS} = 'completed') AS completed_tasks,
                       COUNT(*) FILTER (WHERE {SHOWN_STATUS} = 'partial') AS partial_tasks,
                       COUNT(*) FILTER (WHERE t.status = 'incomplete') AS incomplete_tasks,
                       COUNT(*) FILTER (WHERE t.status = 'failed') AS failed_tasks,
                       COUNT(*) FILTER (WHERE t.status = 'cancelled') AS cancelled_tasks
                FROM analysis_tasks t
                {where_sql} GROUP BY 1
                """
            ),
            params,
        ).all()
        by_day = {row.day: row for row in daily_rows}
        for offset in range(days):
            day = start_date + timedelta(days=offset)
            row = by_day.get(day)
            d_comp = int(row.completed_tasks) if row else 0
            d_part = int(row.partial_tasks) if row else 0
            d_inc = int(row.incomplete_tasks) if row else 0
            d_fail = int(row.failed_tasks) if row else 0
            d_canc = int(row.cancelled_tasks) if row else 0
            d_term = d_comp + d_part + d_inc + d_fail + d_canc
            daily.append(
                DailyTaskMetricOut(
                    date=day.isoformat(),
                    total_tasks=int(row.total_tasks) if row else 0,
                    completed_tasks=d_comp,
                    partial_tasks=d_part,
                    incomplete_tasks=d_inc,
                    failed_tasks=d_fail,
                    cancelled_tasks=d_canc,
                    completion_rate=(d_comp / d_term if d_term else 0.0),
                )
            )

    measured_k, measured_c = int(agg.measured_knowledge), int(agg.measured_citations)
    return TaskMetricsOut(
        total_tasks=int(agg.total_tasks),
        terminal_tasks=terminal,
        completed_tasks=completed,
        partial_tasks=partial,
        incomplete_tasks=incomplete,
        failed_tasks=failed,
        cancelled_tasks=cancelled,
        completion_rate=(completed / terminal if terminal else 0.0),
        partial_rate=(partial / terminal if terminal else 0.0),
        retry_count=int(agg.retry_count),
        duration_p50_ms=(
            int(agg.duration_p50_ms) if agg.duration_p50_ms is not None else None
        ),
        duration_p95_ms=(
            int(agg.duration_p95_ms) if agg.duration_p95_ms is not None else None
        ),
        model_calls=int(mc.model_calls),
        model_tokens=int(mc.model_tokens),
        model_cost=_cost_str(mc.model_cost),
        rag_sufficient_rate=(
            int(agg.sufficient_knowledge) / measured_k if measured_k else None
        ),
        citation_failure_rate=(
            int(agg.failed_citations) / measured_c if measured_c else None
        ),
        daily=daily,
        failure_reasons=failure_reasons,
    )


def list_company_tasks(
    db: Session,
    *,
    company_id: int,
    status: str | None = None,
    data_source_id: int | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    cursor: int | None = None,
    limit: int = 20,
) -> ObservabilityTaskListOut:
    if status == "needs_clarification":
        status = "waiting_user"  # shown under the new name, see SHOWN_STATUS
    conditions = ["t.company_id = :company_id"]
    params: dict[str, Any] = {"company_id": company_id, "fetch_limit": limit + 1}
    filters: list[tuple[str, str, Any]] = [
        ("status", f"{SHOWN_STATUS} = :status", status),
        ("data_source_id", "t.data_source_id = :data_source_id", data_source_id),
        ("since", "t.created_at >= :since", as_utc(since) if since else None),
        ("until", "t.created_at < :until", as_utc(until) if until else None),
        ("cursor", "t.id < :cursor", cursor),
    ]
    for key, clause, val in filters:
        if val is not None:
            conditions.append(clause)
            params[key] = val

    rows = db.execute(
        text(
            f"{_TASK_ITEM_SELECT} WHERE {' AND '.join(conditions)} "
            "ORDER BY t.id DESC LIMIT :fetch_limit"
        ),
        params,
    ).all()
    has_more = len(rows) > limit
    items = [_row_to_task_item(row) for row in rows[:limit]]
    return ObservabilityTaskListOut(
        items=items,
        next_cursor=items[-1].id if has_more and items else None,
        has_more=has_more,
    )


def get_company_task_trace(
    db: Session, *, company_id: int, task_id: int
) -> TaskTraceOut | None:
    task_row = db.execute(
        text(
            f"{_TASK_ITEM_SELECT} WHERE t.id = :task_id AND t.company_id = :company_id"
        ),
        {"task_id": task_id, "company_id": company_id},
    ).one_or_none()
    if task_row is None:
        return None

    params = {"task_id": task_id, "fetch_limit": TRACE_RECORD_LIMIT + 1}
    event_rows = db.execute(
        text(
            "SELECT id, execution_attempt_id, sequence, event_type, node_name, "
            "tool_name, status, error_code, duration_ms, created_at "
            "FROM workflow_events WHERE task_id = :task_id "
            "ORDER BY execution_attempt_id ASC, sequence ASC, id ASC LIMIT :fetch_limit"
        ),
        params,
    ).all()
    call_rows = db.execute(
        text(
            "SELECT id, execution_attempt_id, node_name, provider, model_name, "
            "prompt_version, billing_status, prompt_tokens, completion_tokens, "
            "cost, duration_ms, result_category, error_code, resource_usage, "
            "created_at "
            "FROM model_call_records WHERE task_id = :task_id "
            "ORDER BY execution_attempt_id ASC NULLS LAST, id ASC LIMIT :fetch_limit"
        ),
        params,
    ).all()
    tool_rows = db.execute(
        text(
            "SELECT id, execution_attempt_id, tool_name, tool_contract_version, "
            "status, error_code, error_class, attempt_no, duration_ms, created_at "
            "FROM tool_call_records WHERE task_id = :task_id "
            "ORDER BY execution_attempt_id ASC NULLS LAST, id ASC LIMIT :fetch_limit"
        ),
        params,
    ).all()

    truncated = any(
        len(rows) > TRACE_RECORD_LIMIT for rows in (event_rows, call_rows, tool_rows)
    )
    model_calls: list[TaskTraceModelCallOut] = []
    for row in call_rows[:TRACE_RECORD_LIMIT]:
        data = dict(row._mapping)
        resource_usage = data.pop("resource_usage", None)
        data.update(_extract_model_call_telemetry(resource_usage))
        data["cost"] = (
            str(Decimal(str(data["cost"]))) if data["cost"] is not None else None
        )
        model_calls.append(TaskTraceModelCallOut.model_validate(data))

    return TaskTraceOut(
        task=_row_to_task_item(task_row),
        events=[
            TaskTraceEventOut.model_validate(dict(r._mapping))
            for r in event_rows[:TRACE_RECORD_LIMIT]
        ],
        model_calls=model_calls,
        tool_calls=[
            TaskTraceToolCallOut.model_validate(dict(r._mapping))
            for r in tool_rows[:TRACE_RECORD_LIMIT]
        ],
        truncated=truncated,
    )
