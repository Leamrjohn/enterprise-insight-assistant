"""Bounded planner-memory reads, report-derived writes and the memory lifecycle."""

import hashlib
import json
import logging
import math
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, cast

from app.core.config.memory import MemoryConfig
from app.core.config.snapshot import runtime_settings
from app.core.tokenizer import count_tokens
from app.modules.analysis.data.data_request import region_code, region_names
from app.modules.analysis.metrics.metric_validation import (
    equality_filters,
    grouping_columns,
)
from app.modules.analysis.planner.facts import asks_all_time, extract_question_facts
from app.modules.documents.chunks import DocumentChunk
from app.modules.documents.models import Documents
from app.modules.documents.repository import visible_document_ids
from app.modules.documents.rrf import fuse_rrf
from app.modules.documents.search_tokens import jieba_tokens
from app.modules.identity.models import User
from app.modules.knowledge.rag.embeddings import EmbeddingProvider
from app.modules.knowledge.rag.reranker import Reranker
from app.modules.knowledge.rag.validity import business_today
from app.modules.memory.core_blocks import (
    format_core_memory_blocks_for_prompt,
    list_core_memory_blocks,
)
from app.modules.memory.models import AnalysisMemory, MemoryAuditEvent
from app.modules.memory.sources import MemorySource
from app.modules.organizations.models import CompanyMember
from app.modules.organizations.roles import may_analyze
from app.modules.reporting.schemas import (
    WATERMARK_CODES,
    FinalAnalysisReport,
    is_review_text,
)
from app.modules.runtime.context_budget import first_facts
from app.modules.workflow.models import AnalysisTask
from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import event as sa_event
from sqlalchemy import func, literal_column, or_, text
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

# Defaults only; the running values come from MEMORY_* settings (K1).
DEFAULT_MEMORY_RETRIEVAL_VISIBLE = timedelta(
    days=MemoryConfig.model_fields["memory_retrieval_visible_days"].default
)
PERSISTABLE_MEMORY_STATUSES = {"completed", "partial"}
MIN_RELEVANCE = 0.3
# Aligned with documents/vector_repository.py:46 (min_score=0.5 for MiniLM-L12-v2).
MIN_VECTOR_SIMILARITY = 0.50
# Memories the database hands to the scorer at most (R4 M4).
MAX_CANDIDATES = 200
# Cosine alone cannot tell "same phrasing" from "same topic" (v9 r1: unrelated
# revenue memories scored 0.60-0.74); the cross-encoder separates them.
RERANK_TOP_N = 8
MIN_RERANK_SCORE = 0.45
ARCHIVAL_ROUTE_LIMIT = 30
MEMORY_EMBEDDING_DIM = 384
RECENCY_HALF_LIFE_DAYS = 90
MIN_RECENCY = 0.25
_PENDING_EMBEDDING_BACKFILL_KEY = "_pending_memory_embedding_backfill"
_IDENTIFYING_TOKEN = re.compile(r"\d{3,}")
_YEAR_TOKEN = re.compile(r"20\d{2}")
_NOT_A_WORD = re.compile(r"[^\w]+")
# A tsvector prints as 'word':1A 'other':2; index words never contain quotes.
_LEXEME = re.compile(r"'([^']+)'")


class MemoryTransitionError(ValueError):
    """The requested change is not allowed from the memory's current status."""


def without_review_text(content: dict) -> dict:
    """What a memory may show: not the review model's words, which can repeat a
    document the report no longer cites (source_document_ids lists citations)."""
    return {
        **content,
        "limitations": [
            item
            for item in content.get("limitations") or []
            if not is_review_text(item.get("code"))
        ],
    }


def _planner_memory_payload(row: AnalysisMemory) -> dict:
    return {
        "memory_id": row.id,
        "source_task_id": row.source_task_id,
        "memory_type": row.memory_type,
        "content": without_review_text(row.content or {}),
    }


def _memory_tokens(payload: dict) -> int:
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return count_tokens(text)


def _facts_text(row: AnalysisMemory) -> str:
    facts = (row.content or {}).get("confirmed_facts") or []
    return " ".join(str(fact.get("statement", "")) for fact in facts)


def memory_embedding_text(row: AnalysisMemory) -> str:
    """Canonical text embedded for archival pgvector recall (P3-1)."""
    parts: list[str] = []
    facts_text = _facts_text(row).strip()
    if facts_text:
        parts.append(facts_text)
    if row.subject_entities:
        entity_values = [
            entity.split("=", 1)[1] if "=" in entity else entity
            for entity in row.subject_entities
        ]
        joined = " ".join(v for v in entity_values if v)
        if joined:
            parts.append(joined)
    return " ".join(parts).strip()


def _default_embedder() -> EmbeddingProvider:
    from app.modules.knowledge.rag.embeddings_local import LocalEmbeddingProvider

    return LocalEmbeddingProvider()


def _embed_query_safely(
    question: str, *, embedder: EmbeddingProvider | None = None
) -> list[float] | None:
    """Best-effort query embedding; falls back to keyword-only recall on failure."""
    try:
        provider = embedder or _default_embedder()
        vector = provider.embed(question)
        if len(vector) != MEMORY_EMBEDDING_DIM:
            raise ValueError(
                f"expected {MEMORY_EMBEDDING_DIM}-d embedding, got {len(vector)}"
            )
        return [float(v) for v in vector]
    except SoftTimeLimitExceeded:
        raise
    except Exception as exc:  # noqa: BLE001 - keyword search still serves recall
        logger.warning(
            "Archival memory vector query degraded to keyword-only: %s",
            type(exc).__name__,
        )
        return None


