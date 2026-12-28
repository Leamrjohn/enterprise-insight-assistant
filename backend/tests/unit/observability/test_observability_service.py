from datetime import UTC, datetime, timedelta

import pytest
from app.modules.evaluation.workflow import evaluate_company_workflows
from app.modules.observability import service as obs_service
from app.modules.observability.platform_service import get_platform_companies
from app.modules.observability.service import (
    get_company_task_metrics,
    list_company_tasks,
)
from app.modules.organizations.models import Company, CompanyMember
from app.modules.workflow.audit.events_models import WorkflowEvent
from app.modules.workflow.audit.model_call import ModelCallRecord
from app.modules.workflow.audit.tool_call import ToolCallRecord
from app.modules.workflow.lifecycle.execution_attempt import TaskExecutionAttempt
from app.modules.workflow.models import AnalysisTask


def test_company_task_metrics_coalesces_an_empty_scope(db_session) -> None:
    company = Company(name="empty-metrics-company")
    db_session.add(company)
    db_session.flush()

    metrics = get_company_task_metrics(db_session, company_id=company.id)

    assert metrics.total_tasks == 0
    assert metrics.model_calls == 0
    assert metrics.model_tokens == 0
    assert metrics.model_cost == "0"


def test_company_task_metrics_are_scoped_and_aggregate_persisted_values(
    db_session, test_user
) -> None:
    company = Company(name="metrics-company")
    other_company = Company(name="other-metrics-company")
    db_session.add_all([company, other_company])
    db_session.flush()
    db_session.add(
        CompanyMember(
            user_id=test_user.id,
            company_id=company.id,
            role="owner",
            status="approved",
        )
    )
    tasks = [
        AnalysisTask(
            user_id=test_user.id,
            company_id=company.id,
            question="completed",
            status="completed",
            stage="completed",
            attempt_count=1,
            duration_ms=100,
            result_data={
                "knowledge_result": {"status": "succeeded"},
                "review_result": {"validation": {"citations_valid": True}},
            },
        ),
        AnalysisTask(
            user_id=test_user.id,
            company_id=company.id,
            question="partial",
            status="partial",
            stage="completed",
            attempt_count=3,
            duration_ms=300,
            result_data={
                "knowledge_result": {"status": "insufficient_evidence"},
                "review_result": {"validation": {"citations_valid": False}},
            },
        ),
        AnalysisTask(
            user_id=test_user.id,
            company_id=other_company.id,
            question="other tenant",
            status="failed",
            stage="completed",
            attempt_count=9,
            duration_ms=999,
        ),
    ]
    db_session.add_all(tasks)
    db_session.flush()
    db_session.add(
        ModelCallRecord(
            task_id=tasks[0].id,
            node_name="planner",
            provider="test",
            model_name="test-model",
            prompt_tokens=11,
            completion_tokens=7,
            cost=0.01,
            duration_ms=10,
            result_category="success",
        )
    )
    db_session.commit()

    metrics = get_company_task_metrics(db_session, company_id=company.id)

    assert metrics.total_tasks == 2
    assert metrics.terminal_tasks == 2
    assert metrics.completed_tasks == 1
    assert metrics.partial_tasks == 1
    assert metrics.failed_tasks == 0
    assert metrics.completion_rate == 0.5
    assert metrics.partial_rate == 0.5
    assert metrics.retry_count == 2
    assert metrics.duration_p50_ms == 100
    assert metrics.duration_p95_ms == 300
    assert metrics.model_calls == 1
    assert metrics.model_tokens == 18
    assert metrics.model_cost == "0.010000"
    assert metrics.rag_sufficient_rate == 0.5
    assert metrics.citation_failure_rate == 0.5


def test_incomplete_tasks_are_terminal_but_not_partial(db_session, test_user) -> None:
    """Decision 42 step 2a-1: incomplete joins the terminal denominator only."""
    company = Company(name="incomplete-metrics-company")
    db_session.add(company)
    db_session.flush()
    for status, error_type in (
        ("completed", None),
        ("partial", None),
        ("incomplete", "model_budget_exhausted"),
        ("failed", "sql_failed"),
    ):
        db_session.add(
            AnalysisTask(
                user_id=test_user.id,
                company_id=company.id,
                question=status,
                status=status,
                stage="completed",
                error_type=error_type,
            )
        )
    db_session.commit()

    metrics = get_company_task_metrics(db_session, company_id=company.id, days=7)

    assert metrics.terminal_tasks == 4
    assert metrics.incomplete_tasks == 1
    assert metrics.partial_tasks == 1
    assert metrics.completion_rate == 0.25
    assert metrics.partial_rate == 0.25
    assert [r.reason for r in metrics.failure_reasons] == ["sql_failed"]
    assert sum(day.incomplete_tasks for day in metrics.daily) == 1


