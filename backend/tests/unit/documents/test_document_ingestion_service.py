from pathlib import Path

import app.modules.documents.ingestion as document_ingestion_service
import pytest
from app.core.settings import get_settings
from app.db.session import set_tenant_scope
from app.modules.documents.chunks import DocumentChunk
from app.modules.documents.ingestion import passage_records, process_document_chunks
from app.modules.documents.models import Documents
from app.modules.documents.search_tokens import jieba_tokens
from app.modules.documents.vector_repository import search_keyword_chunks
from app.modules.identity.models import User
from app.modules.organizations.models import Company, CompanyMember
from app.utils.document_chunk import (
    PARAGRAPH_CHUNK_STRATEGY,
    PASSAGE_CHUNK_STRATEGY,
    PASSAGE_V2_CHUNK_STRATEGY,
    SECTION_CHUNK_STRATEGY,
    SLIDING_WINDOW_CHUNK_STRATEGY,
    ChunkText,
)
from pypdf import PdfWriter
from scripts.evaluation import run_retrieval_evaluation
from scripts.ops.backfill_passage_chunks import backfill_company
from sqlalchemy.orm import Session
from tests.unit.input_artifacts.test_parser import _write_text_pdf


def _create_pending_document(db: Session, user: User, suffix: str) -> Documents:
    company = Company(name=f"ingestion-company-{suffix}")
    db.add(company)
    db.flush()
    db.add(
        CompanyMember(
            user_id=user.id,
            company_id=company.id,
            role="owner",
            status="approved",
        )
    )
    db.flush()
    set_tenant_scope(db, company.id)
    document = Documents(
        uploaded_by_user_id=user.id,
        company_id=company.id,
        name=f"report-{suffix}.txt",
        content=None,
        source="upload",
        file_path=f"uploads/report-{suffix}.txt",
        file_type=".txt",
        file_size=20,
        sha256=f"sha-{suffix}",
        status="pending",
    )
    db.add(document)
    db.flush()
    return document


def _write_pages(path, pages: list[str | None]) -> None:
    """A real PDF with one page per item; None is a page without text."""
    writer = PdfWriter()
    for text in pages:
        if text is None:
            writer.add_blank_page(width=612, height=792)
            continue
        one_page = path.with_suffix(".page")
        _write_text_pdf(one_page, text)
        writer.append(one_page)
    with path.open("wb") as target:
        writer.write(target)


def test_process_document_chunks_saves_embeddings_for_every_chunk_strategy(
    db_session: Session,
    test_user: User,
    monkeypatch,
) -> None:
    document = _create_pending_document(db_session, test_user, "success")
    chunk_texts = ["first chunk", "second chunk"]
    indexed_texts = [
        *chunk_texts,
        "report-success\nfirst chunk\nsecond chunk",
        "first chunk\n\nsecond chunk",
    ]
    embeddings = [[0.1] * 384, [0.2] * 384, [0.3] * 384, [0.6] * 384]

    class FakeEmbeddingProvider:
        def embed_batch(self, texts: list[str]) -> list[list[float]]:
            assert texts == indexed_texts
            return embeddings

    monkeypatch.setattr(
        document_ingestion_service, "file_paragraph_groups", lambda _, **__: chunk_texts
    )
    monkeypatch.setattr(
        document_ingestion_service,
        "LocalEmbeddingProvider",
        FakeEmbeddingProvider,
    )

    result = process_document_chunks(
        db=db_session,
        document=document,
        settings=get_settings(),
    )

    chunks = (
        db_session.query(DocumentChunk)
        .filter(DocumentChunk.document_id == document.id)
        .order_by(DocumentChunk.chunk_strategy, DocumentChunk.chunk_index)
        .all()
    )

    assert result.status == "completed"
    assert result.content == "first chunk\n\nsecond chunk"
    assert [chunk.chunk_strategy for chunk in chunks] == [
        PARAGRAPH_CHUNK_STRATEGY,
        PARAGRAPH_CHUNK_STRATEGY,
        PASSAGE_CHUNK_STRATEGY,
        SLIDING_WINDOW_CHUNK_STRATEGY,
    ]
    assert [chunk.content for chunk in chunks] == indexed_texts
    assert [len(chunk.embedding) for chunk in chunks] == [384, 384, 384, 384]
    assert chunks[0].embedding[0] == pytest.approx(0.1)
    assert chunks[1].embedding[0] == pytest.approx(0.2)
    assert chunks[2].embedding[0] == pytest.approx(0.3)
    assert chunks[3].embedding[0] == pytest.approx(0.6)
    assert [(chunk.paragraph_start, chunk.paragraph_end) for chunk in chunks] == [
        (1, 1),
        (2, 2),
        (1, 2),
        (1, 2),
    ]


