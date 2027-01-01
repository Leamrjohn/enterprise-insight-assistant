import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from importlib.metadata import version
from itertools import groupby
from pathlib import Path
from typing import Any, BinaryIO

from app.core.exceptions import (
    DocumentTooLargeError,
    DuplicateDocumentError,
    EmptyDocumentError,
)
from app.core.settings import Settings
from app.core.text import strip_invisible_chars
from app.modules.documents.chunk_repository import add_chunk
from app.modules.documents.chunk_schemas import ChunkMeta
from app.modules.documents.chunks import DocumentChunk
from app.modules.documents.models import Documents
from app.modules.documents.repository import (
    add_uploaded_document,
    get_document_by_sha256,
)
from app.modules.documents.schemas import ParseReport
from app.modules.documents.search_tokens import index_tokenizer
from app.modules.documents.storage import save_document_file
from app.modules.knowledge.rag.embeddings_local import LocalEmbeddingProvider
from app.utils.document_blocks import (
    Block,
    parse_markdown,
    parse_plain_text,
    render_blocks,
)
from app.utils.document_chunk import (
    PARAGRAPH_CHUNK_STRATEGY,
    PASSAGE_CHUNK_STRATEGY,
    PASSAGE_V2_CHUNK_STRATEGY,
    SECTION_CHUNK_STRATEGY,
    SLIDING_WINDOW_CHUNK_STRATEGY,
    ChunkText,
    chunk_blocks,
    chunk_text_for_strategy,
    chunk_text_with_passages,
    file_paragraph_groups,
    page_paragraph_groups,
    paragraph_groups,
    passage_char_limit,
    split_paragraph_groups,
    split_paragraphs,
)
from app.utils.docx_blocks import DOCX_EXTENSION
from app.utils.html_blocks import HTML_EXTENSIONS
from app.utils.image_ocr import TesseractImageOcr
from app.utils.pdf_blocks import parse_pdf
from app.utils.pdf_ocr import PdfOcr
from app.utils.pdf_render import PopplerPdfPageRenderer
from app.utils.pdf_text import PdfTextError, extract_pdf_pages, is_pdf_file_header
from sqlalchemy import exists, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

# Measured in RAG R8.  128 tokens is all the embedding model reads.  Once such
# chunks are stored, new values need a new strategy name.
PASSAGE_V2_MAX_TOKENS = 128
SECTION_MAX_CHARS = 600
PASSAGE_V2_OVERLAP_SENTENCES = 0
_BLOCK_STRATEGIES = (PASSAGE_V2_CHUNK_STRATEGY, SECTION_CHUNK_STRATEGY)
# What the documents page shows for a PDF of pictures only.
_SCAN_MESSAGES = {
    "pdf_no_text": "PDF 里没有可读取的文字，可能整份都是扫描图片。",
    "pdf_ocr_no_text": (
        "扫描识别后没有可用文字，图片可能是空白的或不够清楚。"
        "请换一份更清楚的扫描件重新导入。"
    ),
    "pdf_ocr_incomplete": "扫描识别没有完成，文字没有收录。请稍后重建索引再试。",
}
_KEPT_MESSAGE = "重建时扫描识别没有完成，仍在用原来的内容，请稍后再试。"


def upload_document_service(
    db: Session,
    *,
    uploaded_by_user_id: int,
    company_id: int | None,
    file_stream: BinaryIO,
    original_name: str | None,
    settings: Settings,
) -> Documents:
    stored_file = save_document_file(
        file_stream=file_stream, original_name=original_name, settings=settings
    )
    try:
        existing_document = get_document_by_sha256(
            db, stored_file.sha256, company_id=company_id
        )
        if existing_document is not None:
            raise DuplicateDocumentError(
                f"Document with SHA256 {stored_file.sha256} already exists."
            )

        record = add_uploaded_document(
            db=db,
            uploaded_by_user_id=uploaded_by_user_id,
            company_id=company_id,
            name=stored_file.original_name,
            file_path=stored_file.relative_path,
            sha256=stored_file.sha256,
            file_size=stored_file.size_bytes,
            file_type=stored_file.extension,
        )
        db.commit()
        db.refresh(record)
        return record
    except IntegrityError as exc:
        db.rollback()
        stored_file.absolute_path.unlink(missing_ok=True)
        raise DuplicateDocumentError(
            f"Document with SHA256 {stored_file.sha256} already exists."
        ) from exc
    except Exception:
        db.rollback()
        stored_file.absolute_path.unlink(missing_ok=True)
        raise


