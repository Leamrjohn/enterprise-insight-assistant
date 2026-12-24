"""A bad configuration is reported without any part of a key.  All keys are fake."""

import http.client
import json
import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest
from app.core import logging as app_logging
from app.core import redaction
from app.core.config.settings import Settings, check_known_keys, secret_values
from app.core.logging import JsonFormatter
from pydantic import ValidationError

HEAD, TAIL = "Fakehead", "Faketail"
FAKE = f"{HEAD}-not-a-key-{TAIL}"
# No env file: a failing test must not print a developer's real keys.
REQUIRED = {
    "database_password": "x",
    "business_database_password": "y",
    "_env_file": None,
}


def assert_no_key(text: str) -> None:
    assert HEAD.lower() not in text.lower()
    assert TAIL.lower() not in text.lower()


@pytest.fixture
def output_hooks(monkeypatch):
    """hide_in_output changes the whole process; put everything back afterwards."""
    monkeypatch.setattr(redaction, "_known_secrets", ())
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    monkeypatch.setattr(logging.lastResort, "formatter", logging.lastResort.formatter)


@pytest.mark.parametrize(
    ("values", "reason"),
    [
        ({**REQUIRED, "jwt_secret": [FAKE]}, "jwt_secret"),
        ({**REQUIRED, "database_port": FAKE}, "database_port"),
        (
            {**REQUIRED, "database_password": FAKE, "business_database_password": ""},
            "BUSINESS_DATABASE_PASSWORD must not be empty",
        ),
    ],
)
def test_validation_error_names_the_setting_but_not_its_value(values, reason):
    with pytest.raises(ValidationError, match=reason) as raised:
        Settings(**values)

    assert "input_value" not in str(raised.value)
    assert_no_key(f"{raised.value} {raised.value!r}")


@pytest.mark.parametrize("second_line", [FAKE, f"{FAKE}==", f"{FAKE}=x"])
def test_key_broken_over_two_lines_is_reported_by_line_number(tmp_path, second_line):
    env_file = tmp_path / "settings.env"
    env_file.write_text(
        f"DATABASE_HOST=db\n\n# keys\n\nJWT_SECRET=abc\n\n{second_line}\nRAG_TYPO=1\n",
        encoding="utf-8",
    )
    settings = Settings(**REQUIRED, app_env="development")

    with pytest.raises(ValueError, match="RAG_TYPO") as raised:
        check_known_keys(settings, env_file=env_file, environ={})

    assert "line 7 " in str(raised.value)
    assert_no_key(str(raised.value))


@pytest.mark.parametrize(
    "password",
    [
        f"{FAKE}/x",
        f"{FAKE}#x",
        f"{FAKE}?x",
        f"/{FAKE}",
        f"12/{FAKE}",
        f"?{FAKE}=x",
        f"{FAKE}\u2100",
    ],
)
def test_unescaped_redis_password_is_refused_without_quoting_it(password):
    with pytest.raises(ValidationError, match="REDIS_URL is not a valid URL") as raised:
        Settings(**REQUIRED, redis_url=f"redis://:{password}@redis:6379/0")

    assert_no_key(str(raised.value))


@pytest.mark.parametrize(
    "url",
    [
        "redis://redis",
        "redis://redis:6379/",
        "redis:///1",
        "redis://:6379/2",
        "redis://:a%2Fb%23c@redis:6379/0",
        "rediss://user:pw@[::1]:6380/0?ssl_cert_reqs=none&socket_timeout=1",
        "redis://redis:6379/0?password=p@ss",
        "unix:///var/run/redis.sock?db=1",
    ],
)
def test_working_redis_urls_are_still_accepted(url):
    assert Settings(**REQUIRED, redis_url=url).redis_url == url


@pytest.mark.usefixtures("output_hooks")
def test_log_hides_a_key_quoted_by_an_http_client():
    settings = Settings(**REQUIRED, deepseek_api_key=f"{HEAD} not\na key {TAIL}")
    redaction.hide_in_output(secret_values(settings))
    connection = http.client.HTTPConnection("127.0.0.1")
    connection.putrequest("GET", "/")
    header = f"Token {settings.deepseek_api_key.get_secret_value()}"
    with pytest.raises(ValueError, match="Invalid header value") as raised:
        connection.putheader("Authorization", header)
    assert HEAD in str(raised.value)  # the client does quote it

    record = logging.LogRecord(
        "app.x",
        logging.ERROR,
        "f.py",
        1,
        "failed",
        (),
        (raised.type, raised.value, raised.tb),
    )
    line = JsonFormatter().format(record)

    assert "Invalid header value" in line
    assert_no_key(line)


def test_every_kind_of_secret_is_registered(monkeypatch):
    monkeypatch.setenv("ACME_DEMO_DATABASE_PASSWORD", "fake-source-password")
    settings = Settings(
        **REQUIRED,
        openai_api_key="fake-openai-key",
        redis_url="redis://:fake%2Fredis@redis:6379/0",
    )

    expected = {
        "fake-openai-key",
        "fake%2Fredis",
        "fake/redis",
        "fake-source-password",
    }
    # Keep the full list out of the assert: pytest would print real keys with it.
    missing = expected.difference(secret_values(settings))
    assert not missing


def test_script_without_configured_logging_hides_keys():
    script = """
import logging
from app.core.settings import get_settings
key = get_settings().deepseek_api_key.get_secret_value()
try:
    raise RuntimeError("logged " + key)
except RuntimeError:
    logging.getLogger("script").exception("caught")
raise RuntimeError("uncaught " + key)
"""
    done = subprocess.run(
        [sys.executable, "-c", script],
        cwd=Path(__file__).parents[3],
        env={
            **os.environ,
            "APP_ENV": "test",
            "DATABASE_PASSWORD": "x",
            "BUSINESS_DATABASE_PASSWORD": "y",
            "DEEPSEEK_API_KEY": FAKE,
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )

    assert done.returncode == 1
    assert "logged [REDACTED]" in done.stderr
    assert "uncaught [REDACTED]" in done.stderr
    assert_no_key(done.stderr)


def test_uvicorn_errors_use_the_redacted_format(tmp_path, monkeypatch):
    handler = logging.StreamHandler()
    monkeypatch.setattr(logging.getLogger("uvicorn"), "handlers", [handler])
    monkeypatch.setattr(app_logging, "_logging_configured", True)
    monkeypatch.setattr(logging.getLogger(), "level", logging.getLogger().level)

    app_logging.configure_logging(Settings(**REQUIRED, log_dir=tmp_path))

    record = logging.LogRecord(
        "uvicorn.error", logging.ERROR, "f.py", 1, f"api_key={FAKE}", (), None
    )
    assert "[REDACTED]" in json.loads(handler.format(record))["message"]
    assert_no_key(handler.format(record))