def test_later_pdf_pages_are_found_by_a_word_only_in_the_document_name(
    db_session: Session, test_user: User, tmp_path, monkeypatch
) -> None:
    document = _create_pending_document(db_session, test_user, "pdf")
    document.name = "差旅费报销管理办法.pdf"
    document.file_path = "policy.pdf"
    document.file_type = ".pdf"
    db_session.flush()
    _write_pages(tmp_path / "policy.pdf", ["Travel allowance", None, "Tier three 304"])

    class FakeEmbeddingProvider:
        def embed_batch(self, texts: list[str]) -> list[list[float]]:
            return [[0.1] * 384 for _ in texts]

    monkeypatch.setattr(
        document_ingestion_service, "LocalEmbeddingProvider", FakeEmbeddingProvider
    )
    process_document_chunks(
        db=db_session,
        document=document,
        settings=get_settings().model_copy(update={"storage_dir": tmp_path}),
    )

    rows = search_keyword_chunks(
        db_session,
        jieba_tokens("差旅"),
        [0.1] * 384,
        document.company_id,
        chunk_strategy=PASSAGE_CHUNK_STRATEGY,
    )

    assert sorted((row["page_number"], row["content"]) for row in rows) == [
        (1, "差旅费报销管理办法\nTravel allowance"),
        (3, "差旅费报销管理办法\nTier three 304"),
    ]


def test_pdf_page_number_reaches_rag_tool_and_report_citations(
    db_session: Session, test_user: User, tmp_path, monkeypatch
) -> None:
    from app.modules.analysis.agent_protocol import AgentInput
    from app.modules.analysis.tool_protocol import ToolInput
    from app.modules.knowledge import tool as rag_module
    from app.modules.knowledge.agent import KnowledgeAgent
    from app.modules.knowledge.schemas import RetrievalBrief
    from app.modules.reporting.composer import compose_report

    class FakeEmbedder:
        def embed(self, _text: str) -> list[float]:
            return [0.1] * 384

        def embed_batch(self, texts: list[str]) -> list[list[float]]:
            return [[0.1] * 384 for _ in texts]

    class FakeReranker:
        def score(self, _question: str, passages: list[str]) -> list[float]:
            return [0.9 if "304" in passage else 0.1 for passage in passages]

    def savepoint_session() -> Session:
        return Session(
            bind=db_session.connection(), join_transaction_mode="create_savepoint"
        )

    monkeypatch.setattr(
        document_ingestion_service, "LocalEmbeddingProvider", FakeEmbedder
    )
    monkeypatch.setattr(rag_module, "LocalEmbeddingProvider", FakeEmbedder)
    monkeypatch.setattr(rag_module, "SessionLocal", savepoint_session)

    document = _create_pending_document(db_session, test_user, "pdf-cite")
    document.name = "差旅费报销管理办法.pdf"
    document.file_path = "policy-cite.pdf"
    document.file_type = ".pdf"
    db_session.commit()
    _write_pages(
        tmp_path / "policy-cite.pdf", ["Travel allowance", None, "Tier three 304"]
    )
    process_document_chunks(
        db=db_session,
        document=document,
        settings=get_settings().model_copy(update={"storage_dir": tmp_path}),
    )

    found = rag_module.RAGTool(reranker=FakeReranker()).execute(
        ToolInput(
            parameters={
                "question": "差旅三类标准是多少",
                "company_id": document.company_id,
                "document_ids": [document.id],
            }
        )
    )
    assert found.success and found.data["status"] == "ready"
    evidences = found.data["evidences"]
    assert len(evidences) == 1
    assert evidences[0]["page_number"] == 3
    assert evidences[0]["source"]["page_number"] == 3
    assert evidences[0]["source"]["document_name"] == "差旅费报销管理办法.pdf"

    # Both the direct action-loop path (raw evidences) and KnowledgeAgent keep source.page_number.
    cited = (
        KnowledgeAgent(support_check=False)
        ._cited_output(
            input=AgentInput(question="差旅三类标准是多少", user_id=1, context={}),
            gateway=None,
            answer="三类标准为304。",
            cited_chunk_ids=[evidences[0]["chunk_id"]],
            evidences=evidences,
            validity_window=[],
            brief=RetrievalBrief(question="差旅三类标准是多少"),
            attempts={},
        )
        .evidence
    )
    for route, route_evidences in (("hybrid", evidences), ("knowledge_only", cited)):
        report = compose_report(
            route=route,
            data_result={
                "status": "ready" if route == "hybrid" else "not_run",
                "evidence": [{"purpose": "查询", "columns": ["c"], "rows": [[1]]}]
                if route == "hybrid"
                else [],
            },
            knowledge_result={
                "status": "ready",
                "answer": "三类标准为304。",
                "evidences": route_evidences,
            },
        )
        assert report.document_citations[0].source is not None
        assert report.document_citations[0].source.page_number == 3
        assert (
            report.document_citations[0].source.document_name
            == "差旅费报销管理办法.pdf"
        )


