"""Shared sensitive-text patterns for logs and task traces."""

import json
import logging
import re
import sys
import traceback
from collections.abc import Iterable
from typing import Any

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
    # ASCII values only, so prose after the name ("密码：错误") stays readable; without
    # a colon or equals sign the value must hold a digit.
    r"|(?:密码|口令)\\*[\"']?\s{0,3}(?:[是为]?\s{0,3}[:：=]\s{0,3}"
    r"(?:\"[^\"]*\"|'[^']*'|“[^”]{0,200}”|[“‘]?[!-~]+)"
    r"|[是为]\s{0,3}[“‘]?(?=[!-~]*\d)[!-~]{6,})"
    # Credentials inside connection URLs (postgresql://user:pw@host, redis://:pw@host).
    r"|\b[a-z][a-z0-9+.-]*://[^\s:@/]*:[^\s@/]+@"
    r"|\bBearer\s+\S+",
    re.IGNORECASE,
)

# shortcut: about 1 in 10 order numbers with a card's prefix and length also pass the
# Luhn check and are masked; ask for a nearby word such as 卡号 if that hides too much.
_BANK_CARD = re.compile(
    r"(?<![A-Za-z0-9])(?<!\d\.)"
    # UnionPay and old ICBC cards, 16 to 19 digits; Visa and Mastercard, 16 digits.
    r"(?:(?:62\d{2}|9558)(?:[ -]?\d{4}){3}(?:\d{1,3}|[ -]\d{3})?"
    r"|(?:4\d{3}|5[1-5]\d{2})(?:[ -]?\d{4}){3})"
    r"(?![A-Za-z0-9])(?!\.\d)"
)
# Province code, area, birth date, sequence and check character (GB 11643).
_NATIONAL_ID = re.compile(
    r"(?<!\d)(?:1[1-5]|2[1-3]|3[1-7]|4[1-6]|5[0-4]|6[1-5]|71|8[1-3])\d{4}"
    r"(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)"
)


def _mask_bank_card(match: re.Match[str]) -> str:
    text = match[0]
    # A spaced last group of three may be another number (a status code, an amount).
    for end in (len(text), len(text) - 4):
        digits = [int(char) for char in reversed(text[:end]) if char.isdigit()]
        total = sum(digits[::2]) + sum(sum(divmod(2 * d, 10)) for d in digits[1::2])
        if len(digits) >= 16 and total % 10 == 0:
            return REDACTED + text[end:]
    return text


def _mask_national_id(match: re.Match[str]) -> str:
    values = [10 if char in "Xx" else int(char) for char in match[0]]
    total = sum(value * 2 ** (17 - i) for i, value in enumerate(values))
    return REDACTED if total % 11 == 1 else match[0]


_OUTBOUND_QUOTED_NAME = (
    r"(?:api[ _-]?key|secret[_-]?key|access[_-]?key|private[_-]?key|signing[_-]?key"
    r"|(?:access|refresh|auth|api|client|id)[_-]?token|token|passw(?:or)?d|pwd|secret"
    r"|密码|口令|密钥|令牌)"
)
_OUTBOUND_PW_NAME = r"(?:passw(?:or)?d|pwd|密码|口令)"
_OUTBOUND_KEY_NAME = (
    r"(?:api[ _-]?key|secret[_-]?key|access[_-]?key|private[_-]?key|signing[_-]?key"
    r"|token|secret|密钥|令牌)"
)
_OUTBOUND_UNQUOTED_VALUE = r"(?:(?![\"'\\,;])[!-~]){6,}"
_OUTBOUND_SEP = r"\s{0,3}(?:[:：]|[是为]\s{0,3}[:：]?)\s{0,3}[“‘]?"
# Both lookaheads stop where the value stops, so "token: 128000,model=x" stays a number.
_OUTBOUND_HAS_DIGIT = r"(?=(?:(?![\"'\\,;])[!-/:-~]){0,64}\d)"
_OUTBOUND_HAS_LETTER = r"(?=(?:(?![\"'\\,;])[!-@\[-\x60{-~]){0,64}[A-Za-z])"
_OUTBOUND_NO_REDACTED = r"(?!\[REDACTED)"


def _quoted_credential_rule(escape_depth: int) -> tuple[re.Pattern[str], str]:
    """Match quoted credentials at a fixed JSON backslash-escape depth (0, 1, or 3)."""
    val = (
        rf"(?:\\{{{2 * escape_depth + 2}}}"
        rf"|\\{{{2 * escape_depth + 1}}}[\"']"
        rf"|\\{{{escape_depth + 1}}}[ !#-&(-\[\]-~]"
        rf"|(?!\3)[ -\[\]-~])"
    )
    pattern = (
        rf"(?i:({_OUTBOUND_QUOTED_NAME}\\{{0,3}}[\"']?\s{{0,3}}"
        rf"(?:[:=：]|[是为]\s{{0,3}}[:：]?)\s{{0,3}})"
        rf"((?<!\\)\\{{{escape_depth}}}([\"'])))"
        rf"{_OUTBOUND_NO_REDACTED}{val}+(?=\\{{{escape_depth}}}\3)"
    )
    return re.compile(pattern), rf"\1\2{REDACTED}"