def compute_memory_embedding(
    db: Session,
    *,
    memory_id: int,
    company_id: int,
    embedder: EmbeddingProvider | None = None,
) -> bool:
    """Compute and store the 384-d semantic embedding for one active memory."""
    memory = (
        db.query(AnalysisMemory)
        .filter(
            AnalysisMemory.id == memory_id,
            AnalysisMemory.company_id == company_id,
        )
        .first()
    )
    if (
        memory is None
        or memory.status != "active"
        or memory.revoked
        or memory.embedding is not None
    ):
        return False
    text_to_embed = memory_embedding_text(memory)
    if not text_to_embed:
        return False
    provider = embedder or _default_embedder()
    vector = provider.embed(text_to_embed)
    if len(vector) != MEMORY_EMBEDDING_DIM:
        raise ValueError(
            f"expected {MEMORY_EMBEDDING_DIM}-d embedding, got {len(vector)}"
        )
    memory.embedding = [float(v) for v in vector]
    db.flush()
    return True


def _enqueue_memory_embedding_backfill(memory_id: int, company_id: int) -> None:
    """Dispatch async embedding backfill after commit without slowing publish."""
    if runtime_settings().app_env == "test":
        return
    from app.modules.memory.tasks import backfill_memory_embedding

    try:
        cast(Any, backfill_memory_embedding).delay(memory_id, company_id)
    except Exception as exc:  # noqa: BLE001 - keyword search works without embedding
        logger.warning(
            "Memory %s embedding backfill was not queued: %s",
            memory_id,
            type(exc).__name__,
        )


def _schedule_memory_embedding_backfill(
    db: Session, *, memory_id: int, company_id: int
) -> None:
    pending = db.info.setdefault(_PENDING_EMBEDDING_BACKFILL_KEY, [])
    pending.append((memory_id, company_id))


@sa_event.listens_for(Session, "after_commit")
def _dispatch_pending_memory_embedding_backfill(session: Session) -> None:
    # Releasing a savepoint fires this too, before other sessions see the row.
    if session.in_nested_transaction():
        return
    pending = session.info.pop(_PENDING_EMBEDDING_BACKFILL_KEY, None)
    if not pending:
        return
    for memory_id, company_id in pending:
        _enqueue_memory_embedding_backfill(memory_id, company_id)


@sa_event.listens_for(Session, "after_rollback")
def _clear_pending_memory_embedding_backfill(session: Session) -> None:
    session.info.pop(_PENDING_EMBEDDING_BACKFILL_KEY, None)


def _token_weight(token: str) -> int:
    """A customer or supplier number says far more than a common word or a year."""
    if _IDENTIFYING_TOKEN.search(token) and not _YEAR_TOKEN.fullmatch(token):
        return 3
    return 1


def search_words(text: str) -> tuple[str, str]:
    """The text's index words split into identifying ones and the rest."""
    words = jieba_tokens(text)
    return (
        " ".join(w for w in words if _token_weight(w) > 1),
        " ".join(w for w in words if _token_weight(w) == 1),
    )


def memory_search_vector(identifying, other):
    """Identifying words weigh A and the rest D, so ts_rank orders candidates
    the way memory_relevance weighs them (a customer number above a common word).
    """
    # Untyped literals, so PostgreSQL reads them as setweight's "char" argument.
    return func.setweight(
        func.to_tsvector("simple", identifying), literal_column("'A'")
    ).op("||")(func.setweight(func.to_tsvector("simple", other), literal_column("'D'")))


def _entity_codes(words: set[str]) -> set[str]:
    """Region names among the words, as the lowercase codes SQL filters on (M13)."""
    return {code.lower() for code in map(region_code, words) if code}


def _weighted_share(wanted: set[str], words: set[str]) -> float:
    """A wanted word is found as written or as another name of its region, so
    "华西区" finds a memory that says "西部" or whose SQL filtered on WEST (M13)."""
    if not wanted:
        return 0.0
    codes = words | _entity_codes(words)
    found = {
        w
        for w in wanted
        if w in words
        or ((code := region_code(w)) is not None and code.lower() in codes)
    }
    return sum(map(_token_weight, found)) / sum(map(_token_weight, wanted))


def memory_relevance(question: str, text: str) -> float:
    """Share of the question's weighted words that the memory also contains."""
    return _weighted_share(set(jieba_tokens(question)), set(jieba_tokens(text)))


def _memory_words(row: AnalysisMemory) -> set[str]:
    """The stored index words (M4), so scoring does not run jieba per memory."""
    if row.search_vector:
        return set(_LEXEME.findall(row.search_vector))
    return set(jieba_tokens(_facts_text(row)))


def _recency(created_at: datetime, now: datetime) -> float:
    age_days = max((now - created_at).total_seconds() / 86400, 0)
    return max(0.5 ** (age_days / RECENCY_HALF_LIFE_DAYS), MIN_RECENCY)


def memories_with_visible_sources(
    db: Session, *, company_id: int, user_id: int, memories: list[AnalysisMemory]
) -> list[AnalysisMemory]:
    """The memories, in order, whose every source document user_id may still use.

    A memory may not show more than the report it came from (R4 M6).  Dropped:
    unknown sources (None); a source the user can no longer see now
    (visible_document_ids: role lowered, document raised or retired); a source
    past its effective_to (replaced by a newer version, or expired).  A memory
    citing no documents ([]) is kept.
    """
    ids = {i for m in memories if m.source_document_ids for i in m.source_document_ids}
    usable = visible_document_ids(
        db, company_id=company_id, user_id=user_id, document_ids=ids
    )
    if usable:
        usable = {
            document_id
            for (document_id,) in db.query(Documents.id).filter(
                Documents.id.in_(usable),
                or_(
                    Documents.effective_to.is_(None),
                    Documents.effective_to >= business_today(),
                ),
            )
        }
    return [
        m
        for m in memories
        if m.source_document_ids is not None and set(m.source_document_ids) <= usable
    ]


