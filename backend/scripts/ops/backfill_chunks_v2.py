"""Give documents indexed before passage_v2 its chunks and their parents (RAG R9).

Reads only the stored text and adds only rows: no document and no older chunk
changes, so citations stand.  Each document is one commit, and one that has the
chunks is skipped, so it is safe to stop and to run again.

Run where the worker runs; docs/operations/rag_passage_v2_switch.md has the steps:
    python -m scripts.ops.backfill_chunks_v2 --dry-run
    python -m scripts.ops.backfill_chunks_v2

Exit code 0: retrieval may be switched to passage_v2.  1: a document would drop out
of search, or RAG_INDEX_PASSAGE_V2 is off.  2: refused, nothing was done.
"""

from __future__ import annotations

import argparse
import sys
from bisect import bisect_right
from collections import Counter
from collections.abc import Sequence
from itertools import groupby
from operator import itemgetter

from app.core.exceptions import DocumentTooLargeError, EmptyDocumentError
from app.core.settings import get_settings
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
from app.modules.knowledge.rag.embeddings_local import LocalEmbeddingProvider
from app.modules.organizations.models import Company
from app.utils.document_chunk import (
    PARAGRAPH_CHUNK_STRATEGY,
    PASSAGE_V2_CHUNK_STRATEGY,
    SECTION_CHUNK_STRATEGY,
    ChunkText,
    page_paragraph_groups,
    paragraph_groups,
)
from sqlalchemy import or_, select

NO_TEXT = "没有存正文，这个脚本补不了"
TOO_LARGE = "超过新分块的总量上限，会被拒绝"
CHANGED = "处理期间被修改或删除，再跑一次"


def _chunks_of(*strategy: str):
    """Whether a document has chunks, of the strategy if one is named."""
    held = select(DocumentChunk.id).where(DocumentChunk.document_id == Documents.id)
    if strategy:
        held = held.where(DocumentChunk.chunk_strategy.in_(strategy))
    return held.exists()


def paged_groups(
    content: str, indexed: Sequence[tuple[str, int | None]]
) -> list[ChunkText]:
    """The stored text in groups, with the pages of its paragraph_v1 rows.

    Found by their text: rows cut from one long paragraph share its number.  Rows
    that do not follow each other through the whole text give no page at all.
    """
    starts: list[int] = []
    end = 0
    for text, _ in indexed:
        start = content.find(text, end)
        if start < 0 or content[end:start].strip():
            return paragraph_groups(content)
        starts.append(start)
        end = start + len(text)
    if content[end:].strip():
        return paragraph_groups(content)
    paragraphs: list[tuple[int | None, str]] = []
    offset = 0
    for raw in content.split("\n\n"):
        if paragraph := raw.strip():
            row = bisect_right(starts, offset + raw.index(paragraph)) - 1
            paragraphs.append((indexed[row][1], paragraph))
        offset += len(raw) + 2
    return page_paragraph_groups(
        (page, "\n\n".join(paragraph for _, paragraph in run))
        for page, run in groupby(paragraphs, key=itemgetter(0))
    )


def backfill_document(
    db, company_id: int, document_id: int, embedder, *, dry_run: bool
) -> Counter[str] | str:
    """The chunks added (or to add) by strategy, or why there are none."""
    document = db.execute(
        select(
            Documents.name, Documents.file_type, Documents.content, Documents.updated_at
        ).where(Documents.id == document_id)
    ).one_or_none()
    if document is None:
        return CHANGED
    if not document.content:
        return NO_TEXT
    indexed = [
        (text, page)
        for text, page in db.execute(
            select(DocumentChunk.content, DocumentChunk.page_number)
            .where(
                DocumentChunk.document_id == document_id,
                DocumentChunk.chunk_strategy == PARAGRAPH_CHUNK_STRATEGY,
            )
            .order_by(DocumentChunk.chunk_index)
        )
    ]
    try:
        _, by_strategy = build_chunks(
            paged_groups(document.content, indexed),
            document_name=title_from_name(document.name, document.file_type),
            file_type=document.file_type,
            count=embedder.count_tokens,
        )
    except EmptyDocumentError:
        return NO_TEXT
    except DocumentTooLargeError:
        return TOO_LARGE
    added = {
        strategy: by_strategy[strategy]
        for strategy in (PASSAGE_V2_CHUNK_STRATEGY, SECTION_CHUNK_STRATEGY)
    }
    counts = Counter({strategy: len(chunks) for strategy, chunks in added.items()})
    if dry_run:
        return counts
    rows = chunk_rows(added, count=embedder.count_tokens)
    embed_rows(rows, embedder.embed_batch)
    # An edit, a reindex or a second backfill may have come first; the lock keeps
    # them out until the commit.
    unchanged = db.scalar(
        select(Documents.id)
        .where(
            Documents.id == document_id,
            Documents.status == "completed",
            Documents.updated_at == document.updated_at,
        )
        .with_for_update()
    )
    if unchanged is None or db.scalar(
        select(_chunks_of(PASSAGE_V2_CHUNK_STRATEGY)).where(Documents.id == document_id)
    ):
        db.rollback()
        return CHANGED
    for row in rows:
        add_chunk(db=db, document_id=document_id, company_id=company_id, **row)
    db.commit()
    return counts


