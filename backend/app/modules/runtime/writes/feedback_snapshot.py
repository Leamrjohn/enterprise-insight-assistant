"""Sanitized platform-DB snapshot persistence for report feedback (A2b1)."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from app.core.redaction import REDACTED, redact_text
from app.modules.runtime.writes.platform_models import ReportFeedbackSnapshot
from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

_TRACE_ID_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_ZERO_TRACE_ID = "0" * 32

# Exact normalized lowercase key whitelist for sensitive values. Hyphens are
# normalized to underscores; never match substrings so prompt_tokens,
# completion_tokens, prompt_cache_hit_tokens, and pricing_key remain intact.
SENSITIVE_KEYS = frozenset(
    {
        "password",
        "passwd",
        "pwd",
        "secret",
        "secret_key",
        "api_key",
        "apikey",
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "auth_token",
        "client_secret",
        "private_key",
        "signing_key",
        "authorization",
        "cookie",
        "set_cookie",
        "x_api_key",
    }
)


def extract_trace_id(trace_context: str | None) -> str | None:
    """Extract the 32-hex trace_id from a W3C traceparent header value."""
    if not isinstance(trace_context, str):
        return None
    parts = trace_context.strip().split("-")
    if len(parts) != 4 or len(parts[0]) != 2:
        return None
    candidate = parts[1]
    if not _TRACE_ID_RE.fullmatch(candidate) or candidate == _ZERO_TRACE_ID:
        return None
    return candidate.lower()


def _redact_sensitive_scalar(value: Any) -> str:
    """Mask sensitive scalar values regardless of their runtime type."""
    del value
    return REDACTED


def _redact_sensitive_value(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, dict):
        return {str(k): _redact_sensitive_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact_sensitive_value(item) for item in value]
    return _redact_sensitive_scalar(value)


def sanitize_snapshot_value(value: Any, *, key: str | None = None) -> Any:
    """Recursively sanitize a snapshot value without dropping token/key metrics."""
    if key is not None and key.strip().lower().replace("-", "_") in SENSITIVE_KEYS:
        return _redact_sensitive_value(value)

    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {
            str(k): sanitize_snapshot_value(v, key=str(k)) for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [sanitize_snapshot_value(item, key=key) for item in value]
    return redact_text(str(value))


def write_feedback_snapshot(
    db: Session,
    *,
    feedback_id: int,
    company_id: int,
    user_id: int,
    conversation_id: int | None,
    task_id: int,
    trace_id: str | None,
    build_payload: Callable[[], dict[str, Any]],
    snapshot_version: int = 1,
) -> bool:
    """Assemble, sanitize, and insert a snapshot inside a SAVEPOINT."""
    savepoint = db.begin_nested()
    try:
        sanitized_payload = sanitize_snapshot_value(build_payload())
        db.execute(
            pg_insert(ReportFeedbackSnapshot)
            .values(
                feedback_id=feedback_id,
                company_id=company_id,
                user_id=user_id,
                conversation_id=conversation_id,
                task_id=task_id,
                trace_id=trace_id,
                status="active",
                snapshot_version=snapshot_version,
                payload=sanitized_payload,
            )
            .on_conflict_do_nothing(
                constraint="uq_report_feedback_snapshots_feedback_id"
            )
        )
        savepoint.commit()
        return True
    except SoftTimeLimitExceeded:
        raise
    except Exception:  # noqa: BLE001 - snapshot failure must not abort feedback submission
        savepoint.rollback()
        logger.warning(
            "Feedback snapshot write failed",
            extra={"feedback_id": feedback_id, "task_id": task_id},
        )
        return False


def mark_feedback_snapshot_undone(
    db: Session, *, feedback_ids: list[int], undone_at: datetime
) -> None:
    """Soft-mark corresponding snapshots as undone without hard deletion."""
    if not feedback_ids:
        return
    savepoint = db.begin_nested()
    try:
        (
            db.query(ReportFeedbackSnapshot)
            .filter(
                ReportFeedbackSnapshot.feedback_id.in_(feedback_ids),
                ReportFeedbackSnapshot.status != "undone",
            )
            .update(
                {"status": "undone", "undone_at": undone_at},
                synchronize_session=False,
            )
        )
        savepoint.commit()
    except SoftTimeLimitExceeded:
        raise
    except Exception:  # noqa: BLE001 - keep undo resilient while logging metadata
        savepoint.rollback()
        logger.warning(
            "Feedback snapshot undo mark failed",
            extra={"feedback_count": len(feedback_ids)},
        )
