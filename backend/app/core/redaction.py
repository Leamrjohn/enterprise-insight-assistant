"""Shared sensitive-text patterns for logs and task traces."""

import re

REDACTED = "[REDACTED]"

# Keys, emails, mainland mobile numbers, named credentials, URL passwords and bearer tokens.
SENSITIVE_PATTERN = re.compile(
    r"\bsk-[A-Za-z0-9_-]+"
    # Bounded local part with a start guard: an unbounded run of these characters made
    # every position rescan to the end (seconds on a 50k-character line).
    r"|(?<![A-Za-z0-9.!#$%&'*+/=?^_`{|}~-])[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}"
    r"@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"
    r"|(?<!\d)(?:\+?86[ -]?)?1[3-9](?:[ -]?\d){9}(?!\d)"
    # Prefixed names (db_password, JWT_SECRET), quoted JSON keys, quoted values with spaces.
    r"|\b\w*?(?:api[_-]?key|access[_-]?token|secret[_-]?access[_-]?key|signing[_-]?key|password|secret)[\"']?\s*[:=]\s*"
    r"(?:\"[^\"]*\"|'[^']*'|\S+)"
    # Credentials inside connection URLs (postgresql://user:pw@host, redis://:pw@host).
    r"|\b[a-z][a-z0-9+.-]*://[^\s:@/]*:[^\s@/]+@"
    r"|\bBearer\s+\S+",
    re.IGNORECASE,
)


def redact_text(text: str) -> str:
    """Replace each sensitive match so the surrounding message stays readable."""
    return SENSITIVE_PATTERN.sub(REDACTED, text)
