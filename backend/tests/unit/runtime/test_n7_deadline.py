"""N-7: the task deadline always ends the task; no layer turns it into a failure."""

import pytest
from app.db.session import engine
from app.modules.analysis.data import sql_tool
from app.modules.analysis.tool_protocol import ToolInput
from app.modules.runtime import tool_loop
from celery.exceptions import SoftTimeLimitExceeded


def _deadline(*_args, **_kwargs):
    raise SoftTimeLimitExceeded()


def test_sql_tool_lets_the_deadline_through(monkeypatch):
    monkeypatch.setattr(sql_tool, "execute_readonly_sql", _deadline)
    tool = sql_tool.SQLTool()
    with pytest.raises(SoftTimeLimitExceeded):
        tool.execute(ToolInput(parameters={"sql": "select 1"}))


def test_tool_loop_handler_lets_the_deadline_through():
    with pytest.raises(SoftTimeLimitExceeded):
        tool_loop._call_handler(_deadline, None, "x")


def test_the_platform_database_connect_has_a_deadline():
    with engine.connect() as connection:
        parameters = connection.connection.dbapi_connection.info.get_parameters()
    assert parameters["connect_timeout"] == "5"


def test_a_stuck_worker_stops_renewing_its_lease(monkeypatch):
    import time
    from types import SimpleNamespace

    from app.modules.workflow import tasks

    renewals = []
    monkeypatch.setattr(tasks, "execution_heartbeat_interval_seconds", lambda: 0.01)
    monkeypatch.setattr(tasks, "DEADLINE_GRACE_SECONDS", 0.02)
    monkeypatch.setattr(
        tasks,
        "get_settings",
        lambda: SimpleNamespace(analysis_task_max_wall_seconds=0),
    )
    monkeypatch.setattr(
        tasks, "SessionLocal", lambda: SimpleNamespace(close=lambda: None)
    )
    monkeypatch.setattr(
        tasks, "renew_execution_lease", lambda *_a, **_k: renewals.append(1) or True
    )
    execution = SimpleNamespace(attempt=SimpleNamespace(task_id=1, execution_id="e"))
    with tasks._maintain_execution_lease(execution):
        time.sleep(0.3)  # the main thread is "stuck" far past its deadline
    assert len(renewals) <= 2