_OUTBOUND_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----"
            # Header lines of a passphrase-protected key come before its body.
            r"(?:Proc-Type: 4,ENCRYPTED|DEK-Info: [A-Z0-9-]{1,40},[A-Fa-f0-9]{1,64}"
            r"|[A-Za-z0-9+/=\s]|\\{1,4}[nr])*"
            r"(?:-----END [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----)?"
        ),
        REDACTED,
    ),
    (
        re.compile(
            r"(?<![A-Za-z0-9_-])sk-"
            r"(?=[A-Za-z0-9_-]*[A-Za-z0-9]{16}"
            r"|(?=[a-z0-9_-]*[A-Z])(?=[A-Z0-9_-]*[a-z])[A-Za-z_-]*\d)"
            r"[A-Za-z0-9_-]{20,}"
        ),
        REDACTED,
    ),
    (
        re.compile(
            r"(?<![A-Za-z0-9])"
            r"(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
            r"|AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{10,})"
        ),
        REDACTED,
    ),
    _quoted_credential_rule(0),
    _quoted_credential_rule(1),
    _quoted_credential_rule(3),
    (
        re.compile(
            r"(?<![A-Za-z0-9+.-])"
            r"([A-Za-z][A-Za-z0-9+.-]{0,30}://[^\s:@/\"'\\]{0,128}:)"
            r"(?:(?![/\"'\\,])[!-~]){1,256}@"
        ),
        rf"\1{REDACTED}@",
    ),
    (
        re.compile(
            r"(?i:(?<![A-Za-z0-9_])(Bearer|Basic)\s{1,3})"
            r"(?=[A-Za-z._~+/=-]{0,200}\d)[A-Za-z0-9._~+/=-]{16,}"
        ),
        rf"\1 {REDACTED}",
    ),
    (
        re.compile(
            r"(?<![A-Za-z0-9_-])"
            r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
        ),
        REDACTED,
    ),
    (
        re.compile(
            rf"(?i:({_OUTBOUND_PW_NAME}\s{{0,3}}=\s{{0,3}}))"
            rf"{_OUTBOUND_NO_REDACTED}{_OUTBOUND_UNQUOTED_VALUE}"
        ),
        rf"\1{REDACTED}",
    ),
    (
        re.compile(
            rf"(?i:({_OUTBOUND_PW_NAME}{_OUTBOUND_SEP}))"
            rf"{_OUTBOUND_NO_REDACTED}{_OUTBOUND_HAS_DIGIT}{_OUTBOUND_UNQUOTED_VALUE}"
        ),
        rf"\1{REDACTED}",
    ),
    (
        re.compile(
            rf"(?i:({_OUTBOUND_KEY_NAME}\s{{0,3}}=\s{{0,3}}))"
            rf"{_OUTBOUND_NO_REDACTED}{_OUTBOUND_HAS_LETTER}{_OUTBOUND_UNQUOTED_VALUE}"
        ),
        rf"\1{REDACTED}",
    ),
    (
        re.compile(
            rf"(?i:({_OUTBOUND_KEY_NAME}{_OUTBOUND_SEP}))"
            rf"{_OUTBOUND_NO_REDACTED}{_OUTBOUND_HAS_DIGIT}"
            rf"{_OUTBOUND_HAS_LETTER}{_OUTBOUND_UNQUOTED_VALUE}"
        ),
        rf"\1{REDACTED}",
    ),
)


class RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact_text(super().format(record))


def _print_uncaught(_kind, exc, _traceback) -> None:
    sys.stderr.write(redact_text("".join(traceback.format_exception(exc))))


def hide_in_output(values: Iterable[str]) -> None:
    """Hide these exact values wherever redact_text runs, in uncaught errors, and in
    the log of a script that sets up no logging.  A process that installs its own
    plain handlers (alembic) logs unredacted."""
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
    text = SENSITIVE_PATTERN.sub(REDACTED, text)
    text = _BANK_CARD.sub(_mask_bank_card, text)
    return _NATIONAL_ID.sub(_mask_national_id, text)


def redact_outbound_secrets_with_count(text: str) -> tuple[str, int]:
    """Mask only secrets, DB connection passwords, and tokens before external model calls."""
    count = 0
    for pattern, replacement in _OUTBOUND_RULES:
        text, n = pattern.subn(replacement, text)
        count += n
    if _known_secrets:
        variants: set[str] = set()
        for secret in _known_secrets:
            if not secret:
                continue
            variants.add(secret)
            json_escaped = json.dumps(secret)[1:-1]
            if json_escaped != secret:
                variants.add(json_escaped)
        for variant in sorted(variants, key=len, reverse=True):
            if variant in text:
                pattern = re.compile(
                    rf"(?<![A-Za-z0-9]){re.escape(variant)}(?![A-Za-z0-9])"
                )
                text, n = pattern.subn(REDACTED, text)
                count += n
    return text, count


