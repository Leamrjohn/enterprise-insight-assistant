"""Idempotency helpers for conversation message submission."""

from __future__ import annotations

import hashlib
import json

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

IDEMPOTENCY_KEY_MAX_LENGTH = 128
IDEMPOTENCY_SCOPE_CONSTRAINT = "uq_conversation_message_idempotency_scope_key"
# Distinct from monthly budget (0x4D42) and task admission (9743) namespaces.
_IDEMPOTENCY_LOCK_NAMESPACE = 0x4944  # "ID"


class InvalidIdempotencyKeyError(ValueError):
    """Raised when a supplied Idempotency-Key header is empty or exceeds 128 chars."""


class ConversationMessageIdempotencyConflictError(ValueError):
    """Raised when an active Idempotency-Key is reused with different parameters."""


def normalize_idempotency_key(raw: str | None) -> str | None:
    """Validate and normalize an optional Idempotency-Key header."""
    if raw is None:
        return None
    cleaned = raw.strip()
    if not cleaned or len(cleaned) > IDEMPOTENCY_KEY_MAX_LENGTH:
        raise InvalidIdempotencyKeyError(
            f"Idempotency-Key must be 1..{IDEMPOTENCY_KEY_MAX_LENGTH} characters"
        )
    return cleaned


def build_conversation_message_fingerprint(
    *,
    company_id: int,
    user_id: int,
    conversation_id: int,
    content: str,
    document_ids: list[int] | None,
    artifact_version_ids: list[int],
    analysis_depth: str,
) -> str:
    """Build a canonical SHA-256 fingerprint for a message-creation request."""
    normalized_documents = (
        sorted(set(document_ids)) if document_ids is not None else None
    )
    payload = {
        "fingerprint_version": 1,
        "company_id": company_id,
        "user_id": user_id,
        "conversation_id": conversation_id,
        "content": content,
        "document_ids": normalized_documents,
        "artifact_version_ids": list(artifact_version_ids),
        "analysis_depth": analysis_depth,
    }
    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def _lock_key(*, company_id: int, user_id: int, idempotency_key: str) -> int:
    digest = hashlib.sha256(
        f"{company_id}:{user_id}:{idempotency_key}".encode()
    ).digest()
    return int.from_bytes(digest[:4], "big", signed=True)


def acquire_idempotency_lock(
    db: Session,
    *,
    company_id: int,
    user_id: int,
    idempotency_key: str,
) -> None:
    """Serialize concurrent submissions sharing (company, user, idempotency_key)."""
    bind = getattr(db, "bind", None)
    if bind is None and hasattr(db, "get_bind"):
        try:
            bind = db.get_bind()
        except Exception:  # noqa: BLE001
            bind = None
    if bind is not None and getattr(bind.dialect, "name", None) == "postgresql":
        db.execute(
            text("SELECT pg_advisory_xact_lock(:ns, :key)"),
            {
                "ns": _IDEMPOTENCY_LOCK_NAMESPACE,
                "key": _lock_key(
                    company_id=company_id,
                    user_id=user_id,
                    idempotency_key=idempotency_key,
                ),
            },
        )


def is_idempotency_constraint_error(exc: IntegrityError) -> bool:
    """Return True only when IntegrityError originates from our scope unique index."""
    orig = getattr(exc, "orig", None)
    diag = getattr(orig, "diag", None)
    constraint_name = getattr(diag, "constraint_name", None)
    if constraint_name is not None:
        return constraint_name == IDEMPOTENCY_SCOPE_CONSTRAINT
    return IDEMPOTENCY_SCOPE_CONSTRAINT in str(orig or exc)
