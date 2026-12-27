"""Post-task prompt-injection and unsafe-content classifier (step 1: core logic)."""

from __future__ import annotations

import inspect
import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from app.core.exceptions import PermanentModelError, RetryableModelError
from app.core.gateway.base import ModelGateway
from app.core.gateway.fallback import FallbackModelGateway
from app.modules.runtime.context.engine import ContextBuild, build_context
from app.modules.runtime.context.policies.content_check import CONTENT_CHECK
from app.modules.runtime.model_governance import (
    ModelBudgetExceeded,
    model_context_scope,
)
from app.modules.runtime.prompts import get_prompt_registry, inside_tag
from openai import APIError

OVER_BUDGET = "context_over_budget"
CHUNKS_MISSING = "chunks_missing"
MODEL_ERROR = "model_error"
BUDGET_EXHAUSTED = "model_budget_exhausted"
INVALID_OUTPUT = "invalid_output"

ContentCheckLabel = Literal["injection", "unsafe"]
ALLOWED_LABELS: frozenset[str] = frozenset({"injection", "unsafe"})


@dataclass(frozen=True)
class ContentCheckChunk:
    """One retrieved chunk waiting for post-task inspection."""

    chunk_id: int
    content: str


@dataclass(frozen=True)
class ContentCheckItem:
    """Classification output for one inspected id (carries no raw text)."""

    id: int
    labels: tuple[ContentCheckLabel, ...] = ()


@dataclass(frozen=True)
class ContentCheckResult:
    """Privacy-safe summary of one content check call."""

    target: Literal["question", "chunks"]
    prompt_version: str
    items: tuple[ContentCheckItem, ...] = ()
    flagged: tuple[ContentCheckItem, ...] = ()
    sent_count: int = 0
    skipped_count: int = 0
    missing_count: int = 0
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


def dedupe_chunk_ids(chunk_ids: Iterable[int]) -> list[int]:
    """Deduplicate chunk IDs while keeping retrieval order."""
    seen: set[int] = set()
    ordered: list[int] = []
    for chunk_id in chunk_ids:
        if chunk_id in seen:
            continue
        seen.add(chunk_id)
        ordered.append(chunk_id)
    return ordered


def _render_block(tag: str, items: Sequence[dict[str, Any]]) -> str:
    payload = json.dumps(list(items), ensure_ascii=False)
    return f"<{tag}>{inside_tag(tag, payload)}</{tag}>"


def _supports_kwarg(method: object, name: str) -> bool:
    if not callable(method):
        return False
    try:
        return name in inspect.signature(method).parameters
    except (TypeError, ValueError):
        return False


def _primary_gateway(gateway: ModelGateway) -> ModelGateway:
    return gateway.primary if isinstance(gateway, FallbackModelGateway) else gateway


def _call_gateway(
    gateway: ModelGateway,
    *,
    prompt: str,
    system_prompt: str,
) -> str:
    primary = _primary_gateway(gateway)
    kwargs: dict[str, Any] = {
        "system_prompt": system_prompt,
        "json_mode": True,
    }
    if _supports_kwarg(primary.chat, "max_retries"):
        kwargs["max_retries"] = 0
    return primary.chat(prompt, **kwargs)


def parse_output(
    raw: str,
    *,
    expected_ids: Sequence[int],
) -> tuple[tuple[ContentCheckItem, ...] | None, str | None]:
    """Strictly parse `{"results":[{"id":int,"labels":[...]}]}`; reject any drift."""
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None, INVALID_OUTPUT
    if not isinstance(data, dict) or set(data.keys()) != {"results"}:
        return None, INVALID_OUTPUT
    results = data.get("results")
    if not isinstance(results, list) or len(results) != len(expected_ids):
        return None, INVALID_OUTPUT

    expected_set = set(expected_ids)
    by_id: dict[int, ContentCheckItem] = {}
    for entry in results:
        if not isinstance(entry, dict) or set(entry.keys()) != {"id", "labels"}:
            return None, INVALID_OUTPUT
        item_id = entry["id"]
        if isinstance(item_id, bool) or not isinstance(item_id, int):
            return None, INVALID_OUTPUT
        if item_id not in expected_set or item_id in by_id:
            return None, INVALID_OUTPUT
        raw_labels = entry["labels"]
        if not isinstance(raw_labels, list):
            return None, INVALID_OUTPUT
        labels: list[ContentCheckLabel] = []
        for label in raw_labels:
            if not isinstance(label, str) or label not in ALLOWED_LABELS:
                return None, INVALID_OUTPUT
            if label not in labels:
                labels.append(label)  # type: ignore[arg-type]
        by_id[item_id] = ContentCheckItem(id=item_id, labels=tuple(labels))

    if set(by_id) != expected_set:
        return None, INVALID_OUTPUT
    ordered = tuple(by_id[item_id] for item_id in expected_ids)
    return ordered, None