def test_passage_records_fall_back_when_a_document_has_only_a_heading() -> None:
    fallback = [ChunkText(content="# 只有标题", paragraph_start=1, paragraph_end=1)]

    assert passage_records("# 只有标题", fallback) == fallback
    assert passage_records("# 甲\n\n正文", fallback) != fallback


def test_process_document_chunks_marks_document_failed_when_embedding_fails(
    db_session: Session,
    test_user: User,
    monkeypatch,
) -> None:
    document = _create_pending_document(db_session, test_user, "failure")

    class FailingEmbeddingProvider:
        def embed_batch(self, texts: list[str]) -> list[list[float]]:
            raise RuntimeError("embedding service unavailable")

    monkeypatch.setattr(
        document_ingestion_service,
        "file_paragraph_groups",
        lambda _, **__: ["first chunk"],
    )
    monkeypatch.setattr(
        document_ingestion_service,
        "LocalEmbeddingProvider",
        FailingEmbeddingProvider,
    )

    with pytest.raises(RuntimeError, match="embedding service unavailable"):
        process_document_chunks(
            db=db_session,
            document=document,
            settings=get_settings(),
        )

    db_session.expire_all()
    stored_document = db_session.get(Documents, document.id)
    chunks = (
        db_session.query(DocumentChunk)
        .filter(DocumentChunk.document_id == document.id)
        .all()
    )

    assert stored_document is not None
    assert stored_document.status == "failed"
    assert stored_document.error_message == "embedding service unavailable"
    assert chunks == []


