"""Unit tests for conversation message Idempotency-Key helpers."""

from types import SimpleNamespace

import pytest
from app.modules.conversations.idempotency import (
    IDEMPOTENCY_SCOPE_CONSTRAINT,
    InvalidIdempotencyKeyError,
    build_conversation_message_fingerprint,
    is_idempotency_constraint_error,
    normalize_idempotency_key,
)
from sqlalchemy.exc import IntegrityError


def test_normalize_idempotency_key_handles_none_and_whitespace() -> None:
    assert normalize_idempotency_key(None) is None
    assert normalize_idempotency_key("  abc-123  ") == "abc-123"
    assert normalize_idempotency_key("k" * 128) == "k" * 128

    for bad in ("", "   ", "\t\n", "k" * 129):
        with pytest.raises(InvalidIdempotencyKeyError):
            normalize_idempotency_key(bad)


def test_fingerprint_deduplicates_and_sorts_document_ids_and_separates_scopes() -> None:
    base = build_conversation_message_fingerprint(
        company_id=1,
        user_id=2,
        conversation_id=3,
        content="分析销售额",
        document_ids=[9, 4, 9],
        artifact_version_ids=[11, 12],
        analysis_depth="point",
    )
    reordered_docs = build_conversation_message_fingerprint(
        company_id=1,
        user_id=2,
        conversation_id=3,
        content="分析销售额",
        document_ids=[4, 9],
        artifact_version_ids=[11, 12],
        analysis_depth="point",
    )
    assert base == reordered_docs

    none_docs = build_conversation_message_fingerprint(
        company_id=1,
        user_id=2,
        conversation_id=3,
        content="分析销售额",
        document_ids=None,
        artifact_version_ids=[11, 12],
        analysis_depth="point",
    )
    empty_docs = build_conversation_message_fingerprint(
        company_id=1,
        user_id=2,
        conversation_id=3,
        content="分析销售额",
        document_ids=[],
        artifact_version_ids=[11, 12],
        analysis_depth="point",
    )
    other_conv = build_conversation_message_fingerprint(
        company_id=1,
        user_id=2,
        conversation_id=4,
        content="分析销售额",
        document_ids=[4, 9],
        artifact_version_ids=[11, 12],
        analysis_depth="point",
    )
    assert none_docs != empty_docs
    assert base != none_docs
    assert base != other_conv


def test_is_idempotency_constraint_error_checks_exact_constraint_name() -> None:
    matching = IntegrityError(
        "stmt",
        {},
        SimpleNamespace(
            diag=SimpleNamespace(constraint_name=IDEMPOTENCY_SCOPE_CONSTRAINT)
        ),
    )
    other = IntegrityError(
        "stmt",
        {},
        SimpleNamespace(diag=SimpleNamespace(constraint_name="uq_other_constraint")),
    )
    assert is_idempotency_constraint_error(matching) is True
    assert is_idempotency_constraint_error(other) is False