def title_from_name(name: str, file_type: str | None) -> str:
    """The document's name as a one-line title, without its file extension."""
    name = " ".join(strip_invisible_chars(name).split())
    extension = file_type or ""
    if extension and name.lower().endswith(extension.lower()):
        name = name[: -len(extension)].strip()
    return name


def passage_records(
    content: str,
    fallback: list[ChunkText],
    *,
    document_name: str = "",
    pages: Sequence[int | None] | None = None,
) -> list[ChunkText]:
    """Passages for one document; never empty when the document has text.

    Text made only of headings or quotes has no passages, and retrieval refuses a
    document missing a strategy, so such a document indexes its fallback chunks.
    """
    return (
        chunk_text_with_passages(content, document_name=document_name, pages=pages)
        or fallback
    )


@dataclass(frozen=True)
class DocumentText:
    """A document as read: its paragraph groups and, for a PDF, how it was read."""

    groups: Sequence[ChunkText | str]
    # Only a PDF read by pdf_blocks has them; build_chunks parses the rest.
    blocks: Sequence[Block] | None = None
    parse_report: ParseReport | None = None


def _single_page(block: Block) -> int | None:
    """None for a table over several pages: older chunks cannot say which row is where."""
    return block.page if len({block.page, *block.row_pages}) == 1 else None


def _pdf_ocr(settings: Settings) -> PdfOcr:
    return PdfOcr(
        renderer=PopplerPdfPageRenderer(
            timeout_seconds=settings.input_artifact_pdf_render_timeout_seconds,
            max_side_pixels=settings.input_artifact_pdf_render_max_side_pixels,
        ),
        engine=TesseractImageOcr(
            languages=settings.input_artifact_ocr_languages,
            timeout_seconds=settings.input_artifact_ocr_timeout_seconds,
        ),
        max_pages=settings.input_artifact_pdf_max_ocr_pages,
        minimum_confidence=settings.input_artifact_ocr_minimum_confidence,
    )


def read_document_file(
    file_path: Path, *, document_name: str, as_blocks: bool, ocr: PdfOcr | None = None
) -> DocumentText:
    """Read an imported file; ``as_blocks`` finds a PDF's headings and tables.

    ``ocr`` then also reads its pages that are pictures.

    When that fails, or gives more than may be indexed, the PDF is read page by page
    as without ``as_blocks``.  That is the text an import was checked on, so what is
    refused here (encrypted, too many pages) was refused there.
    """
    if file_path.suffix.lower() != ".pdf" or not is_pdf_file_header(file_path):
        return DocumentText(file_paragraph_groups(file_path))
    warnings: list[str] = []
    if as_blocks:
        try:
            blocks, report = parse_pdf(file_path, ocr=ocr)
            groups = page_paragraph_groups(
                (page, render_blocks(list(run)))
                for page, run in groupby(blocks, key=_single_page)
            )
            check_passages(
                groups, document_name=document_name, with_blocks=True, blocks=blocks
            )
            return DocumentText(groups, blocks, ParseReport.model_validate(report))
        except PdfTextError as exc:
            # Page numbers may be all the text there is: no document to fall back to.
            if exc.reason.startswith("pdf_ocr_"):
                raise
            warnings.append(exc.reason)
        except DocumentTooLargeError:
            warnings.append("document_too_large")
        logger.warning("PDF layout not used (%s); using plain text", warnings[0])
    pages = extract_pdf_pages(file_path)
    return DocumentText(
        file_paragraph_groups(file_path, pdf_pages=pages),
        parse_report=ParseReport(
            parser="pypdf_fallback" if as_blocks else "pypdf",
            parser_version=version("pypdf"),
            pages=len(pages),
            empty_pages=[n for n, text in enumerate(pages, start=1) if not text],
            warnings=warnings,
        ),
    )


