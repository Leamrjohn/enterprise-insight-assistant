import io
import json
import logging
from contextlib import contextmanager, nullcontext

from app.core import logging as app_logging
from app.core.config.settings import Settings
from app.core.logging import JsonFormatter


def test_json_formatter_keeps_planner_retry_observability_fields() -> None:
    record = logging.LogRecord(
        name="app.modules.analysis.planner.planning",
        level=logging.WARNING,
        pathname=__file__,
        lineno=1,
        msg="Planner model call failed; waiting before retry",
        args=(),
        exc_info=None,
    )
    record.attempt = 1
    record.next_attempt = 2
    record.delay_seconds = 1.0
    record.error_type = "RetryableModelError"

    payload = json.loads(JsonFormatter().format(record))

    assert payload["attempt"] == 1
    assert payload["next_attempt"] == 2
    assert payload["delay_seconds"] == 1.0
    assert payload["error_type"] == "RetryableModelError"


def _record(message: str, *, exc_info=None) -> logging.LogRecord:
    return logging.LogRecord(
        name="app.modules.workflow.tasks",
        level=logging.ERROR,
        pathname=__file__,
        lineno=1,
        msg=message,
        args=(),
        exc_info=exc_info,
    )


def test_json_formatter_keeps_counts_needed_to_diagnose_model_answers() -> None:
    record = logging.LogRecord("app.x", logging.INFO, "f.py", 1, "m", (), None)
    fields = {
        "model": "m",
        "prompt_tokens": 7,
        "completion_tokens": 3,
        "sentences": 4,
        "removed": 1,
        "qualifications_proposed": 2,
        "qualifications_kept": 0,
        "context_node": "evidence_review",
        "context_tokens": 3000,
        "context_budget_tokens": 4000,
        "context_left_out": ["x"],
        "context_compressed": ["data_result"],
        "context_over_budget": False,
    }
    for key, value in fields.items():
        setattr(record, key, value)

    payload = json.loads(JsonFormatter().format(record))

    assert {key: payload[key] for key in fields} == fields


def test_json_formatter_carries_task_and_execution_attempt_ids() -> None:
    from app.core.logging import execution_attempt_id_context, task_id_context

    task_token = task_id_context.set(205)
    attempt_token = execution_attempt_id_context.set(31)
    try:
        payload = json.loads(JsonFormatter().format(_record("node finished")))
    finally:
        task_id_context.reset(task_token)
        execution_attempt_id_context.reset(attempt_token)

    assert payload["task_id"] == 205
    assert payload["execution_attempt_id"] == 31
    assert payload["component"] == "workflow"


def test_json_formatter_omits_task_ids_outside_task_scope() -> None:
    payload = json.loads(JsonFormatter().format(_record("api request")))

    assert "task_id" not in payload
    assert "execution_attempt_id" not in payload


def test_json_formatter_redacts_sensitive_text_in_message_and_exception() -> None:
    secrets = [
        "sk-live123456",
        "alice@example.com",
        "+86 138-0013-8000",
        "api_key=abc123",
        "Bearer eyJhbGciOi",
    ]
    message = "call failed: " + " | ".join(secrets)
    try:
        raise RuntimeError("provider said password: hunter2")
    except RuntimeError:
        import sys

        record = _record(message, exc_info=sys.exc_info())

    line = JsonFormatter().format(record)
    payload = json.loads(line)

    for secret in [*secrets, "hunter2"]:
        assert secret not in line
    assert payload["message"].startswith("call failed: ")
    assert "[REDACTED]" in payload["exception"]


def test_console_formatter_is_redacted_json_line() -> None:
    from app.core.logging import build_console_formatter

    line = build_console_formatter().format(_record("token sk-abc999 leaked"))

    assert "\n" not in line
    assert "sk-abc999" not in line
    assert json.loads(line)["level"] == "ERROR"


def test_celery_worker_logging_uses_project_configuration(monkeypatch) -> None:
    import app.core.celery_app as celery_module
    from celery.signals import setup_logging

    calls = []
    monkeypatch.setattr(
        celery_module, "configure_logging", lambda settings: calls.append(settings)
    )

    # Celery skips its own plain-text root handler only when a receiver exists.
    responses = setup_logging.send(
        sender=None, loglevel="INFO", logfile=None, format="", colorize=False
    )

    assert responses
    assert calls == [celery_module.settings]


@contextmanager
def _isolated_root_logging(monkeypatch):
    root = logging.getLogger()
    saved_handlers = list(root.handlers)
    saved_level = root.level
    monkeypatch.setattr(app_logging, "_logging_configured", False)
    root.handlers.clear()
    # Alembic's fileConfig in the test setup disables loggers created before it.
    for name in (
        "app.tool_service.server",
        "app.modules.observability.metrics_exporter",
        "mcp.server",
        "uvicorn.error",
        "uvicorn.access",
    ):
        monkeypatch.setattr(logging.getLogger(name), "disabled", False)
    try:
        yield root
    finally:
        for handler in list(root.handlers):
            if handler not in saved_handlers:
                handler.close()
        root.handlers[:] = saved_handlers
        root.setLevel(saved_level)


def _capture_console_stream(root: logging.Logger) -> io.StringIO:
    buffer = io.StringIO()
    for handler in root.handlers:
        if isinstance(handler, logging.StreamHandler) and not isinstance(
            handler, logging.FileHandler
        ):
            handler.setStream(buffer)
    return buffer


