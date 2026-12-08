"""P2a: stateless deterministic context condenser for tool loops.

Consolidates the existing deterministic context budget checks (context/engine.py),
older-assistant shortening (context/compressors.py) and tool-result handle
swapping (tools/results.py) behind one pure interface:

- never mutates the caller's input messages;
- never calls an LLM (reproducible, zero extra cost, numbers never rewritten);
- enforces the evidence-ID preservation invariant: every evidence_id, chunk_id,
  fact_id and write_operation_id present before condensation remains visible
  after condensation;
- refuses to send over budget (returns fits=False when still over available_tokens).
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from typing import Any

from app.core.config.snapshot import runtime_settings
from app.modules.runtime.context.compressors import (
    ASSISTANT_REPLY_CHARS,
    ELISION,
    HISTORY_RECENT_MESSAGES,
)
from app.modules.runtime.context.engine import (
    ContextBuild,
    ContextPolicy,
    build_context,
    count_tokens,
)
from app.modules.runtime.context.manifest import ContextManifest
from app.modules.runtime.tools.results import ToolResultStore, evidence_id_tags

# A result this small stays inline: its handle would not be shorter.
MIN_COMPACT_TOKENS = 100
# Evidence identifiers that may also appear in assistant prose.
_TEXT_EVIDENCE_ID = re.compile(r"\b(?:E[0-9]+|F[0-9]+|R[0-9]+|chunk_id[:=\s]*[0-9]+)\b")


@dataclass(frozen=True)
class CondenseResult:
    """Immutable result of one stateless condensation pass."""

    messages: tuple[dict[str, Any], ...]
    manifest: ContextManifest
    tokens: int
    fits: bool
    handles_created: int
    compacted_call_ids: tuple[str, ...]
    preserved_evidence_ids: frozenset[str]


def _measure(policy: ContextPolicy, messages: Sequence[dict[str, Any]]) -> ContextBuild:
    return build_context(
        policy,
        {
            "system": messages[0]["content"],
            "user": messages[1]["content"],
            "history": list(messages[2:]),
        },
    )


def _message_evidence_tags(message: dict[str, Any]) -> frozenset[str]:
    content = message.get("content")
    if message.get("role") == "tool" and isinstance(content, str):
        try:
            parsed = json.loads(content)
        except json.JSONDecodeError:
            parsed = None
        if parsed is not None:
            return evidence_id_tags(parsed)
    return frozenset()


def _all_evidence_tags(messages: Sequence[dict[str, Any]]) -> frozenset[str]:
    tags: set[str] = set()
    for message in messages:
        tags.update(_message_evidence_tags(message))
    return frozenset(tags)


def _text_id_tokens(text: str) -> frozenset[str]:
    return frozenset(_TEXT_EVIDENCE_ID.findall(text))


def condense_messages(
    messages: Sequence[dict[str, Any]],
    *,
    policy: ContextPolicy,
    store: ToolResultStore,
    compacted: set[str],
    tool_names: dict[str, str],
    on_handle: Callable[[], None] | None = None,
    to_handle: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
    min_compact_tokens: int = MIN_COMPACT_TOKENS,
) -> CondenseResult:
    """Return a condensed copy of ``messages`` without dropping any evidence ID.

    ``compacted`` tracks tool_call_ids already converted (or checked as too small)
    across loop rounds; ``messages`` itself is never mutated.
    """
    working = [dict(message) for message in messages]
    before_ids = _all_evidence_tags(working)
    threshold = policy.available_tokens * runtime_settings().context_compress_at
    initial = _measure(policy, working)
    if initial.tokens < threshold:
        return CondenseResult(
            messages=tuple(working),
            manifest=initial.manifest,
            tokens=initial.tokens,
            fits=initial.fits,
            handles_created=0,
            compacted_call_ids=(),
            preserved_evidence_ids=before_ids,
        )

    history_before = count_tokens(working[2:])
    handles_created = 0
    changed_call_ids: list[str] = []
    shortened_prose = False

    def _default_to_handle(message: dict[str, Any]) -> dict[str, Any] | None:
        nonlocal handles_created
        raw = message.get("content", "")
        if count_tokens(raw) < min_compact_tokens:
            return None
        try:
            payload = json.loads(raw) if isinstance(raw, str) else raw
        except json.JSONDecodeError:
            payload = raw
        name = tool_names.get(message["tool_call_id"], "unknown")
        handle = store.put(name, payload)
        handles_created += 1
        if on_handle is not None:
            on_handle()
        return handle

    make_handle = to_handle or _default_to_handle

    # Stage 1: swap earliest large tool results for handles while preserving IDs.
    for index, message in enumerate(working):
        if _measure(policy, working).tokens < threshold:
            break
        if message.get("role") != "tool":
            continue
        call_id = message.get("tool_call_id")
        if not isinstance(call_id, str) or call_id in compacted:
            continue
        compacted.add(call_id)
        original_tags = _message_evidence_tags(message)
        handle = make_handle(message)
        if handle is None:
            continue
        if not original_tags.issubset(evidence_id_tags(handle)):
            # Evidence-ID invariant: never replace a tool message if any ID would vanish.
            continue
        working[index] = {
            **message,
            "content": json.dumps(handle, ensure_ascii=False),
        }
        changed_call_ids.append(call_id)

    # Stage 2: shorten older assistant prose (never tool_calls, system, or user).
    if _measure(policy, working).tokens >= threshold:
        cutoff = max(2, len(working) - HISTORY_RECENT_MESSAGES)
        for index in range(2, cutoff):
            if _measure(policy, working).tokens < threshold:
                break
            message = working[index]
            if message.get("role") != "assistant":
                continue
            content = message.get("content")
            if not isinstance(content, str) or len(content) <= ASSISTANT_REPLY_CHARS:
                continue
            candidate = content[:ASSISTANT_REPLY_CHARS] + ELISION
            if not _text_id_tokens(content).issubset(_text_id_tokens(candidate)):
                continue
            working[index] = {**message, "content": candidate}
            shortened_prose = True

    after_ids = _all_evidence_tags(working)
    if not before_ids.issubset(after_ids):
        # Defensive guard: fall back to uncondensed messages rather than losing an ID.
        working = [dict(message) for message in messages]
        changed_call_ids = []
        shortened_prose = False
        after_ids = before_ids

    build = _measure(policy, working)
    manifest = build.manifest
    if changed_call_ids or shortened_prose:
        sections = tuple(
            replace(
                entry,
                original_tokens=history_before,
                action="compressed",
                reason="near_budget",
            )
            if entry.name == "history"
            else entry
            for entry in manifest.sections
        )
        manifest = replace(manifest, sections=sections)

    return CondenseResult(
        messages=tuple(working),
        manifest=manifest,
        tokens=build.tokens,
        fits=build.fits,
        handles_created=handles_created,
        compacted_call_ids=tuple(changed_call_ids),
        preserved_evidence_ids=after_ids,
    )