def test_metrics_jsonb_edges_days_window_and_failure_reasons(
    db_session, test_user
) -> None:
    now = datetime.now(UTC)
    company = Company(name="edge-metrics-co")
    db_session.add(company)
    db_session.flush()
    rows = [
        # Outside 7-day window; included when days is None.
        AnalysisTask(
            user_id=test_user.id,
            company_id=company.id,
            question="old",
            status="completed",
            stage="completed",
            duration_ms=500,
            created_at=now - timedelta(days=10),
        ),
        # result_data is None / non-object / missing keys / null / string bool edges
        AnalysisTask(
            user_id=test_user.id,
            company_id=company.id,
            question="none",
            status="completed",
            stage="completed",
            duration_ms=100,
            result_data=None,
            created_at=now - timedelta(days=1),
        ),
        AnalysisTask(
            user_id=test_user.id,
            company_id=company.id,
            question="list",
            status="failed",
            stage="completed",
            error_type="PlannerOutputError",
            result_data=["not-an-object"],  # type: ignore[arg-type]
            created_at=now - timedelta(days=1),
        ),
        AnalysisTask(
            user_id=test_user.id,
            company_id=company.id,
            question="null-and-str",
            status="failed",
            stage="completed",
            error_type=None,
            result_data={
                "knowledge_result": {"status": None},
                "review_result": {"validation": {"citations_valid": "false"}},
            },
            created_at=now,
        ),
        AnalysisTask(
            user_id=test_user.id,
            company_id=company.id,
            question="null-citation",
            status="completed",
            stage="completed",
            duration_ms=300,
            result_data={
                "knowledge_result": {"status": "succeeded"},
                "review_result": {"validation": {"citations_valid": None}},
            },
            created_at=now,
        ),
        AnalysisTask(
            user_id=test_user.id,
            company_id=company.id,
            question="bool-false",
            status="partial",
            stage="completed",
            result_data={
                "knowledge_result": {"status": "failed"},
                "review_result": {"validation": {"citations_valid": False}},
            },
            created_at=now,
        ),
    ]
    db_session.add_all(rows)
    db_session.commit()

    full = get_company_task_metrics(db_session, company_id=company.id)
    assert full.total_tasks == 6
    assert full.daily == []
    assert full.rag_sufficient_rate == 0.5  # 1 succeeded / 2 non-null statuses
    assert full.citation_failure_rate == pytest.approx(1 / 3)  # only bool False
    assert [(r.reason, r.count) for r in full.failure_reasons] == [
        ("PlannerOutputError", 1),
        ("unknown", 1),
    ]

    win = get_company_task_metrics(db_session, company_id=company.id, days=7)
    assert win.total_tasks == 5  # 10-day-old task excluded
    assert len(win.daily) == 7
    assert sum(d.total_tasks for d in win.daily) == 5
    assert sum(1 for d in win.daily if d.total_tasks == 0) == 5


@pytest.mark.parametrize(
    ("role", "expected_status"),
    [("owner", 200), ("admin", 200), ("analyst", 403), ("viewer", 403)],
)
def test_observability_endpoints_enforce_role_permissions(
    client, db_session, test_user, role: str, expected_status: int
) -> None:
    company = Company(name=f"role-co-{role}")
    db_session.add(company)
    db_session.flush()
    db_session.add(
        CompanyMember(
            user_id=test_user.id, company_id=company.id, role=role, status="approved"
        )
    )
    task = AnalysisTask(
        user_id=test_user.id,
        company_id=company.id,
        question="secret question",
        status="completed",
        stage="completed",
    )
    db_session.add(task)
    db_session.commit()

    assert client.get("/observability/task-metrics").status_code == expected_status
    assert client.get("/observability/tasks").status_code == expected_status
    assert (
        client.get(f"/observability/tasks/{task.id}/trace").status_code
        == expected_status
    )