def _parsed_blocks(groups: Sequence[ChunkText], file_type: str | None) -> list[Block]:
    """The blocks of the cleaned text, with the pages of its groups."""
    # As the parsers do, so that both count the same paragraphs.
    texts = [g.content.replace("\r\n", "\n").replace("\r", "\n") for g in groups]
    pages = [
        group.page_number
        for group, text in zip(groups, texts)
        for _ in split_paragraphs(text)
    ]
    # The stored text of a web page or a Word file is Markdown too.
    markdown_types = (".md", ".markdown", *HTML_EXTENSIONS, DOCX_EXTENSION)
    is_markdown = (file_type or "").lower() in markdown_types
    parse = parse_markdown if is_markdown else parse_plain_text
    return [
        replace(block, page=pages[block.paragraph - 1])
        for block in parse("\n\n".join(texts))
    ]


def _cleaned_text(
    raw_groups: Sequence[ChunkText | str],
) -> tuple[list[ChunkText], str, list[int | None]]:
    """The cleaned groups, their full text, and the page of each paragraph in it."""
    cleaned_groups: list[ChunkText] = []
    for index, record in enumerate(raw_groups):
        is_chunk = isinstance(record, ChunkText)
        raw = record.content if is_chunk else record
        cleaned = strip_invisible_chars(raw).strip()
        if not cleaned:
            continue
        cleaned_groups.append(
            ChunkText(
                content=cleaned,
                paragraph_start=record.paragraph_start if is_chunk else index + 1,
                paragraph_end=record.paragraph_end if is_chunk else index + 1,
                page_number=record.page_number if is_chunk else None,
            )
        )
    if not cleaned_groups:
        raise EmptyDocumentError("Document has no extractable text")
    full_text = "\n\n".join(group.content for group in cleaned_groups)
    # Counted on the cleaned text: cleaning can add or drop paragraphs.
    pages = [
        group.page_number
        for group in cleaned_groups
        for _ in split_paragraphs(group.content)
    ]
    return cleaned_groups, full_text, pages


def _chunk_blocks(
    blocks: Sequence[Block],
    *,
    document_name: str,
    count: Callable[[str], int],
    char_limit: int | None = None,
) -> tuple[list[ChunkText], list[ChunkText]]:
    return chunk_blocks(
        blocks,
        document_name=document_name,
        max_tokens=PASSAGE_V2_MAX_TOKENS,
        count=count,
        parent_chars=SECTION_MAX_CHARS,
        overlap_sentences=PASSAGE_V2_OVERLAP_SENTENCES,
        char_limit=char_limit,
    )


def _check_blocks(blocks: Sequence[Block], full_text: str, document_name: str) -> None:
    """Refuse a text whose passage_v2 or section_v1 chunks pass the passage limits.

    Counts a character as a token: the API checks an edit without the embedding
    model, and what it accepts must not be refused when it is indexed.
    """
    _chunk_blocks(
        blocks,
        document_name=document_name,
        count=len,
        char_limit=passage_char_limit(len(full_text)),
    )


def check_passages(
    raw_groups: Sequence[ChunkText],
    *,
    document_name: str,
    file_type: str | None = None,
    with_blocks: bool = False,
    blocks: Sequence[Block] | None = None,
) -> None:
    """Raise what build_chunks would for a text it refuses, before data changes.

    ``with_blocks`` checks passage_v2 and section_v1 too, as when it has ``count``.
    """
    cleaned_groups, full_text, pages = _cleaned_text(raw_groups)
    chunk_text_with_passages(full_text, document_name=document_name, pages=pages)
    if with_blocks:
        if blocks is None:
            blocks = _parsed_blocks(cleaned_groups, file_type)
        _check_blocks(blocks, full_text, document_name)