def test_tool_service_main_redacts_app_mcp_and_uvicorn_logs(
    tmp_path, monkeypatch
) -> None:
    import uvicorn
    from app.core import settings as settings_module
    from app.tool_service import server as tool_server
    from starlette.testclient import TestClient

    settings = Settings(
        app_env="test",
        database_password="x",
        business_database_password="y",
        _env_file=None,
        log_level="INFO",
        log_dir=tmp_path,
    )
    captured: dict[str, object] = {}

    def fake_run(app, **kwargs) -> None:
        captured["app"] = app
        # Pass main()'s arguments through: a missing log_config must bring back
        # uvicorn's own plain handlers here, as it would in the real process.
        uvicorn.Config(app, **kwargs)

    monkeypatch.setattr(settings_module, "get_settings", lambda: settings)
    monkeypatch.setattr(tool_server, "warm_up", lambda: None)
    monkeypatch.setattr(uvicorn, "run", fake_run)

    with _isolated_root_logging(monkeypatch) as root:
        tool_server.main()

        buffer = _capture_console_stream(root)
        fake_dsn = "postgresql+psycopg://agent_app:FakePass123@db:5432/agent_platform"
        logging.getLogger("app.tool_service.server").info("app %s", fake_dsn)
        logging.getLogger("mcp.server").info("mcp %s", fake_dsn)
        logging.getLogger("uvicorn.error").error("uvicorn %s", fake_dsn)
        logging.getLogger("uvicorn.access").info(
            '127.0.0.1 - "GET /%s HTTP/1.1" 200', fake_dsn
        )

        lines = [line for line in buffer.getvalue().splitlines() if line]
        assert len(lines) == 4
        for line in lines:
            assert "FakePass123" not in line
            assert "[REDACTED]" in json.loads(line)["message"]

        response = TestClient(captured["app"]).get("/health/live")
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}


def test_tool_service_tool_call_log_keeps_tool_and_task_id(
    tmp_path, monkeypatch
) -> None:
    from app.modules.runtime.tools.context import issue
    from app.modules.runtime.tools.mcp_client import call_tool
    from app.tool_service import server as tool_server

    settings = Settings(
        app_env="test",
        database_password="x",
        business_database_password="y",
        _env_file=None,
        log_level="INFO",
        log_dir=tmp_path,
    )
    key = b"test-signing-key-for-logging-check"
    context = issue(
        task_id=42,
        execution_id="exec-1",
        logical_call_id="call-1",
        actor_id=1,
        authorized_role="analyst",
        company_id=1,
        document_scope_sha256="a" * 64,
        now=1_800_000_000,
        ttl_seconds=60,
    )
    monkeypatch.setattr(tool_server, "authorize", lambda *a, **kw: context)

    with _isolated_root_logging(monkeypatch) as root:
        app_logging.configure_logging(settings)
        buffer = _capture_console_stream(root)
        server = tool_server.create_tool_server(
            signing_key=key,
            session_factory=lambda: nullcontext(None),
            tools={"echo": lambda args: {"echo": args.get("text", "")}},
        )

        reply = call_tool(
            server, "echo", {"text": "ok"}, context, key=key, timeout_seconds=5
        )

        assert reply.success
        messages = [
            json.loads(line)["message"]
            for line in buffer.getvalue().splitlines()
            if line
        ]
        assert any(
            "tool_call tool=echo task_id=42 logical_call_id=call-1" in msg
            for msg in messages
        )


def test_metrics_exporter_main_configures_redacted_logging(
    tmp_path, monkeypatch
) -> None:
    from app.modules.observability import metrics_exporter

    class _StopLoop(BaseException):
        pass

    settings = Settings(
        app_env="test",
        database_password="x",
        business_database_password="y",
        _env_file=None,
        log_level="INFO",
        log_dir=tmp_path,
    )
    monkeypatch.setattr(metrics_exporter, "get_settings", lambda: settings)
    monkeypatch.setattr(metrics_exporter, "read_only_engine", lambda: object())
    monkeypatch.setattr(metrics_exporter.REGISTRY, "register", lambda _collector: None)
    monkeypatch.setattr(metrics_exporter, "start_http_server", lambda _port: None)

    def stop_loop(_seconds: float) -> None:
        raise _StopLoop

    monkeypatch.setattr(metrics_exporter.time, "sleep", stop_loop)

    with _isolated_root_logging(monkeypatch) as root:
        try:
            metrics_exporter.main()
        except _StopLoop:
            pass

        buffer = _capture_console_stream(root)
        fake_dsn = "postgresql+psycopg://agent_app:FakeExpPw99@db:5432/agent_platform"
        try:
            raise RuntimeError(f"connect failed: {fake_dsn}")
        except RuntimeError:
            metrics_exporter.logger.exception("metrics_exporter_query_failed")

        payload = json.loads(buffer.getvalue().strip())
        assert payload["message"] == "metrics_exporter_query_failed"
        assert "FakeExpPw99" not in payload["exception"]
        assert "[REDACTED]" in payload["exception"]

        log_lines = (tmp_path / "app.log").read_text(encoding="utf-8").splitlines()
        assert any(
            json.loads(line)["message"] == "metrics_exporter_started"
            for line in log_lines
        )


def test_json_formatter_keeps_what_an_audit_line_records() -> None:
    record = logging.LogRecord(
        name="app.modules.organizations.api",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="company review policy changed",
        args=(),
        exc_info=None,
    )
    record.actor_user_id = 7
    record.company_id = 3
    record.old_policy = "strict"
    record.new_policy = "off"
    record.opened = ["customers.region"]
    payload = json.loads(JsonFormatter().format(record))
    assert payload["actor_user_id"] == 7
    assert payload["company_id"] == 3
    assert (payload["old_policy"], payload["new_policy"]) == ("strict", "off")
    assert payload["opened"] == ["customers.region"]