def test_tasks_list_trace_whitelist_isolation_validation_and_truncation(
    client, db_session, test_user, monkeypatch
) -> None:
    now = datetime.now(UTC)
    co_a = Company(name="co-a")
    co_b = Company(name="co-b")
    db_session.add_all([co_a, co_b])
    db_session.flush()
    db_session.add(
        CompanyMember(
            user_id=test_user.id, company_id=co_a.id, role="admin", status="approved"
        )
    )
    t1 = AnalysisTask(
        user_id=test_user.id,
        company_id=co_a.id,
        question="secret-q1",
        status="failed",
        stage="completed",
        error_type="TimeoutError",
        error_message="raw vendor traceback",
        trace_context="00-0123456789abcdef0123456789abcdef-0123456789abcdef-01",
        created_at=now - timedelta(hours=2),
    )
    t2 = AnalysisTask(
        user_id=test_user.id,
        company_id=co_a.id,
        question="secret-q2",
        status="completed",
        stage="completed",
        duration_ms=250,
        created_at=now - timedelta(hours=1),
    )
    t_other = AnalysisTask(
        user_id=test_user.id,
        company_id=co_b.id,
        question="other-co-secret",
        status="completed",
        stage="completed",
    )
    db_session.add_all([t1, t2, t_other])
    db_session.flush()
    att = TaskExecutionAttempt(
        task_id=t1.id,
        execution_id="exec-trace-1",
        status="failed",
        lease_expires_at=now + timedelta(minutes=5),
    )
    db_session.add(att)
    db_session.flush()
    db_session.add_all(
        [
            WorkflowEvent(
                task_id=t1.id,
                execution_attempt_id=att.id,
                company_id=co_a.id,
                sequence=2,
                event_type="node_finished",
                node_name="planner",
                status="failed",
                details={"secret_prompt": "do-not-expose"},
            ),
            WorkflowEvent(
                task_id=t1.id,
                execution_attempt_id=att.id,
                company_id=co_a.id,
                sequence=1,
                event_type="node_started",
                node_name="planner",
                status="running",
                details={"raw_sql": "SELECT *"},
            ),
            WorkflowEvent(
                task_id=t1.id,
                execution_attempt_id=att.id,
                company_id=co_a.id,
                sequence=3,
                event_type="task_failed",
                node_name="planner",
                status="failed",
            ),
            ModelCallRecord(
                task_id=t1.id,
                execution_attempt_id=att.id,
                node_name="planner",
                provider="deepseek",
                model_name="deepseek-chat",
                prompt_tokens=10,
                completion_tokens=5,
                cost=0.001,
                duration_ms=40,
                context_manifest={"messages": ["secret"]},
                resource_usage={
                    "context_tokens": {"system": 10},
                    "finish_reason": "stop",
                    "served_model": "deepseek-chat-2026",
                    "prompt_cache_hit_tokens": 4,
                },
                result_category="success",
            ),
            ToolCallRecord(
                task_id=t1.id,
                execution_attempt_id=att.id,
                tool_name="sql_query",
                status="succeeded",
                duration_ms=12,
                metadata_json={"rows": [{"secret": 1}]},
            ),
        ]
    )
    db_session.commit()

    # HTTP days=7 / 30 succeed and return daily buckets; invalid values return 422
    m7 = client.get("/observability/task-metrics", params={"days": 7})
    assert m7.status_code == 200
    assert len(m7.json()["daily"]) == 7
    m30 = client.get("/observability/task-metrics", params={"days": 30})
    assert m30.status_code == 200
    assert len(m30.json()["daily"]) == 30
    assert (
        client.get("/observability/task-metrics", params={"days": 14}).status_code
        == 422
    )
    assert (
        client.get(
            "/observability/tasks",
            params={"since": now.isoformat(), "until": now.isoformat()},
        ).status_code
        == 422
    )
    assert client.get("/observability/tasks", params={"limit": 101}).status_code == 422

    # Cursor pagination + tenant isolation
    p1 = client.get("/observability/tasks", params={"limit": 1})
    assert p1.status_code == 200
    body1 = p1.json()
    assert body1["has_more"] is True
    assert [it["id"] for it in body1["items"]] == [t2.id]
    p2 = client.get(
        "/observability/tasks", params={"limit": 1, "cursor": body1["next_cursor"]}
    )
    assert p2.status_code == 200
    body2 = p2.json()
    assert body2["has_more"] is False
    assert [it["id"] for it in body2["items"]] == [t1.id]

    # Exact whitelist keys on task item (no question / error_message / trace_context)
    expected_task_keys = {
        "id",
        "conversation_id",
        "data_source_id",
        "data_source_name",
        "status",
        "stage",
        "error_type",
        "attempt_count",
        "duration_ms",
        "model_calls",
        "model_tokens",
        "model_cost",
        "created_at",
        "started_at",
        "completed_at",
    }
    assert set(body2["items"][0].keys()) == expected_task_keys
    assert body2["items"][0]["model_cost"] == "0.001000"

    # Cross-tenant trace returns 404
    assert client.get(f"/observability/tasks/{t_other.id}/trace").status_code == 404

    # Trace ordering, exact whitelist keys, and truncation flag
    monkeypatch.setattr(obs_service, "TRACE_RECORD_LIMIT", 2)
    tr = client.get(f"/observability/tasks/{t1.id}/trace")
    assert tr.status_code == 200
    tbody = tr.json()
    assert set(tbody.keys()) == {
        "task",
        "events",
        "model_calls",
        "tool_calls",
        "truncated",
    }
    assert tbody["truncated"] is True
    assert [e["sequence"] for e in tbody["events"]] == [1, 2]
    assert set(tbody["task"].keys()) == expected_task_keys
    assert set(tbody["events"][0].keys()) == {
        "id",
        "execution_attempt_id",
        "sequence",
        "event_type",
        "node_name",
        "tool_name",
        "status",
        "error_code",
        "duration_ms",
        "created_at",
    }
    assert set(tbody["model_calls"][0].keys()) == {
        "id",
        "execution_attempt_id",
        "node_name",
        "provider",
        "model_name",
        "prompt_version",
        "served_model",
        "prompt_cache_hit_tokens",
        "prompt_cache_miss_tokens",
        "billing_status",
        "prompt_tokens",
        "completion_tokens",
        "cost",
        "duration_ms",
        "result_category",
        "error_code",
        "created_at",
    }
    assert tbody["model_calls"][0]["served_model"] == "deepseek-chat-2026"
    assert tbody["model_calls"][0]["prompt_cache_hit_tokens"] == 4
    assert tbody["model_calls"][0]["prompt_cache_miss_tokens"] is None
    assert set(tbody["tool_calls"][0].keys()) == {
        "id",
        "execution_attempt_id",
        "tool_name",
        "tool_contract_version",
        "status",
        "error_code",
        "error_class",
        "attempt_no",
        "duration_ms",
        "created_at",
    }