def test_process_manual_document_replaces_stale_chunks_atomically(
    db_session: Session,
    test_user: User,
    monkeypatch,
) -> None:
    company = Company(name="manual-ingestion-company")
    db_session.add(company)
    db_session.flush()
    db_session.add(
        CompanyMember(
            user_id=test_user.id,
            company_id=company.id,
            role="analyst",
            status="approved",
        )
    )
    db_session.flush()
    set_tenant_scope(db_session, company.id)
    document = Documents(
        uploaded_by_user_id=test_user.id,
        company_id=company.id,
        name="manual-note",
        content="new first paragraph\n\nnew second paragraph",
        source="manual",
        status="pending",
    )
    db_session.add(document)
    db_session.flush()
    db_session.add(
        DocumentChunk(
            document_id=document.id,
            company_id=company.id,
            chunk_index=0,
            content="stale content",
            token_count=2,
            embedding=[0.3] * 384,
        )
    )
    db_session.commit()

    class FakeEmbeddingProvider:
        def embed_batch(self, texts: list[str]) -> list[list[float]]:
            assert texts == [
                "new first paragraph\n\nnew second paragraph",
                "manual-note\nnew first paragraph\nnew second paragraph",
                "new first paragraph\n\nnew second paragraph",
            ]
            return [[0.4] * 384, [0.6] * 384, [0.5] * 384]

    monkeypatch.setattr(
        document_ingestion_service,
        "LocalEmbeddingProvider",
        FakeEmbeddingProvider,
    )

    result = process_document_chunks(
        db=db_session,
        document=document,
        settings=get_settings(),
    )
    chunks = (
        db_session.query(DocumentChunk)
        .filter(DocumentChunk.document_id == document.id)
        .order_by(DocumentChunk.chunk_strategy, DocumentChunk.chunk_index)
        .all()
    )

    assert result.status == "completed"
    assert [chunk.chunk_strategy for chunk in chunks] == [
        PARAGRAPH_CHUNK_STRATEGY,
        PASSAGE_CHUNK_STRATEGY,
        SLIDING_WINDOW_CHUNK_STRATEGY,
    ]
    assert [chunk.content for chunk in chunks] == [
        "new first paragraph\n\nnew second paragraph",
        "manual-note\nnew first paragraph\nnew second paragraph",
        "new first paragraph\n\nnew second paragraph",
    ]
    assert chunks[0].embedding[0] == pytest.approx(0.4)
    assert chunks[1].embedding[0] == pytest.approx(0.6)
    assert chunks[2].embedding[0] == pytest.approx(0.5)


class _FakeQuery:
    def filter(self, *_args, **_kwargs):
        return self

    def delete(self, **_kwargs):
        return 0


class _FakeSession:
    def __init__(self, doc: Documents) -> None:
        self.doc = doc
        self.added: list[dict] = []

    def commit(self) -> None:
        pass

    def refresh(self, _obj) -> None:
        pass

    def rollback(self) -> None:
        pass

    def get(self, _model, _doc_id: int) -> Documents:
        return self.doc

    def query(self, _model) -> _FakeQuery:
        return _FakeQuery()


def test_process_document_chunks_strips_invisible_chars_and_drops_empty_chunks(
    monkeypatch,
) -> None:
    from datetime import UTC, datetime

    now = datetime.now(UTC)
    document = Documents(
        id=1,
        uploaded_by_user_id=1,
        company_id=1,
        name="report.txt",
        content=None,
        source="upload",
        file_path="uploads/report.txt",
        status="processing",
        updated_at=now,
    )
    fake_db = _FakeSession(document)
    recorded_chunks: list[str] = []

    class FakeEmbeddingProvider:
        def embed_batch(self, texts: list[str]) -> list[list[float]]:
            return [[0.1] * 384 for _ in texts]

    monkeypatch.setattr(
        document_ingestion_service,
        "file_paragraph_groups",
        lambda _, **__: [
            ChunkText("\u200b\u3164\x00", 1, 1),
            ChunkText("2025年\u200b7月\x0b销售额", 2, 2),
        ],
    )
    monkeypatch.setattr(
        document_ingestion_service,
        "LocalEmbeddingProvider",
        FakeEmbeddingProvider,
    )
    monkeypatch.setattr(
        document_ingestion_service,
        "_still_this_version",
        lambda _db, _doc_id, _ver: True,
    )
    monkeypatch.setattr(
        document_ingestion_service,
        "add_chunk",
        lambda **kwargs: recorded_chunks.append(kwargs["content"]),
    )

    result = process_document_chunks(
        db=fake_db,  # type: ignore[arg-type]
        document=document,
        settings=get_settings(),
        claimed_version=now,
    )

    assert result.status == "completed"
    assert result.content == "2025年7月\n销售额"
    assert recorded_chunks == [
        "2025年7月\n销售额",
        # No file_type on this row, so the name is used as it stands.
        "report.txt\n2025年7月\n销售额",
        "2025年7月\n销售额",
    ]