def _source_document_ids(db: Session, report: FinalAnalysisReport) -> list[int] | None:
    """The documents the report cited; None if a citation cannot be resolved."""
    ids = {c.document_id for c in report.document_citations if c.document_id}
    chunk_ids = [c.chunk_id for c in report.document_citations if not c.document_id]
    if chunk_ids:
        found = dict(
            db.query(DocumentChunk.id, DocumentChunk.document_id)
            .filter(DocumentChunk.id.in_(chunk_ids))
            .all()
        )
        if any(chunk_id not in found for chunk_id in chunk_ids):
            return None
        ids |= set(found.values())
    return sorted(ids)


def _may_use_memories(db: Session, *, company_id: int, user_id: int) -> bool:
    """May this user's memories be used in an analysis right now? (R4 M2)

    Checked at read time, not at submit time: an account deactivated or a role
    downgraded while the task waited must not have its memories used.  The role
    is the company role (CompanyMember.role), never the global User.role.
    """
    role = (
        db.query(CompanyMember.role)
        .join(User, User.id == CompanyMember.user_id)
        .filter(
            CompanyMember.company_id == company_id,
            CompanyMember.user_id == user_id,
            CompanyMember.status == "approved",
            User.is_active.is_(True),
        )
        .scalar()
    )
    return role is not None and may_analyze(role)


def select_planner_core_memory(
    db: Session, *, company_id: int | None, user_id: int
) -> tuple[str, dict]:
    """The user's confirmed core blocks as prompt text, plus a manifest without text.

    Same live access check as archival memories (R4 M2): a deactivated account or
    a downgraded role gets nothing.
    """
    manifest: dict = {"blocks": [], "tokens": 0}
    if company_id is None or not _may_use_memories(
        db, company_id=company_id, user_id=user_id
    ):
        return "", manifest
    blocks = [
        block
        for block in list_core_memory_blocks(db, company_id=company_id, user_id=user_id)
        if (block.content or "").strip()
    ]
    text = format_core_memory_blocks_for_prompt(blocks)
    manifest["blocks"] = [
        {"block_key": block.block_key, "version": block.version} for block in blocks
    ]
    manifest["tokens"] = count_tokens(text) if text else 0
    return text, manifest


@dataclass(frozen=True)
class PlanningMemory:
    core_memory: str
    planner_memory: list[dict]
    # What was selected and why, without the text; for the audit event.
    manifests: dict[str, dict]


def select_planning_memory(
    db: Session,
    *,
    company_id: int | None,
    user_id: int,
    question: str,
    reranker: Reranker | None,
) -> PlanningMemory:
    """Core and long-term memory for one task, sharing one token budget."""
    # The task's frozen config snapshot decides, like the memory budget does.
    core_mode = runtime_settings().memory_core_blocks_mode
    core_memory, manifests = "", {}
    memory_budget = None  # unchanged default when nothing is injected
    if core_mode != "off":
        core_memory, core_manifest = select_planner_core_memory(
            db, company_id=company_id, user_id=user_id
        )
        manifests["core_memory"] = {**core_manifest, "mode": core_mode}
        # Core blocks are injected only in enforce mode, and only then share the budget.
        if core_mode != "enforce":
            core_memory = ""
        if core_memory:
            memory_budget = (
                runtime_settings().memory_planner_max_tokens - core_manifest["tokens"]
            )
    if memory_budget is None or memory_budget > 0:
        memories, manifests["planner_memory"] = select_planner_memories(
            db,
            company_id=company_id,
            user_id=user_id,
            question=question,
            max_tokens=memory_budget,
            record_use=True,
            reranker=reranker,
        )
    else:
        # Core blocks filled the whole budget: they take precedence.
        memories = []
        manifests["planner_memory"] = {"skipped": "core_memory_used_budget"}
    return PlanningMemory(core_memory, memories, manifests)


def _rerank_vector_route(
    reranker: Reranker,
    question: str,
    scored: list[tuple[float, AnalysisMemory]],
) -> tuple[list[tuple[float, AnalysisMemory]], dict]:
    """Keep the top vector hits the cross-encoder finds relevant; on failure drop the route."""
    candidates = scored[:RERANK_TOP_N]
    try:
        scores = reranker.score(
            question, [memory_embedding_text(row) for _, row in candidates]
        )
        if len(scores) != len(candidates):
            raise ValueError("reranker returned a different number of scores")
    except SoftTimeLimitExceeded:
        raise  # the task is out of time, not this step
    except Exception as exc:  # noqa: BLE001 - keyword search still serves recall
        logger.warning(
            "Archival memory rerank degraded to keyword-only: %s", type(exc).__name__
        )
        return [], {"scored": 0, "kept": 0, "degraded": True}
    # Rank by the cross-encoder, not the cosine order it just corrected.
    kept = sorted(
        (
            (score, row)
            for (_cosine, row), score in zip(candidates, scores, strict=True)
            if score >= MIN_RERANK_SCORE
        ),
        key=lambda item: item[0],
        reverse=True,
    )
    return kept, {"scored": len(candidates), "kept": len(kept)}


