from collections.abc import Collection, Iterable

from app.modules.documents.chunks import DocumentChunk
from app.modules.documents.models import Documents
from app.modules.documents.search_tokens import search_vector_expression
from sqlalchemy import func
from sqlalchemy.orm import Session


def add_chunk(
    db: Session,
    *,
    document_id: int,
    company_id: int,
    chunk_strategy: str,
    chunk_index: int,
    content: str,
    token_count: int,
    embedding: list[float],
    page_number: int | None = None,
    paragraph_start: int | None = None,
    paragraph_end: int | None = None,
) -> DocumentChunk:
    chunk = DocumentChunk(
        document_id=document_id,
        company_id=company_id,
        chunk_strategy=chunk_strategy,
        chunk_index=chunk_index,
        content=content,
        token_count=token_count,
        embedding=embedding,
        search_vector=search_vector_expression(content),
        page_number=page_number,
        paragraph_start=paragraph_start,
        paragraph_end=paragraph_end,
    )
    db.add(chunk)
    db.flush()
    return chunk


def get_chunks_by_document_id(
    db: Session,
    document_id: int,
) -> list[DocumentChunk]:
    return (
        db.query(DocumentChunk)
        .filter(
            DocumentChunk.document_id == document_id,
        )
        .order_by(DocumentChunk.chunk_strategy, DocumentChunk.chunk_index)
        .all()
    )


def text_sha256(column):
    return func.encode(func.sha256(func.convert_to(column, "UTF8")), "hex")


def passage_versions(
    db: Session, *, company_id: int, chunk_ids: Collection[int]
) -> dict[int, dict]:
    """What a citation freezes about each passage: its document's version and both
    text hashes.  Only for the few passages a search returns: it hashes the whole
    document once per passage."""
    rows = (
        db.query(
            DocumentChunk.id,
            Documents.version_number,
            text_sha256(Documents.content),
            text_sha256(DocumentChunk.content),
        )
        .join(Documents, Documents.id == DocumentChunk.document_id)
        .filter(
            DocumentChunk.company_id == company_id,
            Documents.company_id == company_id,
            # Edited since the search: its text is newer than its passages.
            Documents.status == "completed",
            DocumentChunk.id.in_(chunk_ids),
        )
        .all()
    )
    return {
        chunk_id: {
            "version_number": version_number,
            "document_sha256": document_sha256,
            "content_sha256": content_sha256,
        }
        for chunk_id, version_number, document_sha256, content_sha256 in rows
    }


def standing_citations(
    db: Session, *, company_id: int | None, citations: Iterable[dict]
) -> dict[int, int]:
    """chunk_id -> document_id of the citations whose passage still stands.

    An edit changes the document at once but its chunk rows only when it is
    indexed again, so a chunk id proves nothing in between and is gone afterwards.
    The citation stands when the same document, not retired, still has the same
    full text and holds the same passage.  A document that had no stored text must
    still have none and hold that very row; a citation without a passage hash never
    stands.  Whether the reader may see the document is the caller's check.
    """
    wanted = {}
    for citation in citations:
        source = citation.get("source") or {}
        key = (
            citation.get("document_id"),
            source.get("document_sha256"),
            source.get("content_sha256"),
        )
        if key[0] and key[2]:
            wanted[citation["chunk_id"]] = key
    if company_id is None or not wanted:
        return {}
    held = {
        (chunk_id, tuple(key))
        for chunk_id, *key in db.query(
            DocumentChunk.id,
            DocumentChunk.document_id,
            text_sha256(Documents.content),
            text_sha256(DocumentChunk.content),
        )
        .join(Documents, Documents.id == DocumentChunk.document_id)
        .filter(
            DocumentChunk.company_id == company_id,
            Documents.company_id == company_id,
            Documents.retired_at.is_(None),
            DocumentChunk.document_id.in_({key[0] for key in wanted.values()}),
            text_sha256(DocumentChunk.content).in_({key[2] for key in wanted.values()}),
        )
    }
    texts = {key for _, key in held if key[1]}
    return {
        chunk_id: key[0]
        for chunk_id, key in wanted.items()
        if key in texts or (chunk_id, key) in held
    }