def test_process_document_chunks_raises_empty_error_when_all_chunks_invisible(
    monkeypatch,
) -> None:
    from datetime import UTC, datetime

    from app.core.exceptions import EmptyDocumentError

    now = datetime.now(UTC)
    document = Documents(
        id=2,
        uploaded_by_user_id=1,
        company_id=1,
        name="blank.txt",
        content="\u200b\u3164\n\n\u2800\uffa0\x00",
        source="manual",
        status="processing",
        updated_at=now,
    )
    fake_db = _FakeSession(document)
    monkeypatch.setattr(
        document_ingestion_service,
        "_still_this_version",
        lambda _db, _doc_id, _ver: True,
    )

    with pytest.raises(EmptyDocumentError, match="no extractable text"):
        process_document_chunks(
            db=fake_db,  # type: ignore[arg-type]
            document=document,
            settings=get_settings(),
            claimed_version=now,
        )

    assert document.status == "failed"


def test_process_document_chunks_indexes_imported_pdf_file(
    tmp_path, monkeypatch
) -> None:
    from datetime import UTC, datetime

    uploads = tmp_path / "uploads"
    uploads.mkdir(parents=True)
    pdf_path = uploads / "policy.pdf"
    _write_pages(pdf_path, ["Travel allowance is 500", None, "Tier three hotel 304"])

    now = datetime.now(UTC)
    document = Documents(
        id=3,
        uploaded_by_user_id=1,
        company_id=1,
        name="Travel\u200b Policy.PDF",
        content=None,
        source="import",
        file_path="uploads/policy.pdf",
        file_type=".pdf",
        status="processing",
        updated_at=now,
    )
    fake_db = _FakeSession(document)
    recorded: list[tuple[str, str, int | None]] = []

    class FakeEmbeddingProvider:
        def embed_batch(self, texts: list[str]) -> list[list[float]]:
            return [[0.2] * 384 for _ in texts]

    monkeypatch.setattr(
        document_ingestion_service,
        "LocalEmbeddingProvider",
        FakeEmbeddingProvider,
    )
    monkeypatch.setattr(
        document_ingestion_service,
        "_still_this_version",
        lambda _db, _doc_id, _ver: True,
    )
    monkeypatch.setattr(
        document_ingestion_service,
        "add_chunk",
        lambda **kwargs: recorded.append(
            (kwargs["chunk_strategy"], kwargs["content"], kwargs["page_number"])
        ),
    )

    settings = get_settings().model_copy(update={"storage_dir": tmp_path})
    result = process_document_chunks(
        db=fake_db,  # type: ignore[arg-type]
        document=document,
        settings=settings,
        claimed_version=now,
    )

    assert result.status == "completed"
    full_text = "Travel allowance is 500\n\nTier three hotel 304"
    assert result.content == full_text
    assert recorded == [
        (PARAGRAPH_CHUNK_STRATEGY, "Travel allowance is 500", 1),
        (PARAGRAPH_CHUNK_STRATEGY, "Tier three hotel 304", 3),
        (PASSAGE_CHUNK_STRATEGY, "Travel Policy\nTravel allowance is 500", 1),
        (PASSAGE_CHUNK_STRATEGY, "Travel Policy\nTier three hotel 304", 3),
        (SLIDING_WINDOW_CHUNK_STRATEGY, full_text, None),
    ]


def test_pages_stay_right_when_cleaning_drops_a_paragraph(monkeypatch) -> None:
    from datetime import UTC, datetime

    now = datetime.now(UTC)
    document = Documents(
        id=4,
        uploaded_by_user_id=1,
        company_id=1,
        name="制度.pdf",
        file_path="uploads/a.pdf",
        file_type=".pdf",
        status="processing",
        updated_at=now,
    )
    recorded: list[tuple[str, int | None]] = []

    class FakeEmbeddingProvider:
        def embed_batch(self, texts: list[str]) -> list[list[float]]:
            return [[0.2] * 384 for _ in texts]

    monkeypatch.setattr(
        document_ingestion_service,
        "read_document_file",
        lambda _, **__: document_ingestion_service.DocumentText(
            [ChunkText("甲\n\n\u200b", 1, 2, 1), ChunkText("乙", 3, 3, 2)]
        ),
    )
    monkeypatch.setattr(
        document_ingestion_service, "LocalEmbeddingProvider", FakeEmbeddingProvider
    )
    monkeypatch.setattr(
        document_ingestion_service, "_still_this_version", lambda *_: True
    )
    monkeypatch.setattr(
        document_ingestion_service,
        "add_chunk",
        lambda **kwargs: (
            recorded.append((kwargs["content"], kwargs["page_number"]))
            if kwargs["chunk_strategy"] == PASSAGE_CHUNK_STRATEGY
            else None
        ),
    )

    process_document_chunks(
        db=_FakeSession(document),  # type: ignore[arg-type]
        document=document,
        settings=get_settings(),
        claimed_version=now,
    )

    assert recorded == [("制度\n甲", 1), ("制度\n乙", 2)]