def read_document_groups(document: Documents, settings: Settings) -> list[ChunkText]:
    """What indexing reads of a document: its file, or else its stored text."""
    if document.file_path is not None:
        return file_paragraph_groups(settings.storage_dir / document.file_path)
    if document.content:
        return paragraph_groups(document.content)
    raise ValueError("Document has neither a file nor text content")


def build_chunks(
    raw_groups: Sequence[ChunkText | str],
    *,
    document_name: str,
    file_type: str | None = None,
    count: Callable[[str], int] | None = None,
    blocks: Sequence[Block] | None = None,
) -> tuple[str, dict[str, list[ChunkText]]]:
    """Cleaned full text and every strategy's chunks for one document.

    Shared by ingestion, the backfill and the retrieval evaluation, so that all
    of them index the same chunks.  ``count``, the embedding model's own token
    count, adds passage_v2 and section_v1.  ``blocks`` are those the groups were
    rendered from, if the file was read as blocks.
    """
    cleaned_groups, full_text, pages = _cleaned_text(raw_groups)
    chunk_records = split_paragraph_groups(cleaned_groups)
    by_strategy = {
        PARAGRAPH_CHUNK_STRATEGY: chunk_records,
        PASSAGE_CHUNK_STRATEGY: passage_records(
            full_text,
            chunk_records,
            document_name=document_name,
            pages=pages,
        ),
        # Its windows overlap across pages, so they carry no page number.
        SLIDING_WINDOW_CHUNK_STRATEGY: chunk_text_for_strategy(
            full_text, SLIDING_WINDOW_CHUNK_STRATEGY
        ),
    }
    if count is not None:
        if blocks is None:
            blocks = _parsed_blocks(cleaned_groups, file_type)
        _check_blocks(blocks, full_text, document_name)
        children, parents = _chunk_blocks(
            blocks, document_name=document_name, count=count
        )
        # Text made only of rules (---) has no blocks; see passage_records.
        by_strategy[PASSAGE_V2_CHUNK_STRATEGY] = children or chunk_records
        by_strategy[SECTION_CHUNK_STRATEGY] = parents
    return full_text, by_strategy


def chunk_rows(
    by_strategy: Mapping[str, Sequence[ChunkText]],
    *,
    count: Callable[[str], int] | None = None,
    ocr_pages: Sequence[int] = (),
) -> list[dict[str, Any]]:
    """The add_chunk arguments of every chunk, before embed_rows.

    Chunks of ``ocr_pages`` say so whichever strategy retrieval uses.
    """
    return [
        {
            "chunk_strategy": strategy,
            "chunk_index": index,
            "content": record.content,
            "token_count": (
                count(record.content)
                if count and strategy in _BLOCK_STRATEGIES
                else len(record.content.split())
            ),
            "embedding": None,
            "page_number": record.page_number,
            "paragraph_start": record.paragraph_start,
            "paragraph_end": record.paragraph_end,
            "meta": (
                ChunkMeta.model_validate(record)
                if strategy in _BLOCK_STRATEGIES
                else ChunkMeta(ocr=True)
                if record.page_number in ocr_pages
                else None
            ),
            "keyword_tokenizer": index_tokenizer(strategy),
        }
        for strategy, records in by_strategy.items()
        for index, record in enumerate(records)
    ]


def embed_rows(
    rows: Sequence[dict[str, Any]],
    embed_batch: Callable[[list[str]], list[list[float]]],
) -> None:
    """Embed every row but the parents, which no search may find."""
    searched = [row for row in rows if row["chunk_strategy"] != SECTION_CHUNK_STRATEGY]
    embeddings = embed_batch([row["content"] for row in searched])
    if len(embeddings) != len(searched):
        raise RuntimeError("Embedding count does not match document chunk count")
    for row, embedding in zip(searched, embeddings):
        row["embedding"] = embedding