def test_partial_answers_stay_out_of_the_completed_count(db_session, test_user) -> None:
    """Decision 42 step 2a-2: counts, list and filter agree on what is partial."""
    company = Company(name="partial-answer-metrics-company")
    db_session.add(company)
    db_session.flush()
    for status, kind in (
        ("partial", None),  # finished before 2a-2
        ("completed", "partial_answer"),
        ("completed", "full_answer"),
        ("completed", None),
    ):
        db_session.add(
            AnalysisTask(
                user_id=test_user.id,
                company_id=company.id,
                question="q",
                status=status,
                stage="completed",
                result_data={"answer_result": {"kind": kind}} if kind else None,
            )
        )
    db_session.commit()

    metrics = get_company_task_metrics(db_session, company_id=company.id, days=7)
    partial = list_company_tasks(db_session, company_id=company.id, status="partial")
    completed = list_company_tasks(
        db_session, company_id=company.id, status="completed"
    )

    assert (metrics.completed_tasks, metrics.partial_tasks) == (2, 2)
    assert metrics.completion_rate == 0.5
    assert sum(day.partial_tasks for day in metrics.daily) == 2
    assert [item.status for item in partial.items] == ["partial"] * 2
    assert [item.status for item in completed.items] == ["completed"] * 2
    workflows = evaluate_company_workflows(db_session, company_id=company.id)
    assert (workflows.completed_runs, workflows.partial_runs) == (2, 2)
    (platform,) = [
        row
        for row in get_platform_companies(db_session.connection()).items
        if row.company_id == company.id
    ]
    assert (platform.completed_tasks, platform.partial_tasks) == (2, 2)