def test_process_document_chunks_preserves_84_row_table_content_and_headers(
    tmp_path, monkeypatch
) -> None:
    from datetime import UTC, datetime

    header = "| 客户编号 | 客户名称 | 区域 | 销售额 | 回款额 | 状态 |"
    divider = "|---|---|---|---|---|---|"
    rows = [
        f"| CUST-{i:04d} | 客户{i:03d} | 华东 | {1000 + i} | {900 + i} | 正常 |"
        for i in range(1, 85)
    ]
    table_text = "\n".join([header, divider, *rows])
    original = f"# 客户明细表\n\n{table_text}"
    assert len(table_text.split()) > 512

    uploads = tmp_path / "uploads"
    uploads.mkdir(parents=True)
    (uploads / "customers.md").write_text(original, encoding="utf-8")

    class FakeEmbeddingProvider:
        def embed_batch(self, texts: list[str]) -> list[list[float]]:
            return [[0.1] * 384 for _ in texts]

    monkeypatch.setattr(
        document_ingestion_service, "LocalEmbeddingProvider", FakeEmbeddingProvider
    )
    monkeypatch.setattr(
        document_ingestion_service, "_still_this_version", lambda *_: True
    )

    for source_kind, file_path, raw_content in (
        ("import", "uploads/customers.md", None),
        ("manual", None, original),
    ):
        now = datetime.now(UTC)
        document = Documents(
            id=10,
            uploaded_by_user_id=1,
            company_id=1,
            name="customers.md",
            content=raw_content,
            source=source_kind,
            file_path=file_path,
            file_type=".md" if file_path else None,
            status="processing",
            updated_at=now,
        )
        recorded: list[tuple[str, str]] = []

        def record_chunk(target: list[tuple[str, str]] = recorded, **kwargs) -> None:
            target.append((kwargs["chunk_strategy"], kwargs["content"]))

        monkeypatch.setattr(document_ingestion_service, "add_chunk", record_chunk)

        result = process_document_chunks(
            db=_FakeSession(document),  # type: ignore[arg-type]
            document=document,
            settings=get_settings().model_copy(update={"storage_dir": tmp_path}),
            claimed_version=now,
        )

        assert result.status == "completed"
        assert result.content == original

        paragraph_chunks = [
            text for strategy, text in recorded if strategy == PARAGRAPH_CHUNK_STRATEGY
        ]
        passage_chunks = [
            text for strategy, text in recorded if strategy == PASSAGE_CHUNK_STRATEGY
        ]
        assert len(paragraph_chunks) >= 3
        assert all(len(chunk.split()) <= 512 for chunk in paragraph_chunks)
        assert all("\n" in chunk for chunk in paragraph_chunks[1:])
        assert len(passage_chunks) > 1
        assert all(header in chunk and divider in chunk for chunk in passage_chunks)
        assert "CUST-0084" in passage_chunks[-1]


