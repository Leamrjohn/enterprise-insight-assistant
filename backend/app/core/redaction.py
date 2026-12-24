"""Shared sensitive-text patterns for logs and task traces."""

import logging
import re
import sys
import traceback
from collections.abc import Iterable

REDACTED = "[REDACTED]"

# shortcut: shorter secrets are not masked by value, they would shred ordinary log
# text; lower this if the platform ever accepts keys under 8 characters.
MIN_MASKED_LENGTH = 8
_known_secrets: tuple[str, ...] = ()

# Keys, emails, mainland mobile numbers, named credentials, URL passwords and bearer tokens.
SENSITIVE_PATTERN = re.compile(
    r"\bsk-[A-Za-z0-9_*-]+"
    # Bounded local part with a start guard: an unbounded run of these characters made
    # every position rescan to the end (seconds on a 50k-character line).
    r"|(?<![A-Za-z0-9.!#$%&'*+/=?^_`{|}~-])[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}"
    r"@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"
    r"|(?<!\d)(?:\+?86[ -]?)?1[3-9](?:[ -]?\d){9}(?!\d)"
    # Prefixed names (db_password, JWT_SECRET), quoted JSON keys, quoted values with spaces.
    r"|\b\w*?(?:api[ _-]?key(?: provided)?|access[_-]?token|secret[_-]?access[_-]?key|signing[_-]?key|password|secret)[\"']?\s*[:=]\s*"
    r"(?:\"[^\"]*\"|'[^']*'|\S+)"
    # Credentials inside connection URLs (postgresql://user:pw@host, redis://:pw@host).
    r"|\b[a-z][a-z0-9+.-]*://[^\s:@/]*:[^\s@/]+@"
    r"|\bBearer\s+\S+",
    re.IGNORECASE,
)


class RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact_text(super().format(record))


def _print_uncaught(_kind, exc, _traceback) -> None:
    sys.stderr.write(redact_text("".join(traceback.format_exception(exc))))


def hide_in_output(values: Iterable[str]) -> None:
    """Hide these exact values wherever redact_text runs, in uncaught errors, and in
    the log of a script that sets up no logging.  A process that installs its own
    plain handlers (tool service, metrics exporter, alembic) logs unredacted."""
    global _known_secrets
    # HTTP clients quote a rejected header with repr(), which escapes characters.
    forms = {form for value in values for form in (value.strip(), repr(value)[1:-1])}
    # Longest first, so a secret containing another one is hidden whole.
    _known_secrets = tuple(
        sorted((f for f in forms if len(f) >= MIN_MASKED_LENGTH), key=len, reverse=True)
    )
    sys.excepthook = _print_uncaught
    if logging.lastResort is not None:
        logging.lastResort.setFormatter(RedactingFormatter())


def redact_text(text: str) -> str:
    """Replace each sensitive match so the surrounding message stays readable."""
    for secret in _known_secrets:
        text = text.replace(secret, REDACTED)
    return SENSITIVE_PATTERN.sub(REDACTED, text)