def select_planner_memories(
    db: Session,
    *,
    company_id: int | None,
    user_id: int,
    question: str | None = None,
    limit: int = 8,
    max_tokens: int | None = None,
    record_use: bool = False,
    embedder: EmbeddingProvider | None = None,
    reranker: Reranker | None = None,
) -> tuple[list[dict], dict]:
    settings = runtime_settings()
    if max_tokens is None:
        max_tokens = settings.memory_planner_max_tokens
    """Select whole authorized memories and return a redacted selection manifest.

    Code decides what may be used: company, user, status, source visibility and
    expiry/visibility windows are hard filters.  Only then does archival hybrid
    retrieval (jieba keyword + pgvector semantic fused via shared RRF) rank what
    is left; rows without embeddings fall back cleanly to keyword recall.
    """
    if limit <= 0:
        raise ValueError("limit must be greater than 0")
    if max_tokens <= 0:
        raise ValueError("max_tokens must be greater than 0")

    manifest = {
        "version": "planner-memory/v1",
        "limit": limit,
        "max_tokens": max_tokens,
        "selected_tokens": 0,
        "fragments": [],
    }
    if company_id is None:
        return [], manifest
    if not _may_use_memories(db, company_id=company_id, user_id=user_id):
        return [], manifest
    now = datetime.now(timezone.utc)
    visible_since = now - timedelta(days=settings.memory_retrieval_visible_days)
    base_query = db.query(AnalysisMemory).filter(
        # Deleting a source cascades to its memories, so a set id means the
        # source exists; no join (it misled the planner on fresh statistics).
        AnalysisMemory.memory_source_id.is_not(None),
        AnalysisMemory.company_id == company_id,
        AnalysisMemory.user_id == user_id,
        AnalysisMemory.status == "active",
        AnalysisMemory.revoked.is_(False),
        AnalysisMemory.created_at >= visible_since,
        or_(AnalysisMemory.expires_at.is_(None), AnalysisMemory.expires_at > now),
        or_(
            AnalysisMemory.business_valid_until.is_(None),
            AnalysisMemory.business_valid_until >= business_today(),
        ),
    )
    newest = AnalysisMemory.created_at.desc()
    # Once psycopg prepares this statement, PostgreSQL may switch to a generic
    # plan that cannot see the user or the words and ranks every match (27 ms
    # -> 105 ms at 10,000 memories).  Plan for these values, for this transaction.
    db.execute(text("SET LOCAL plan_cache_mode = force_custom_plan"))
    if question is None:
        candidates = memories_with_visible_sources(
            db,
            company_id=company_id,
            user_id=user_id,
            memories=base_query.order_by(newest).limit(MAX_CANDIDATES).all(),
        )
        rows = candidates[: limit + 1]
    else:
        # Words only (see search_tokens), so quoting them is safe.
        words = set(jieba_tokens(question))
        if not words:
            return [], manifest
        # Every name of a region the question names, so a memory that wrote 西部
        # is a candidate for "华西区" (M13).
        recall = words | {
            token
            for code in _entity_codes(words)
            for name in region_names(code.upper())
            for token in jieba_tokens(name)
        }
        wanted = func.to_tsquery("simple", " | ".join(f"'{w}'" for w in sorted(recall)))
        # shortcut: rows written before M4 have no search_vector and stay
        # candidates until archival visibility retires them; backfill if needed.
        keyword_query = base_query.filter(
            or_(
                AnalysisMemory.search_vector.is_(None),
                AnalysisMemory.search_vector.op("@@")(wanted),
            )
        ).order_by(
            func.ts_rank(AnalysisMemory.search_vector, wanted).desc().nulls_last(),
            newest,
        )
        keyword_candidates = memories_with_visible_sources(
            db,
            company_id=company_id,
            user_id=user_id,
            memories=keyword_query.limit(MAX_CANDIDATES).all(),
        )
        keyword_scored: list[tuple[float, AnalysisMemory]] = []
        for row in keyword_candidates:
            relevance = _weighted_share(words, _memory_words(row))
            if relevance < MIN_RELEVANCE:
                continue
            score = (
                relevance
                * _recency(row.created_at, now)
                * row.importance
                * row.confidence
            )
            keyword_scored.append((score, row))
        keyword_scored.sort(key=lambda item: item[0], reverse=True)

        vector_scored: list[tuple[float, AnalysisMemory]] = []
        has_embeddings = (
            base_query.filter(AnalysisMemory.embedding.is_not(None))
            .with_entities(AnalysisMemory.id)
            .first()
            is not None
        )
        if has_embeddings:
            query_embedding = _embed_query_safely(question, embedder=embedder)
            if query_embedding is not None:
                # shortcut: HNSW filters user_id/status after graph scan (default ef_search=40);
                # when a company exceeds ~50k memories, enable hnsw.iterative_scan or raise ef_search.
                distance = AnalysisMemory.embedding.cosine_distance(query_embedding)
                similarity = 1.0 - distance
                vector_raw = (
                    base_query.with_entities(
                        AnalysisMemory, similarity.label("similarity")
                    )
                    .filter(
                        AnalysisMemory.embedding.is_not(None),
                        similarity >= MIN_VECTOR_SIMILARITY,
                    )
                    .order_by(distance.asc(), newest)
                    .limit(min(ARCHIVAL_ROUTE_LIMIT, MAX_CANDIDATES))
                    .all()
                )
                if vector_raw:
                    visible_vector_ids = {
                        row.id
                        for row in memories_with_visible_sources(
                            db,
                            company_id=company_id,
                            user_id=user_id,
                            memories=[row for row, _sim in vector_raw],
                        )
                    }
                    for row, sim in vector_raw:
                        if row.id not in visible_vector_ids or sim is None:
                            continue
                        sim_val = float(sim)
                        if math.isnan(sim_val) or sim_val < MIN_VECTOR_SIMILARITY:
                            continue
                        score = (
                            sim_val
                            * _recency(row.created_at, now)
                            * row.importance
                            * row.confidence
                        )
                        vector_scored.append((score, row))
                    vector_scored.sort(key=lambda item: item[0], reverse=True)

        if vector_scored and reranker is not None:
            vector_scored, manifest["rerank"] = _rerank_vector_route(
                reranker, question, vector_scored
            )

        if not vector_scored:
            rows = [row for _, row in keyword_scored[: limit + 1]]
        else:
            routes: list[tuple[str, list[tuple[float, AnalysisMemory]]]] = []
            if keyword_scored:
                routes.append(("keyword", keyword_scored[:ARCHIVAL_ROUTE_LIMIT]))
            routes.append(("vector", vector_scored[:ARCHIVAL_ROUTE_LIMIT]))
            fused = fuse_rrf(
                routes,
                key_fn=lambda item: item[1].id,
                score_fn=lambda item: item[0],
                rrf_k=settings.rag_rrf_k,
            )
            rows = [entry.item[1] for entry in fused[: limit + 1]]

    selected: list[dict] = []
    for index, row in enumerate(rows):
        fragment = {
            "memory_id": row.id,
            "source_task_id": row.source_task_id,
            "decision": "omitted",
            "reason": "message_count_limit" if index >= limit else None,
            "selected_tokens": 0,
        }
        if index >= limit:
            manifest["fragments"].append(fragment)
            continue
        payload = _planner_memory_payload(row)
        tokens = _memory_tokens(payload)
        if manifest["selected_tokens"] + tokens > max_tokens:
            fragment["reason"] = "token_budget_exhausted"
            manifest["fragments"].append(fragment)
            continue
        selected.append(payload)
        manifest["selected_tokens"] += tokens
        fragment.update(
            {
                "decision": "selected",
                "reason": "within_budget",
                "selected_tokens": tokens,
            }
        )
        manifest["fragments"].append(fragment)
        if record_use:
            row.last_used_at = now
            row.use_count += 1
    return selected, manifest