def test_save_and_update_document_service_normalize_windows_line_endings(
    monkeypatch,
) -> None:
    from datetime import UTC, datetime

    import app.modules.documents.service as document_service

    saved: list[str] = []
    updated: list[str] = []

    monkeypatch.setattr(
        document_service,
        "save_document",
        lambda **kwargs: (saved.append(kwargs["content"]), kwargs["content"])[1],
    )
    monkeypatch.setattr(
        document_service,
        "update_document",
        lambda **kwargs: (updated.append(kwargs["content"]), kwargs["content"])[1],
    )

    document_service.save_document_service(
        db=None,  # type: ignore[arg-type]
        uploaded_by_user_id=1,
        name="policy",
        content="# 差旅制度\r\n\r\n第一段\r\n第二行\r\r第三段",
        source="manual",
        company_id=1,
    )
    document_service.update_document_service(
        db=None,  # type: ignore[arg-type]
        document_id=1,
        name="policy",
        content="# 差旅制度\r\n\r\n更新内容\r末尾",
        source="manual",
        company_id=1,
        role="owner",
        actor_user_id=1,
        min_view_role="any",
    )

    assert saved == ["# 差旅制度\n\n第一段\n第二行\n\n第三段"]
    assert updated == ["# 差旅制度\n\n更新内容\n末尾"]

    # Normalized content splits paragraphs and recognizes the heading during ingestion.
    now = datetime.now(UTC)
    normalized_doc = Documents(
        id=11,
        uploaded_by_user_id=1,
        company_id=1,
        name="policy",
        content=saved[0],
        source="manual",
        status="processing",
        updated_at=now,
    )
    passages: list[str] = []

    class FakeEmbeddingProvider:
        def embed_batch(self, texts: list[str]) -> list[list[float]]:
            return [[0.1] * 384 for _ in texts]

    monkeypatch.setattr(
        document_ingestion_service, "LocalEmbeddingProvider", FakeEmbeddingProvider
    )
    monkeypatch.setattr(
        document_ingestion_service, "_still_this_version", lambda *_: True
    )
    monkeypatch.setattr(
        document_ingestion_service,
        "add_chunk",
        lambda **kwargs: (
            passages.append(kwargs["content"])
            if kwargs["chunk_strategy"] == PASSAGE_CHUNK_STRATEGY
            else None
        ),
    )

    process_document_chunks(
        db=_FakeSession(normalized_doc),  # type: ignore[arg-type]
        document=normalized_doc,
        settings=get_settings(),
        claimed_version=now,
    )
    assert passages == ["差旅制度\n第一段\n第二行\n第三段"]

    # Reindexing an existing row with legacy CRLF must not rewrite its stored content.
    legacy_crlf = "# 旧制度\r\n\r\n旧正文"
    legacy_doc = Documents(
        id=12,
        uploaded_by_user_id=1,
        company_id=1,
        name="legacy",
        content=legacy_crlf,
        source="manual",
        status="processing",
        updated_at=now,
    )
    result = process_document_chunks(
        db=_FakeSession(legacy_doc),  # type: ignore[arg-type]
        document=legacy_doc,
        settings=get_settings(),
        claimed_version=now,
    )
    assert result.content == legacy_crlf


def test_overlong_pdf_page_preserves_newlines_and_page_number(
    tmp_path, monkeypatch
) -> None:
    from datetime import UTC, datetime

    long_page = "\n".join(
        f"| ITEM-{i:03d} | alpha beta gamma delta epsilon zeta eta |" for i in range(60)
    )
    assert len(long_page.split()) > 512

    uploads = tmp_path / "uploads"
    uploads.mkdir(parents=True)
    pdf_path = uploads / "long.pdf"
    pdf_path.write_bytes(b"%PDF-1.4\n")

    now = datetime.now(UTC)
    document = Documents(
        id=13,
        uploaded_by_user_id=1,
        company_id=1,
        name="long.pdf",
        content=None,
        source="import",
        file_path="uploads/long.pdf",
        file_type=".pdf",
        status="processing",
        updated_at=now,
    )
    recorded: list[tuple[str, str, int | None]] = []

    class FakeEmbeddingProvider:
        def embed_batch(self, texts: list[str]) -> list[list[float]]:
            return [[0.1] * 384 for _ in texts]

    monkeypatch.setattr(
        document_ingestion_service,
        "extract_pdf_pages",
        lambda _path: ["Page one", long_page],
    )
    monkeypatch.setattr(
        document_ingestion_service, "LocalEmbeddingProvider", FakeEmbeddingProvider
    )
    monkeypatch.setattr(
        document_ingestion_service, "_still_this_version", lambda *_: True
    )
    monkeypatch.setattr(
        document_ingestion_service,
        "add_chunk",
        lambda **kwargs: recorded.append(
            (kwargs["chunk_strategy"], kwargs["content"], kwargs["page_number"])
        ),
    )

    result = process_document_chunks(
        db=_FakeSession(document),  # type: ignore[arg-type]
        document=document,
        settings=get_settings().model_copy(update={"storage_dir": tmp_path}),
        claimed_version=now,
    )

    assert result.status == "completed"
    assert result.content == f"Page one\n\n{long_page}"
    page2_paragraphs = [
        (text, page)
        for strategy, text, page in recorded
        if strategy == PARAGRAPH_CHUNK_STRATEGY and page == 2
    ]
    assert len(page2_paragraphs) >= 2
    assert all(len(text.split()) <= 512 for text, _ in page2_paragraphs)
    assert all("\n" in text for text, _ in page2_paragraphs)