def redact_outbound_secrets(text: str) -> str:
    """Mask secrets, DB connection passwords, and tokens while leaving business data intact."""
    redacted, _ = redact_outbound_secrets_with_count(text)
    return redacted


_TRACEBACK_BLOCK = re.compile(
    r"Traceback \(most recent call last\):(?:\r?\n[ \t]+[^\r\n]*)*"
)
_STACK_FRAME = re.compile(r'File\s+"[^"\n]+",\s+line\s+\d+(?:,\s+in\s+\S+)?')
_LIBPQ_DSN_PARAM = re.compile(
    r"(?i)\b(host|hostaddr|port|user|username|dbname|database|password|sslkey|sslcert)"
    r'\s*=\s*(?:"[^"]*"|\'[^\']*\'|[^\s;,)]+)'
)
_ERROR_URL = re.compile(
    r"\b(?:postgres(?:ql)?(?:\+\w+)?|mysql(?:\+\w+)?|redis(?:s)?|amqp(?:s)?|mongodb(?:\+\w+)?|https?)"
    r"://[^\s\"'<>]+"
)
_SERVER_ENDPOINT = re.compile(
    r'(?i)\bconnection to server at\s+"[^"]+"\s*(?:\([^)]+\))?(?:,\s*port\s+\d+)?'
)
_PG_HOST_TRANSLATE = re.compile(r'(?i)\bcould not translate host name\s+"[^"\n]+"')
_PG_AUTH_USER = re.compile(
    r'(?i)\b(password authentication failed for user|authentication failed for user)\s+"[^"\n]+"'
)
_HOST_PORT = re.compile(
    r"(?i)(?<![A-Za-z0-9_./:-])"
    r"(?:localhost|(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63})"
    r":\d{1,5}\b"
)
_UNIX_ABS_PATH = re.compile(
    r"(?<![A-Za-z0-9_.:/-])/(?:[A-Za-z._-][A-Za-z0-9._-]*)(?:/[A-Za-z0-9._~+-]+)+"
)
_WINDOWS_ABS_PATH = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:(?:\\|/)(?:[^\s\"'<>(),;]+)")
_PRIVATE_IPV4 = re.compile(
    r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}"
    r"|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}"
    r"|192\.168\.\d{1,3}\.\d{1,3}"
    r"|127\.0\.0\.1)(?::\d{1,5})?\b"
)
_PG_INTERNAL_DETAIL = re.compile(r"(?im)^\s*(?:DETAIL|CONTEXT|HINT):\s*[^\n]*")
_PG_SCHEMA_OR_ROLE = re.compile(r'(?i)\b(schema|role|database)\s+"[^"\n]+"')


def redact_tool_error(text: str) -> str:
    """Mask secrets, connection strings, internal hosts, and stack traces before
    sending any tool or dependency error text back to a model or workflow event."""
    if not text:
        return text
    masked = _TRACEBACK_BLOCK.sub(REDACTED, text)
    masked = _STACK_FRAME.sub(REDACTED, masked)
    masked = _ERROR_URL.sub(lambda m: f"{m[0].split('://', 1)[0]}://{REDACTED}", masked)
    masked = _SERVER_ENDPOINT.sub(f"connection to server at {REDACTED}", masked)
    masked = _PG_HOST_TRANSLATE.sub(
        f'could not translate host name "{REDACTED}"', masked
    )
    masked = _PG_AUTH_USER.sub(rf'\1 "{REDACTED}"', masked)
    masked = _LIBPQ_DSN_PARAM.sub(rf"\1={REDACTED}", masked)
    masked = _PRIVATE_IPV4.sub(REDACTED, masked)
    masked = _HOST_PORT.sub(REDACTED, masked)
    masked = _WINDOWS_ABS_PATH.sub(REDACTED, masked)
    masked = _UNIX_ABS_PATH.sub(REDACTED, masked)
    masked = _PG_INTERNAL_DETAIL.sub(
        lambda m: f"{m[0].split(':', 1)[0]}: {REDACTED}", masked
    )
    masked = _PG_SCHEMA_OR_ROLE.sub(rf'\1 "{REDACTED}"', masked)
    return redact_text(redact_outbound_secrets(masked))


def redact_tool_payload(value: Any) -> Any:
    """Recursively redact strings inside a tool error payload."""
    if isinstance(value, str):
        return redact_tool_error(value)
    if isinstance(value, list):
        return [redact_tool_payload(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_tool_payload(item) for item in value)
    if isinstance(value, dict):
        return {key: redact_tool_payload(item) for key, item in value.items()}
    return value