def process_document_chunks(
    db: Session,
    document: Documents,
    settings: Settings,
    claimed_version: datetime | None = None,
) -> Documents:

    document_id = document.id
    if document.company_id is None:
        raise ValueError("Document company scope is missing")

    if claimed_version is None:
        # A direct caller that did not claim the row itself.
        document.status = "processing"
        document.error_message = None
        db.commit()
        db.refresh(document)
        claimed_version = document.updated_at
    # W0-12: an edit bumps updated_at; the result is written only if the row
    # is still the version this run read.
    try:
        title = title_from_name(document.name, document.file_type)
        if document.file_path is not None:
            # The same switch as passage_v2: a PDF's stored text changes only with it.
            source = read_document_file(
                settings.storage_dir / document.file_path,
                document_name=title,
                as_blocks=settings.rag_index_passage_v2,
                ocr=_pdf_ocr(settings),
            )
            report = source.parse_report
            if _recognized_pages(document) - set(report.ocr_pages if report else ()):
                raise PdfTextError("pdf_ocr_incomplete")
        else:
            source = DocumentText(read_document_groups(document, settings))
        count = (
            LocalEmbeddingProvider().count_tokens
            if settings.rag_index_passage_v2
            else None
        )
        full_text, chunk_records_by_strategy = build_chunks(
            source.groups,
            document_name=title,
            file_type=document.file_type,
            count=count,
            blocks=source.blocks,
        )
        rows = chunk_rows(
            chunk_records_by_strategy,
            count=count,
            ocr_pages=source.parse_report.ocr_pages if source.parse_report else (),
        )
        embed_rows(rows, LocalEmbeddingProvider().embed_batch)
        if not _still_this_version(db, document_id, claimed_version):
            db.rollback()
            logger.info(
                "Document %s changed while processing; result dropped", document_id
            )
            return document
        db.query(DocumentChunk).filter(DocumentChunk.document_id == document_id).delete(
            synchronize_session=False
        )
        for row in rows:
            add_chunk(
                db=db, document_id=document_id, company_id=document.company_id, **row
            )
        document.status = "completed"
        document.content = full_text
        document.parse_report = (
            source.parse_report.model_dump() if source.parse_report else None
        )
        db.commit()
        db.refresh(document)
        return document
    except Exception as exc:
        db.rollback()
        # An edited document is pending its own run; this failure is not its.
        if _still_this_version(db, document_id, claimed_version):
            failed_document = db.get(Documents, document_id)
            assert failed_document is not None
            if _keeps_index(db, failed_document, exc):
                failed_document.status = "completed"
                failed_document.error_message = _KEPT_MESSAGE
                db.commit()
                logger.warning("Document %s keeps its index: %s", document_id, exc)
                return failed_document
            failed_document.status = "failed"
            failed_document.error_message = _SCAN_MESSAGES.get(str(exc), str(exc))
        db.commit()
        raise


def _recognized_pages(document: Documents) -> set[int]:
    """The scanned pages its index holds."""
    return set((document.parse_report or {}).get("ocr_pages", ()))


def _keeps_index(db: Session, document: Documents, error: Exception) -> bool:
    """Whether the chunks of an earlier run outlive this one.

    An imported file never changes, so they still say what it says; that a scan
    could not be read this time is no reason to lose them.
    """
    is_scan_failure = isinstance(error, PdfTextError) and (
        error.reason.startswith("pdf_ocr_") or bool(_recognized_pages(document))
    )
    return is_scan_failure and bool(
        db.scalar(select(exists().where(DocumentChunk.document_id == document.id)))
    )


def _still_this_version(
    db: Session, document_id: int, claimed_version: datetime
) -> bool:
    """Lock the row until commit and check nobody edited it since the claim."""
    row = db.execute(
        select(Documents.status, Documents.updated_at)
        .where(Documents.id == document_id)
        .with_for_update()
    ).one_or_none()
    return (
        row is not None
        and row.status == "processing"
        and row.updated_at == claimed_version
    )