@pytest.mark.parametrize("name", ["M3_wide_long_tables.md", "H2_spec_comparison.html"])
def test_evaluation_and_backfill_index_the_same_chunks_as_ingestion(
    db_session: Session, test_user: User, monkeypatch, name: str
) -> None:
    # M3 holds a table over 512 words, where a private copy of the pipeline drifted.

    class FakeEmbeddingProvider:
        def count_tokens(self, text: str) -> int:
            return len(text)

        def embed_batch(self, texts: list[str]) -> list[list[float]]:
            return [[0.1] * 384 for _ in texts]

    for module in (document_ingestion_service, run_retrieval_evaluation):
        monkeypatch.setattr(module, "LocalEmbeddingProvider", FakeEmbeddingProvider)

    rel = f"samples/{name}"
    file_type = Path(name).suffix
    document = _create_pending_document(db_session, test_user, "parity")
    document.name = name
    document.file_type = file_type
    document.file_path = str(run_retrieval_evaluation.FORMATS_FIXTURES / rel)
    db_session.flush()
    process_document_chunks(
        db=db_session,
        document=document,
        settings=get_settings().model_copy(update={"rag_index_passage_v2": True}),
    )

    monkeypatch.setattr(
        run_retrieval_evaluation,
        "load_format_samples",
        lambda _: [{"path": rel, "file_type": file_type}],
    )
    document_ids, _ = run_retrieval_evaluation._index_format_samples(
        db_session,
        company_id=document.company_id,
        user_id=test_user.id,
        strategies=(
            PARAGRAPH_CHUNK_STRATEGY,
            PASSAGE_CHUNK_STRATEGY,
            SLIDING_WINDOW_CHUNK_STRATEGY,
            PASSAGE_V2_CHUNK_STRATEGY,
            SECTION_CHUNK_STRATEGY,
        ),
    )
    old_document = Documents(
        uploaded_by_user_id=test_user.id,
        company_id=document.company_id,
        name=document.name,
        content=document.content,
        source="upload",
        file_type=file_type,
        status="completed",
    )
    db_session.add(old_document)
    db_session.flush()
    assert backfill_company(db_session, document.company_id, FakeEmbeddingProvider())

    def indexed(document_id: int) -> list[tuple]:
        return [
            (
                chunk.chunk_strategy,
                chunk.chunk_index,
                chunk.content,
                chunk.page_number,
                chunk.paragraph_start,
                chunk.paragraph_end,
                chunk.token_count,
                chunk.meta,
                chunk.embedding is None,
            )
            for chunk in db_session.query(DocumentChunk)
            .filter(DocumentChunk.document_id == document_id)
            .order_by(DocumentChunk.chunk_strategy, DocumentChunk.chunk_index)
        ]

    ingested = indexed(document.id)
    assert {row[0] for row in ingested} == {
        PARAGRAPH_CHUNK_STRATEGY,
        PASSAGE_CHUNK_STRATEGY,
        SLIDING_WINDOW_CHUNK_STRATEGY,
        PASSAGE_V2_CHUNK_STRATEGY,
        SECTION_CHUNK_STRATEGY,
    }
    assert indexed(document_ids[f"formats:{rel}"]) == ingested
    assert indexed(old_document.id) == [
        row for row in ingested if row[0] == PASSAGE_CHUNK_STRATEGY
    ]