def planner_memories(
    db: Session, *, company_id: int | None, user_id: int, limit: int = 8
) -> list[dict]:
    """Compatibility wrapper for callers that only need bounded memory payloads."""
    memories, _ = select_planner_memories(
        db, company_id=company_id, user_id=user_id, limit=limit
    )
    return memories


def _set_status(memory: AnalysisMemory, status: str) -> None:
    """Change status and keep the recorded-time interval (M12).

    Leaving active ends it at the database clock (the same one created_at
    uses); coming back reopens it; between two inactive states the first end
    stays, since that is when the memory stopped being believed.
    """
    if status == "active":
        memory.recorded_until = None
    elif memory.status == "active" or memory.recorded_until is None:
        memory.recorded_until = func.now()
    memory.status = status


def _audit(
    db: Session,
    memory: AnalysisMemory,
    *,
    action: str,
    actor_kind: str,
    actor_user_id: int | None = None,
    reason: str | None = None,
    details: dict | None = None,
) -> None:
    db.add(
        MemoryAuditEvent(
            company_id=memory.company_id,
            memory_id=memory.id,
            original_memory_id=memory.id,
            action=action,
            actor_kind=actor_kind,
            actor_user_id=actor_user_id,
            reason=reason,
            details=details or {},
        )
    )


def subject_key_for(question: str) -> str:
    """The same question asked again is about the same subject."""
    normalized = _NOT_A_WORD.sub("", question).lower()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class MemorySubject:
    """What a memory is about: one registered metric, for some entities, over a time."""

    metric: str
    entities: tuple[str, ...]
    period_start: date | None
    period_end: date | None
    # The Planner's wording, used only when the question has no dates ("本月").
    period_text: str | None
    # M-1: what the rows are grouped by; empty for a single total.
    grouping: tuple[str, ...] = ()


def _has_unregistered(report: FinalAnalysisReport) -> bool:
    return any(item.code == "metric_unregistered" for item in report.limitations)


def memory_subject(
    question: str, evaluation_facts: dict, report: FinalAnalysisReport, today: date
) -> MemorySubject | None:
    """The structured subject of a report, or None to fall back to the question hash.

    Metric: the registered metric refs of the data evidence (none, e.g. a
    document-only question, falls back).  Entities: what the executed SQL pinned
    columns to ("customers.region_code=EAST"), so every wording of 华东 is one
    entity and a customer named 华东贸易 is another (M13); SQL that is missing or
    cannot be parsed falls back.  Period: the dates code finds in the question, else in
    the Planner's period wording ("本月" -> "2026-12"); the wording itself is
    kept only when neither parses ("2026-Q4").
    """
    if _has_unregistered(report):
        return None  # another figure than the registered one its key would name
    metrics = sorted(
        {
            reference
            for evidence in report.data_evidence
            if evidence.metric_assessment is not None
            and evidence.metric_assessment.metric_definition_ref
            # One query may carry several metrics, joined by commas.
            for reference in evidence.metric_assessment.metric_definition_ref.split(",")
        }
    )
    if not metrics:
        return None
    filters = [
        equality_filters(evidence.sql) if evidence.sql else None
        for evidence in report.data_evidence
        if evidence.metric_assessment is not None
        and evidence.metric_assessment.metric_definition_ref
    ]
    readable = [found for found in filters if found is not None]
    if len(readable) != len(filters):
        return None
    entities = tuple(sorted(set().union(*readable)))
    groups = [
        grouping_columns(evidence.sql) if evidence.sql else set()
        for evidence in report.data_evidence
        if evidence.metric_assessment is not None
        and evidence.metric_assessment.metric_definition_ref
    ]
    if any(found is None for found in groups):
        return None
    period_text = evaluation_facts.get("period")
    period_text = period_text if isinstance(period_text, str) else None
    # Dates compare, wording does not: "2026-12" and "2026年12月" are one month.
    periods = extract_question_facts(question, today).periods or (
        extract_question_facts(period_text, today).periods if period_text else ()
    )
    return MemorySubject(
        metric=",".join(metrics),
        entities=entities,
        period_start=min(start for start, _ in periods) if periods else None,
        period_end=max(end for _, end in periods) if periods else None,
        period_text=None if periods else period_text,
        grouping=tuple(sorted(set().union(*(found or set() for found in groups)))),
    )