def backfill_company(db, company_id: int, embedder, *, dry_run: bool = False) -> int:
    """Backfill one company; how many of its documents a switch would lose."""
    set_tenant_scope(db, company_id)
    reasons: dict[int, str] = {}
    total: Counter[str] = Counter()
    document_ids = db.scalars(
        select(Documents.id)
        .where(
            Documents.company_id == company_id,
            Documents.status == "completed",
            ~_chunks_of(PASSAGE_V2_CHUNK_STRATEGY),
        )
        .order_by(Documents.id)
    ).all()
    for document_id in document_ids:
        result = backfill_document(
            db, company_id, document_id, embedder, dry_run=dry_run
        )
        if isinstance(result, str):
            reasons[document_id] = result
        else:
            total += result
    print(
        f"公司 {company_id}：缺新分块 {len(document_ids)} 篇，"
        f"{'可补' if dry_run else '已补'} {len(document_ids) - len(reasons)} 篇，"
        f"子块 {total[PASSAGE_V2_CHUNK_STRATEGY]} 个，"
        f"父块 {total[SECTION_CHUNK_STRATEGY]} 个"
    )

    # Asked again rather than counted above: others write documents meanwhile.
    lost = 0
    for document_id, status, retired_at, searched in db.execute(
        select(
            Documents.id,
            Documents.status,
            Documents.retired_at,
            _chunks_of(),
        )
        .where(
            Documents.company_id == company_id,
            or_(
                ~_chunks_of(PASSAGE_V2_CHUNK_STRATEGY),
                Documents.status != "completed",
            ),
            # A failed document is in no search today either.
            Documents.status != "failed",
        )
        .order_by(Documents.id)
    ).all():
        reason = reasons.get(document_id, "还没补")
        if status != "completed":
            reason = "正在入库，等它完成"
        elif dry_run and document_id not in reasons:
            lost += retired_at is None
            continue  # a real run adds its chunks; only the problems are listed
        if retired_at is not None:
            note = "已停用，不挡切换；以后恢复它要先补新分块"
        elif reason == NO_TEXT and not searched:
            note = "本来就没有分块，不挡切换"
        else:
            note = "切换后会搜不到"
            lost += 1
        print(f"  文档 {document_id}：{reason}（{note}）")
    return lost


def print_damaged(db, company_id: int) -> None:
    """Documents that may hold a table flattened into one line before RAG R1.

    A row with many empty cells looks the same, so these are only suspects.
    """
    set_tenant_scope(db, company_id)
    for document_id in db.scalars(
        select(Documents.id)
        .where(Documents.company_id == company_id, Documents.content.contains("| |"))
        .order_by(Documents.id)
    ).all():
        content, file_path = db.execute(
            select(Documents.content, Documents.file_path).where(
                Documents.id == document_id
            )
        ).one()
        if any(line.count("| |") >= 3 for line in content.split("\n")):
            source = "有原文件，可单篇重建" if file_path else "没有原文件，要重新贴入"
            print(f"  文档 {document_id}：表格可能被压成一行（{source}）")


def run(db, embedder, *, dry_run: bool) -> int:
    lost = 0
    for company_id in db.scalars(select(Company.id).order_by(Company.id)).all():
        lost += backfill_company(db, company_id, embedder, dry_run=dry_run)
        if dry_run:
            print_damaged(db, company_id)
    if lost:
        print(f"不能切换：{lost} 篇文档还没有新分块，切换后会搜不到")
        return 1
    if not get_settings().rag_index_passage_v2:
        print("不能切换：RAG_INDEX_PASSAGE_V2 还没打开，新入库的文档不会有新分块")
        return 1
    print("可以切换：没有文档会因为缺新分块而搜不到")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument(
        "--dry-run", action="store_true", help="only report; nothing is written"
    )
    dry_run = parser.parse_args().dry_run
    if not dry_run and not get_settings().rag_index_passage_v2:
        # An edit or a reindex would take the new chunks away again.
        print("没有执行：先打开 RAG_INDEX_PASSAGE_V2 并重建容器，再回填")
        return 2
    with SessionLocal() as db:
        return run(db, LocalEmbeddingProvider(), dry_run=dry_run)


if __name__ == "__main__":
    sys.exit(main())
