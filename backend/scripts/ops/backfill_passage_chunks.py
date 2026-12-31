"""Add passage chunks to documents ingested before they existed.

Only adds rows, and skips documents that already have passages, so it is safe to
run again.  Other chunks stay as they are: published reports cite them by id.

Run:
    python -m scripts.ops.backfill_passage_chunks
"""

from __future__ import annotations

from app.core.exceptions import DocumentTooLargeError, EmptyDocumentError
from app.db.session import SessionLocal, set_tenant_scope
from app.main import app  # noqa: F401 - registers every model for the mapper
from app.modules.documents.chunk_repository import add_chunk
from app.modules.documents.chunks import DocumentChunk
from app.modules.documents.ingestion import (
    build_chunks,
    chunk_rows,
    embed_rows,
    title_from_name,
)
from app.modules.documents.models import Documents
from app.modules.knowledge.rag.embeddings import EmbeddingProvider
from app.modules.knowledge.rag.embeddings_local import LocalEmbeddingProvider
from app.modules.organizations.models import Company
from app.utils.document_chunk import PASSAGE_CHUNK_STRATEGY, paragraph_groups
from sqlalchemy import select


def backfill_company(db, company_id: int, embedder: EmbeddingProvider) -> int:
    """Commit one document at a time; a rerun picks up where a failure stopped."""
    set_tenant_scope(db, company_id)
    has_passages = (
        select(DocumentChunk.id)
        .where(
            DocumentChunk.document_id == Documents.id,
            DocumentChunk.chunk_strategy == PASSAGE_CHUNK_STRATEGY,
        )
        .exists()
    )
    rows = db.execute(
        select(Documents.id, Documents.name, Documents.file_type, Documents.content)
        .where(
            Documents.company_id == company_id,
            Documents.status == "completed",
            Documents.content.is_not(None),
            ~has_passages,
        )
        .order_by(Documents.id)
    ).all()
    for document_id, name, file_type, content in rows:
        try:
            _, by_strategy = build_chunks(
                paragraph_groups(content),
                document_name=title_from_name(name, file_type),
                file_type=file_type,
            )
        except EmptyDocumentError:
            continue  # nothing to index; it must not stop the others
        except DocumentTooLargeError as error:
            print(f"document {document_id} skipped, left as it was: {error}")
            continue
        passages = chunk_rows(
            {PASSAGE_CHUNK_STRATEGY: by_strategy[PASSAGE_CHUNK_STRATEGY]}
        )
        embed_rows(passages, embedder.embed_batch)
        for passage in passages:
            add_chunk(db=db, document_id=document_id, company_id=company_id, **passage)
        db.commit()
        set_tenant_scope(db, company_id)
    return len(rows)


def main() -> None:
    embedder = LocalEmbeddingProvider()
    with SessionLocal() as db:
        company_ids = db.execute(select(Company.id)).scalars().all()
        total = sum(backfill_company(db, id_, embedder) for id_ in company_ids)
    print(f"backfilled {total} documents across {len(company_ids)} companies")


if __name__ == "__main__":
    main()
