from dataclasses import replace
from datetime import date

from app.core.config.snapshot import runtime_settings
from app.core.exceptions import EmbeddingError, VectorSearchError
from app.modules.documents.chunk_repository import passage_versions
from app.modules.documents.chunks import DocumentChunk
from app.modules.documents.rrf import fuse_rrf
from app.modules.documents.search_tokens import TOKENIZERS, identifier_tokens
from app.modules.documents.vector_repository import (
    parent_chunks,
    search_keyword_chunks,
    search_similar_chunks,
)
from app.modules.knowledge.rag.embeddings import EmbeddingProvider
from app.modules.knowledge.rag.engine import EvidenceRef
from app.modules.knowledge.rag.validity import ValidityWindow
from app.utils.document_chunk import SUPPORTED_CHUNK_STRATEGIES
from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import select
from sqlalchemy.orm import Session


def _iso(value: date | None) -> str | None:
    return value.isoformat() if value is not None else None


def retrieve_evidence(
    db: Session,
    question: str,
    company_id: int,
    embedder: EmbeddingProvider,
    *,
    top_k: int = 10,
    min_score: float = 0.3,
    document_ids: list[int] | None = None,
    chunk_strategies: tuple[str, ...] = ("paragraph_v1",),
    validity: ValidityWindow | None = None,
    keyword_tokenizer: str | None = None,
    identifier_route: bool = False,
    unindexed: list[int] | None = None,
) -> list[EvidenceRef]:
    """为指定公司内已冻结的文档范围检索证据。"""
    if not question.strip():
        raise ValueError("question must not be empty")
    if (
        not chunk_strategies
        or len(set(chunk_strategies)) != len(chunk_strategies)
        or not set(chunk_strategies).issubset(SUPPORTED_CHUNK_STRATEGIES)
    ):
        raise ValueError("retrieval chunk strategies are invalid")

    try:
        embedding = embedder.embed(question)
    except SoftTimeLimitExceeded:
        raise  # the task is out of time, not this step
    except Exception as exc:
        raise EmbeddingError("Failed to embed retrieval question") from exc

    try:
        if document_ids is not None:
            indexed_pairs = set(
                db.execute(
                    select(DocumentChunk.document_id, DocumentChunk.chunk_strategy)
                    .where(
                        DocumentChunk.company_id == company_id,
                        DocumentChunk.document_id.in_(document_ids),
                        DocumentChunk.chunk_strategy.in_(chunk_strategies),
                    )
                    .distinct()
                ).all()
            )
            missing = [
                document_id
                for document_id in document_ids
                if any(
                    (document_id, strategy) not in indexed_pairs
                    for strategy in chunk_strategies
                )
            ]
            if missing and len(missing) == len(document_ids):
                raise ValueError("retrieval chunk strategy index is incomplete")
            if missing:
                # W0-12: one document missing its index no longer fails the
                # whole search; it is left out and the caller says so.
                document_ids = [d for d in document_ids if d not in missing]
                if unindexed is not None:
                    unindexed.extend(missing)
        valid_between = (validity.start, validity.end) if validity else None
        keyword_tokens = (
            TOKENIZERS[keyword_tokenizer](question) if keyword_tokenizer else []
        )
        keyword_routes = [("keyword", keyword_tokens)] if keyword_tokenizer else []
        if identifier_route and (identifiers := identifier_tokens(question)):
            keyword_routes.append(("identifier", identifiers))
        # One ranked list per route, labelled with how it found its chunks.
        routes: list[tuple[str, list[dict]]] = []
        for strategy in chunk_strategies:
            routes.append(
                (
                    strategy,
                    search_similar_chunks(
                        db=db,
                        embedding=embedding,
                        company_id=company_id,
                        question=question,
                        top_k=top_k,
                        min_score=min_score,
                        document_ids=document_ids,
                        chunk_strategy=strategy,
                        valid_between=valid_between,
                    ),
                )
            )
            for name, tokens in keyword_routes:
                routes.append(
                    (
                        f"{name}:{strategy}",
                        search_keyword_chunks(
                            db=db,
                            tokens=tokens,
                            embedding=embedding,
                            company_id=company_id,
                            top_k=top_k,
                            document_ids=document_ids,
                            chunk_strategy=strategy,
                            valid_between=valid_between,
                        ),
                    )
                )
        if len(routes) == 1:
            label, rows = routes[0]
            found = [_evidence(row, (label,)) for row in rows]
        else:
            found = _fuse_routes(routes)[:top_k]
        versions = (
            passage_versions(
                db, company_id=company_id, chunk_ids=[e.chunk_id for e in found]
            )
            if found
            else {}
        )
    except SoftTimeLimitExceeded:
        raise  # the task is out of time, not this step
    except Exception as exc:
        raise VectorSearchError("Failed to search document vectors") from exc
    return [replace(e, **versions.get(e.chunk_id, {})) for e in found]


def retrieve_parents(
    db: Session,
    evidences: list[EvidenceRef],
    company_id: int,
    *,
    document_ids: list[int] | None = None,
    validity: ValidityWindow | None = None,
) -> dict[int, EvidenceRef]:
    """The parent of each evidence that has one, by the evidence's chunk id.

    ``document_ids`` and ``validity`` are those of the search that found them.
    """
    child_ids = [e.chunk_id for e in evidences if "parent_index" in (e.meta or {})]
    if not child_ids:
        return {}
    try:
        rows = parent_chunks(
            db,
            company_id=company_id,
            child_ids=child_ids,
            document_ids=document_ids,
            valid_between=(validity.start, validity.end) if validity else None,
        )
        versions = passage_versions(
            db,
            company_id=company_id,
            chunk_ids={row["chunk_id"] for row in rows.values()},
        )
    except SoftTimeLimitExceeded:
        raise  # the task is out of time, not this step
    except Exception as exc:
        raise VectorSearchError("Failed to read parent chunks") from exc
    # Without its hashes a citation of the parent could never stand.
    return {
        child_id: replace(_evidence(row, ()), **versions[row["chunk_id"]])
        for child_id, row in rows.items()
        if row["chunk_id"] in versions
    }


def _evidence(row: dict, labels: tuple[str, ...]) -> EvidenceRef:
    return EvidenceRef(
        chunk_id=row["chunk_id"],
        document_id=row["document_id"],
        content=row["content"],
        score=float(row["score"]),
        document_name=row.get("document_name"),
        document_type=row.get("document_type"),
        page_number=row.get("page_number"),
        paragraph_start=row.get("paragraph_start"),
        paragraph_end=row.get("paragraph_end"),
        chunk_strategy=row["chunk_strategy"],
        meta=row.get("meta"),
        retrieval_strategies=labels,
        effective_from=_iso(row.get("effective_from")),
        effective_to=_iso(row.get("effective_to")),
        applies_to=row.get("applies_to"),
    )


def _fuse_routes(routes: list[tuple[str, list[dict]]]) -> list[EvidenceRef]:
    """Reciprocal rank fusion: rank position decides, so routes with different
    score scales can be combined.  Text found twice counts as one chunk."""
    fused = fuse_rrf(
        routes,
        key_fn=lambda row: (row["document_id"], " ".join(row["content"].split())),
        score_fn=lambda row: float(row["score"]),
        rrf_k=runtime_settings().rag_rrf_k,
    )
    return [_evidence(entry.item, entry.labels) for entry in fused]