def test_task_trace_filters_invalid_and_non_allowlisted_resource_usage(
    db_session, test_user
) -> None:
    from app.modules.observability.service import get_company_task_trace

    company = Company(name="trace-telemetry-filter-co")
    db_session.add(company)
    db_session.flush()
    task = AnalysisTask(
        user_id=test_user.id,
        company_id=company.id,
        question="q",
        status="completed",
        stage="completed",
    )
    db_session.add(task)
    db_session.flush()
    db_session.add_all(
        [
            ModelCallRecord(
                task_id=task.id,
                node_name="planner",
                provider="openai",
                model_name="gpt-4o-mini",
                prompt_tokens=10,
                completion_tokens=2,
                duration_ms=10,
                resource_usage={
                    "context_tokens": {"user": 10},
                    "served_model": "   ",
                    "prompt_cache_hit_tokens": True,
                    "prompt_cache_miss_tokens": -1,
                },
                result_category="success",
            ),
            ModelCallRecord(
                task_id=task.id,
                node_name="data",
                provider="deepseek",
                model_name="deepseek-chat",
                prompt_tokens=8,
                completion_tokens=3,
                duration_ms=12,
                resource_usage={
                    "served_model": "deepseek-v3",
                    "prompt_cache_hit_tokens": 0,
                    "prompt_cache_miss_tokens": 8,
                },
                result_category="success",
            ),
        ]
    )
    db_session.commit()

    trace = get_company_task_trace(db_session, company_id=company.id, task_id=task.id)
    assert trace is not None
    first, second = trace.model_calls
    assert (
        first.served_model,
        first.prompt_cache_hit_tokens,
        first.prompt_cache_miss_tokens,
    ) == (None, None, None)
    assert (
        second.served_model,
        second.prompt_cache_hit_tokens,
        second.prompt_cache_miss_tokens,
    ) == ("deepseek-v3", 0, 8)
    assert "resource_usage" not in first.model_dump()
    assert "context_tokens" not in first.model_dump()


def test_get_company_task_trace_maps_only_allowed_telemetry_without_db() -> None:
    from types import SimpleNamespace

    from app.modules.observability.service import get_company_task_trace

    now = datetime.now(UTC)
    task_row = SimpleNamespace(
        _mapping={
            "id": 7,
            "conversation_id": 3,
            "data_source_id": None,
            "data_source_name": None,
            "status": "completed",
            "stage": "completed",
            "error_type": None,
            "attempt_count": 1,
            "duration_ms": 50,
            "model_calls": 1,
            "model_tokens": 12,
            "model_cost": "0.001000",
            "created_at": now,
            "started_at": now,
            "completed_at": now,
        }
    )
    call_rows = [
        SimpleNamespace(
            _mapping={
                "id": 11,
                "execution_attempt_id": 2,
                "node_name": "planner",
                "provider": "openai",
                "model_name": "gpt-4o-mini",
                "prompt_version": "prompts@abc",
                "billing_status": "settled",
                "prompt_tokens": 10,
                "completion_tokens": 2,
                "cost": "0.001000",
                "duration_ms": 40,
                "result_category": "success",
                "error_code": None,
                "resource_usage": {
                    "context_tokens": {"system": 10},
                    "finish_reason": "stop",
                    "served_model": "gpt-4o-mini-2024-07-18",
                    "prompt_cache_hit_tokens": 0,
                },
                "created_at": now,
            }
        ),
        SimpleNamespace(
            _mapping={
                "id": 12,
                "execution_attempt_id": 2,
                "node_name": "data",
                "provider": "deepseek",
                "model_name": "deepseek-chat",
                "prompt_version": "prompts@abc",
                "billing_status": "settled",
                "prompt_tokens": 20,
                "completion_tokens": 5,
                "cost": None,
                "duration_ms": 30,
                "result_category": "success",
                "error_code": None,
                "resource_usage": {
                    "served_model": False,
                    "prompt_cache_hit_tokens": True,
                    "prompt_cache_miss_tokens": -2,
                },
                "created_at": now,
            }
        ),
    ]

    class _FakeResult:
        def __init__(self, rows):
            self._rows = rows

        def one_or_none(self):
            return self._rows[0] if self._rows else None

        def all(self):
            return self._rows

    class _FakeDb:
        def __init__(self):
            self.sqls: list[str] = []
            self._responses = [[task_row], [], call_rows, []]

        def execute(self, statement, params=None):
            self.sqls.append(str(statement))
            return _FakeResult(self._responses.pop(0))

    fake_db = _FakeDb()
    trace = get_company_task_trace(fake_db, company_id=1, task_id=7)  # type: ignore[arg-type]

    assert trace is not None
    assert "resource_usage" in fake_db.sqls[2]
    first, second = trace.model_calls
    assert first.served_model == "gpt-4o-mini-2024-07-18"
    assert first.prompt_cache_hit_tokens == 0
    assert first.prompt_cache_miss_tokens is None
    assert (
        second.served_model,
        second.prompt_cache_hit_tokens,
        second.prompt_cache_miss_tokens,
    ) == (None, None, None)
    dumped = first.model_dump()
    assert "resource_usage" not in dumped
    assert "context_tokens" not in dumped
    assert "finish_reason" not in dumped
