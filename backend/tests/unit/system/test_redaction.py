import time

import pytest
from app.core.redaction import REDACTED, redact_text


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ('{"password": "hunter2 x"}', "hunter2"),
        ("{'secret': 'abc123'}", "abc123"),
        ("db_password=s3cret", "s3cret"),
        ("JWT_SECRET=topsecret", "topsecret"),
        ("postgresql+psycopg://app:pa55@db:5432/x", "pa55"),
        ("redis://:r3dis@cache:6379/0", "r3dis"),
        ("OBJECT_STORAGE_SECRET_ACCESS_KEY=MyAwsSecret123", "MyAwsSecret123"),
        ("TOOL_CONTEXT_SIGNING_KEY=MySignKey123", "MySignKey123"),
        # A provider answers a wrong key by quoting its two ends.
        ("Incorrect API key provided: sk-ab12****wxyz. See", "wxyz"),
        ("Incorrect API key provided: ab12****wxyz. See", "wxyz"),
        ("Authentication Fails, Your api key: ****wxyz is invalid", "wxyz"),
    ],
)
def test_redacts_credentials_the_old_pattern_missed(text, secret):
    out = redact_text(text)
    assert secret not in out
    assert REDACTED in out


@pytest.mark.parametrize(
    "text",
    ["secretary: Bob", "password reset requested", "postgresql://db:5432/x"],
)
def test_leaves_ordinary_text_alone(text):
    assert redact_text(text) == text


def test_long_unbroken_text_is_redacted_quickly():
    started = time.perf_counter()
    redact_text("a" * 50_000 + " password_nope")
    assert time.perf_counter() - started < 1.0


def test_still_redacts_ordinary_emails():
    assert redact_text("mail ops.team+x@example.com now") == f"mail {REDACTED} now"