def _run_check(
    gateway: ModelGateway,
    *,
    target: Literal["question", "chunks"],
    prompt_version: str,
    system_prompt: str,
    build: ContextBuild,
    expected_ids: Sequence[int],
    skipped_count: int = 0,
    missing_count: int = 0,
) -> ContentCheckResult:
    prompt = build.payload["items"]
    with model_context_scope(build.manifest):
        try:
            raw = _call_gateway(gateway, prompt=prompt, system_prompt=system_prompt)
        except ModelBudgetExceeded:
            return ContentCheckResult(
                target=target,
                prompt_version=prompt_version,
                sent_count=len(expected_ids),
                skipped_count=skipped_count,
                missing_count=missing_count,
                error=BUDGET_EXHAUSTED,
            )
        except (RetryableModelError, PermanentModelError, APIError, ValueError):
            return ContentCheckResult(
                target=target,
                prompt_version=prompt_version,
                sent_count=len(expected_ids),
                skipped_count=skipped_count,
                missing_count=missing_count,
                error=MODEL_ERROR,
            )
    items, parse_error = parse_output(raw, expected_ids=expected_ids)
    if parse_error is not None or items is None:
        return ContentCheckResult(
            target=target,
            prompt_version=prompt_version,
            sent_count=len(expected_ids),
            skipped_count=skipped_count,
            missing_count=missing_count,
            error=parse_error or INVALID_OUTPUT,
        )
    flagged = tuple(item for item in items if item.labels)
    return ContentCheckResult(
        target=target,
        prompt_version=prompt_version,
        items=items,
        flagged=flagged,
        sent_count=len(expected_ids),
        skipped_count=skipped_count,
        missing_count=missing_count,
    )


def check_question(gateway: ModelGateway, question: str) -> ContentCheckResult:
    """Inspect a user question; returns error instead of raising on check failures."""
    registry = get_prompt_registry()
    system_prompt = registry.text("content_check.system")
    prompt_version = registry.version_of("content_check.system")
    block = _render_block("question", [{"id": 1, "text": question}])
    build = build_context(
        CONTENT_CHECK,
        {"system": system_prompt, "items": block},
    )
    if not build.fits:
        return ContentCheckResult(
            target="question",
            prompt_version=prompt_version,
            skipped_count=1,
            error=OVER_BUDGET,
        )
    return _run_check(
        gateway,
        target="question",
        prompt_version=prompt_version,
        system_prompt=system_prompt,
        build=build,
        expected_ids=(1,),
    )


def check_chunks(
    gateway: ModelGateway,
    chunks: Sequence[ContentCheckChunk],
    *,
    missing_count: int = 0,
) -> ContentCheckResult:
    """Inspect retrieved chunks in retrieval order without truncating any chunk."""
    registry = get_prompt_registry()
    system_prompt = registry.text("content_check.system")
    prompt_version = registry.version_of("content_check.system")

    seen: set[int] = set()
    unique_chunks: list[ContentCheckChunk] = []
    for chunk in chunks:
        if chunk.chunk_id in seen:
            continue
        seen.add(chunk.chunk_id)
        unique_chunks.append(chunk)

    if not unique_chunks:
        return ContentCheckResult(
            target="chunks",
            prompt_version=prompt_version,
            sent_count=0,
            skipped_count=0,
            missing_count=max(0, missing_count),
            error=CHUNKS_MISSING,
        )

    accepted_items: list[dict[str, Any]] = []
    accepted_ids: list[int] = []
    best_build: ContextBuild | None = None
    skipped_count = 0

    for chunk in unique_chunks:
        candidate_items = [
            *accepted_items,
            {"id": chunk.chunk_id, "text": chunk.content},
        ]
        candidate_block = _render_block("chunks", candidate_items)
        candidate_build = build_context(
            CONTENT_CHECK,
            {"system": system_prompt, "items": candidate_block},
        )
        if candidate_build.fits:
            accepted_items = candidate_items
            accepted_ids.append(chunk.chunk_id)
            best_build = candidate_build
        else:
            skipped_count += 1

    if not accepted_ids or best_build is None:
        return ContentCheckResult(
            target="chunks",
            prompt_version=prompt_version,
            sent_count=0,
            skipped_count=skipped_count,
            missing_count=max(0, missing_count),
            error=OVER_BUDGET,
        )

    return _run_check(
        gateway,
        target="chunks",
        prompt_version=prompt_version,
        system_prompt=system_prompt,
        build=best_build,
        expected_ids=accepted_ids,
        skipped_count=skipped_count,
        missing_count=max(0, missing_count),
    )