def structured_subject_key(company_id: int, subject: MemorySubject) -> str:
    """Same company, metric, entities and period give the same key, whatever the wording."""
    parts = [
        company_id,
        subject.metric,
        list(subject.entities),
        subject.period_start.isoformat() if subject.period_start else None,
        subject.period_end.isoformat() if subject.period_end else None,
        subject.period_text,
    ]
    if subject.grouping:
        # Only grouped subjects gain a part, so keys of plain totals are unchanged.
        parts.append(list(subject.grouping))
    return hashlib.sha256(
        json.dumps(parts, ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def memory_importance(report: FinalAnalysisReport) -> float:
    """How much a memory should weigh in ranking, 0..1, decided by code (R4 M3).

    From 0.5: complete +0.2, otherwise -0.2; both data and document evidence
    +0.1; any document finding with qualifications +0.1.
    """
    importance = 0.5
    importance += 0.2 if report.complete else -0.2
    if report.data_evidence and report.document_citations:
        importance += 0.1
    if any(finding.qualifications for finding in report.document_findings):
        importance += 0.1
    return importance


def business_valid_until(question: str, today: date) -> date | None:
    """The last business day a memory may be used, or None (R4 M3).

    Only facts about a period that is still running go stale by date; everything
    else is retired by events (a newer report on the subject, M5; a source
    document replaced or retired, M6) and by the retention TTL.

    Today is returned for a period containing today, for an all-time total, and for
    relative wording ("本月", "上个月"): it carries no dates and means something else
    tomorrow.
    Readers keep a memory while business_valid_until >= today.
    """
    facts = extract_question_facts(question, today)
    if (
        facts.period_is_relative
        or asks_all_time(question)
        or any(start <= today <= end for start, end in facts.periods)
    ):
        return today
    return None


def persist_report_memory(
    db: Session, *, task: AnalysisTask, report: FinalAnalysisReport
) -> AnalysisMemory | None:
    """Persist bounded, source-linked facts only after a report is published.

    A newer report on the same subject replaces the older memory.  One saying the
    same thing only extends the old memory's retention.
    """
    company_id = getattr(task, "company_id", None)
    # Decision 42 step 2a-2: a partial answer is a completed task.  A complete
    # report cut short by a stop still differs here, so it is not remembered.
    answered = "partial" if task.answered_partially else task.status
    if (
        company_id is None
        or task.status not in PERSISTABLE_MEMORY_STATUSES
        or task.stage != "completed"
        or ("completed" if report.complete else "partial") != answered
        or not report.confirmed_facts
    ):
        return None
    idempotency_key = f"validated-report:{task.id}"
    source = (
        db.query(MemorySource)
        .filter(MemorySource.idempotency_key == idempotency_key)
        .first()
    )
    existing = (
        db.query(AnalysisMemory)
        .filter(AnalysisMemory.memory_source_id == source.id)
        .first()
        if source is not None
        else None
    )
    if existing is not None:
        return existing
    content = {
        "confirmed_facts": first_facts(
            [fact.model_dump() for fact in report.confirmed_facts]
        ),
        # W3-8: the data's date belongs to this report, not to a later question.
        "limitations": [
            limitation.model_dump()
            for limitation in report.limitations
            if limitation.code not in WATERMARK_CODES
        ],
    }
    result_data = task.result_data if isinstance(task.result_data, dict) else {}
    facts = result_data.get("evaluation_facts")
    # M-1: a follow-up ("华南呢") is read as the Planner completed it.
    plan = result_data.get("plan")
    resolved = plan.get("resolved_question") if isinstance(plan, dict) else None
    question = (
        resolved if isinstance(resolved, str) and resolved.strip() else task.question
    )
    subject = memory_subject(
        question or "",
        facts if isinstance(facts, dict) else {},
        report,
        business_today(),
    )
    subject_key = (
        structured_subject_key(company_id, subject)
        if subject is not None
        else subject_key_for(question or "")
    )
    forgotten = _forgotten_match(
        db,
        company_id=company_id,
        user_id=task.user_id,
        key=subject_key,
        content=content,
    )
    if forgotten is not None:
        # User approved #2047 (option A): a forgotten subject stays forgotten,
        # whatever value a later report finds, until the forget is undone.
        _audit(
            db,
            forgotten,
            action="forgotten_kept",
            actor_kind="system",
            details={"source_task_id": task.id},
        )
        return None
    valid_until = business_valid_until(question or "", business_today())
    expires_at = datetime.now(timezone.utc) + timedelta(
        days=runtime_settings().memory_retrieval_visible_days
    )
    previous = (
        db.query(AnalysisMemory)
        .filter(
            AnalysisMemory.company_id == task.company_id,
            AnalysisMemory.user_id == task.user_id,
            AnalysisMemory.subject_key == subject_key,
            AnalysisMemory.status == "active",
        )
        .order_by(AnalysisMemory.id.desc())
        .with_for_update()
        .first()
    )
    if previous is not None and _same_facts(previous.content, content):
        previous.expires_at = expires_at
        # Re-confirmed today: the old date would retire a fact that still holds.
        previous.business_valid_until = valid_until
        _audit(
            db,
            previous,
            action="duplicate_ignored",
            actor_kind="system",
            details={"source_task_id": task.id},
        )
        return previous
    if source is None:
        source = MemorySource(
            company_id=task.company_id,
            source_task_id=task.id,
            source_type="validated_report",
            idempotency_key=idempotency_key,
        )
        db.add(source)
        db.flush()
    memory = AnalysisMemory(
        company_id=task.company_id,
        user_id=task.user_id,
        source_task_id=task.id,
        memory_source_id=source.id,
        memory_type="validated_report_facts",
        layer="fact",
        content=content,
        subject_key=subject_key,
        subject_metric=subject.metric if subject else None,
        subject_entities=list(subject.entities) if subject else None,
        period_start=subject.period_start if subject else None,
        period_end=subject.period_end if subject else None,
        # The filter values join the words, so the code (EAST) is findable (M13).
        search_vector=memory_search_vector(
            *search_words(
                " ".join(fact["statement"] for fact in content["confirmed_facts"])
                + " "
                + " ".join(
                    e.split("=", 1)[1] for e in (subject.entities if subject else ())
                )
            )
        ),
        source_document_ids=_source_document_ids(db, report),
        confidence=(0.9 if report.complete and not _has_unregistered(report) else 0.6),
        importance=memory_importance(report),
        business_valid_until=valid_until,
        expires_at=expires_at,
    )
    db.add(memory)
    db.flush()
    _schedule_memory_embedding_backfill(
        db, memory_id=memory.id, company_id=memory.company_id
    )
    _audit(
        db,
        memory,
        action="created",
        actor_kind="system",
        details={"source_task_id": task.id},
    )
    if previous is not None:
        # The newer knowledge is the one whose task started later, whatever order
        # they were written in: a slow or retried task that read older data must
        # not replace a newer conclusion (M12).  It is recorded, never current.
        late = _started_later(db, previous, task)
        older, newer = (memory, previous) if late else (previous, memory)
        _set_status(older, "superseded")
        older.superseded_by_id = newer.id
        _audit(
            db,
            older,
            action="superseded",
            actor_kind="system",
            # Why the two were judged one subject: the audit for a conflict (M5).
            details={
                "replaced_by": newer.id,
                "late_arrival": late,
                "subject_key": subject_key,
                "subject_metric": memory.subject_metric,
                "subject_entities": memory.subject_entities,
                "period": [
                    str(memory.period_start) if memory.period_start else None,
                    str(memory.period_end) if memory.period_end else None,
                ],
            },
        )
    return memory


def _forgotten_match(
    db: Session, *, company_id: int, user_id: int, key: str, content: dict
) -> AnalysisMemory | None:
    """A memory this user forgot on the same subject, or with the same facts.

    Only a user's forget counts: a reviewer's revoke says the facts were wrong,
    and an undone write was never confirmed, so neither blocks a new report.
    """
    revoked = (
        db.query(AnalysisMemory)
        .filter(
            AnalysisMemory.company_id == company_id,
            AnalysisMemory.user_id == user_id,
            AnalysisMemory.status == "revoked",
        )
        .order_by(AnalysisMemory.id.desc())
        .all()
    )
    for memory in revoked:
        if memory.subject_key != key and not _same_facts(memory.content, content):
            continue
        last = (
            db.query(MemoryAuditEvent.action)
            .filter(
                MemoryAuditEvent.memory_id == memory.id,
                MemoryAuditEvent.action != "forgotten_kept",
            )
            .order_by(MemoryAuditEvent.id.desc())
            .limit(1)
            .scalar()
        )
        if last == "forgotten":
            return memory
    return None


def _started_later(db: Session, previous: AnalysisMemory, task) -> bool:
    """True if previous came from a task that started after task did."""
    started = getattr(task, "created_at", None)
    other = db.get(AnalysisTask, previous.source_task_id)
    return started is not None and other is not None and other.created_at > started


def memories_as_of(
    db: Session,
    *,
    company_id: int,
    user_id: int,
    recorded_at: datetime,
    true_on: date | None = None,
) -> list[AnalysisMemory]:
    """The user's memories the system believed at recorded_at, oldest first (M12).

    Recorded time: created_at <= recorded_at, and recorded_until is None or later
    than recorded_at.  With true_on, also business time: only memories whose
    period covers that day.  Deleted rows count too: they were believed before.
    """
    query = db.query(AnalysisMemory).filter(
        AnalysisMemory.company_id == company_id,
        AnalysisMemory.user_id == user_id,
        AnalysisMemory.created_at <= recorded_at,
        or_(
            AnalysisMemory.recorded_until.is_(None),
            AnalysisMemory.recorded_until > recorded_at,
        ),
    )
    if true_on is not None:
        query = query.filter(
            AnalysisMemory.period_start <= true_on,
            AnalysisMemory.period_end >= true_on,
        )
    return query.order_by(AnalysisMemory.created_at, AnalysisMemory.id).all()


def _same_facts(left: dict, right: dict) -> bool:
    def statements(content: dict) -> list[str]:
        return sorted(
            str(fact.get("statement")) for fact in content.get("confirmed_facts") or []
        )

    return statements(left) == statements(right)


def flag_memory(
    db: Session,
    memory: AnalysisMemory,
    *,
    actor_kind: str,
    reason: str,
    actor_user_id: int | None = None,
) -> None:
    """Stop using a memory until a person looks at it; nothing is removed yet."""
    if memory.status != "active":
        raise MemoryTransitionError(f"cannot flag a memory in status {memory.status}")
    _set_status(memory, "flagged")
    _audit(
        db,
        memory,
        action="flagged",
        actor_kind=actor_kind,
        actor_user_id=actor_user_id,
        reason=reason,
    )


def flag_memories_from_model(
    db: Session, *, company_id: int, flags: list[dict], allowed_ids: set[int]
) -> list[int]:
    """Record a model's suspicions, only on memories this task really used.

    N-5 / decision 11 (2026-12-20): the model only proposes; the memory stays
    active and in use until a person flags it (POST /memories/{id}/flag).  The
    suspicion is an audit event the person can read.
    """
    flagged = []
    for item in flags:
        memory_id = item.get("memory_id")
        if memory_id not in allowed_ids:
            continue
        memory = db.get(AnalysisMemory, memory_id)
        if (
            memory is None
            or memory.company_id != company_id
            or memory.status != "active"
        ):
            continue
        _audit(
            db,
            memory,
            action="model_suspected",
            actor_kind="model",
            reason=str(item.get("reason") or "")[:500],
        )
        flagged.append(memory.id)
    return flagged


@dataclass(frozen=True)
class MemoryReview:
    decision: str  # restore, revoke or replace
    reason: str
    reviewer_user_id: int
    replacement_memory_id: int | None = None


def forget_memory(
    db: Session, memory: AnalysisMemory, *, actor_user_id: int, reason: str
) -> str:
    """T11d: an approved memory_forget; returns the status undo goes back to."""
    if memory.status not in {"active", "flagged"}:
        raise MemoryTransitionError(f"cannot forget a memory in status {memory.status}")
    previous = memory.status
    _set_status(memory, "revoked")
    memory.revoked = True
    _audit(
        db,
        memory,
        action="forgotten",
        actor_kind="user",
        actor_user_id=actor_user_id,
        reason=reason,
        details={"previous_status": previous},
    )
    return previous


def restore_forgotten_memory(
    db: Session, memory: AnalysisMemory, *, previous_status: str, actor_user_id: int
) -> None:
    """T11d: undo of forget_memory, inside the undo window."""
    if memory.status != "revoked":
        raise MemoryTransitionError("only a forgotten memory can be restored")
    _set_status(memory, previous_status)
    memory.revoked = False
    _audit(
        db,
        memory,
        action="restored",
        actor_kind="user",
        actor_user_id=actor_user_id,
    )


def undo_memory_write(
    db: Session,
    memory: AnalysisMemory,
    *,
    superseded_ids: list[int],
    actor_user_id: int,
) -> None:
    """T11d: undo of an approved memory_write that created this memory."""
    _set_status(memory, "revoked")
    memory.revoked = True
    _audit(
        db,
        memory,
        action="write_undone",
        actor_kind="user",
        actor_user_id=actor_user_id,
    )
    for previous in (
        db.query(AnalysisMemory)
        .filter(
            AnalysisMemory.id.in_(superseded_ids),
            AnalysisMemory.superseded_by_id == memory.id,
        )
        .all()
    ):
        _set_status(previous, "active")
        previous.superseded_by_id = None
        _audit(
            db,
            previous,
            action="restored",
            actor_kind="user",
            actor_user_id=actor_user_id,
        )


def review_memory(db: Session, memory: AnalysisMemory, review: MemoryReview) -> None:
    """A person's decision on a flagged memory.

    A replacement must be another active memory: people decide which memory is
    right, but only validated reports can put new facts into memory.
    """
    if memory.status != "flagged":
        raise MemoryTransitionError("only a flagged memory can be reviewed")
    details: dict = {}
    if review.decision == "restore":
        _set_status(memory, "active")
    elif review.decision == "revoke":
        _set_status(memory, "revoked")
        memory.revoked = True
    elif review.decision == "replace":
        replacement = (
            db.get(AnalysisMemory, review.replacement_memory_id)
            if review.replacement_memory_id is not None
            else None
        )
        if (
            replacement is None
            or replacement.id == memory.id
            or replacement.company_id != memory.company_id
            or replacement.status != "active"
        ):
            raise MemoryTransitionError("replacement must be an active memory")
        _set_status(memory, "superseded")
        memory.superseded_by_id = replacement.id
        details["replaced_by"] = replacement.id
    else:
        raise MemoryTransitionError(f"unknown decision {review.decision}")
    _audit(
        db,
        memory,
        action=f"review_{review.decision}",
        actor_kind="user",
        actor_user_id=review.reviewer_user_id,
        reason=review.reason,
        details=details,
    )


def _scrub_audit(db: Session, memory: AnalysisMemory) -> None:
    """Before a memory is purged, its audit keeps only who did what and when (M11).

    A flag reason can quote the facts and a supersede records the subject (a
    customer's name), so after the purge nothing could be read back: reasons
    are cleared and details keep only their numeric values (ids such as
    replaced_by).  The rows themselves stay, with the original memory id.
    """
    for event in db.query(MemoryAuditEvent).filter(
        MemoryAuditEvent.company_id == memory.company_id,
        MemoryAuditEvent.original_memory_id == memory.id,
    ):
        event.reason = None
        event.details = {
            key: value
            for key, value in (event.details or {}).items()
            if isinstance(value, int)
        }


def cleanup_memories(
    db: Session, *, company_id: int, now: datetime | None = None
) -> dict[str, int]:
    """Soft-delete what has outlived retention, then purge what was deleted long ago.

    A flagged memory waits for its review even if it expires, so that a pending
    decision is not lost to the calendar.
    """
    now = now or datetime.now(timezone.utc)
    expired = (
        db.query(AnalysisMemory)
        .filter(
            AnalysisMemory.company_id == company_id,
            AnalysisMemory.status.in_(("active", "superseded", "revoked")),
            or_(
                AnalysisMemory.expires_at <= now,
                AnalysisMemory.business_valid_until < business_today(),
            ),
        )
        .all()
    )
    for memory in expired:
        previous_status = memory.status
        _set_status(memory, "deleted")
        memory.deleted_at = now
        _audit(
            db,
            memory,
            action="soft_deleted",
            actor_kind="system",
            details={"previous_status": previous_status},
        )
    purge_before = now - timedelta(
        days=runtime_settings().memory_soft_delete_retention_days
    )
    purgeable = (
        db.query(AnalysisMemory)
        .filter(
            AnalysisMemory.company_id == company_id,
            AnalysisMemory.status == "deleted",
            AnalysisMemory.deleted_at <= purge_before,
        )
        .all()
    )
    for memory in purgeable:
        _scrub_audit(db, memory)
        _audit(db, memory, action="purged", actor_kind="system")
        db.flush()
        db.delete(memory)
    db.flush()
    return {"soft_deleted": len(expired), "purged": len(purgeable)}
