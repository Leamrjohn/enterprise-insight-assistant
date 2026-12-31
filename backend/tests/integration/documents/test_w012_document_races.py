"""W0-12: an edit made while a document is processed is never overwritten by
the stale result, and a document stranded by a crashed worker is picked up."""

from datetime import timedelta
from uuid import uuid4

import app.modules.documents.tasks as document_tasks
import pytest
from app.core.exceptions import DocumentTooLargeError, VectorSearchError
from app.db.session import SessionLocal, set_tenant_scope
from app.modules.documents import ingestion
from app.modules.documents.chunks import DocumentChunk
from app.modules.documents.models import Documents
from app.modules.documents.tasks import process_document_task
from app.modules.identity.models import User
from app.modules.organizations.models import Company, CompanyMember
from sqlalchemy import func, update

OLD, NEW = "旧版本正文。", "新版本正文，已修改。"


@pytest.fixture
def document_row():
    db = SessionLocal()
    suffix = uuid4().hex
    user = User(name=f"w012-{suffix}", api_key=f"w012-{suffix}")
    db.add(user)
    db.commit()
    company = Company(name=f"w012-{suffix}")
    db.add(company)
    db.flush()
    db.add(
        CompanyMember(
            user_id=user.id, company_id=company.id, role="owner", status="approved"
        )
    )
    db.commit()
    set_tenant_scope(db, company.id)
    document = Documents(
        uploaded_by_user_id=user.id,
        company_id=company.id,
        name="制度",
        content=OLD,
        source="test",
        status="pending",
    )
    db.add(document)
    db.commit()
    try:
        yield db, document.id, company.id
    finally:
        db.rollback()
        set_tenant_scope(db, company.id)
        db.query(DocumentChunk).filter(
            DocumentChunk.document_id == document.id
        ).delete()
        db.query(Documents).filter(Documents.id == document.id).delete()
        db.commit()
        db.delete(db.get(User, user.id))
        db.commit()
        db.close()


def _edit(document_id: int, company_id: int) -> None:
    """Another request edits the document, as update_document_service does."""
    other = SessionLocal()
    try:
        set_tenant_scope(other, company_id)
        other.execute(
            update(Documents)
            .where(Documents.id == document_id)
            .values(content=NEW, status="pending", updated_at=func.now())
        )
        other.commit()
    finally:
        other.close()


def _embedder(on_embed):
    class Fake:
        def count_tokens(self, text):
            return len(text)

        def embed_batch(self, texts):
            on_embed()
            return [[0.1] * 384 for _ in texts]

    return Fake


def _stored(db, document_id):
    db.expire_all()
    document = db.get(Documents, document_id)
    chunks = db.query(DocumentChunk).filter(DocumentChunk.document_id == document_id)
    return document, [chunk.content for chunk in chunks]


@pytest.mark.parametrize("index_passage_v2", [False, True])
def test_an_edit_during_processing_is_not_overwritten(
    document_row, monkeypatch, index_passage_v2
):
    db, document_id, company_id = document_row
    settings = document_tasks.get_settings().model_copy(
        update={"rag_index_passage_v2": index_passage_v2}
    )
    monkeypatch.setattr(document_tasks, "get_settings", lambda: settings)
    monkeypatch.setattr(
        ingestion,
        "LocalEmbeddingProvider",
        _embedder(lambda: _edit(document_id, company_id)),
    )
    process_document_task.run(document_id=document_id, company_id=company_id)
    document, chunks = _stored(db, document_id)
    assert document.content == NEW
    assert document.status == "pending"  # the edit's own run indexes it
    assert not any(OLD in chunk for chunk in chunks)


def test_a_failure_after_an_edit_does_not_mark_the_new_version_failed(
    document_row, monkeypatch
):
    db, document_id, company_id = document_row

    def edit_then_fail():
        _edit(document_id, company_id)
        raise RuntimeError("embedding service down")

    monkeypatch.setattr(ingestion, "LocalEmbeddingProvider", _embedder(edit_then_fail))
    with pytest.raises(RuntimeError):
        process_document_task.run(document_id=document_id, company_id=company_id)
    document, _ = _stored(db, document_id)
    assert document.status == "pending"


def test_an_unchanged_document_still_completes(document_row, monkeypatch):
    db, document_id, company_id = document_row
    monkeypatch.setattr(ingestion, "LocalEmbeddingProvider", _embedder(lambda: None))
    process_document_task.run(document_id=document_id, company_id=company_id)
    document, chunks = _stored(db, document_id)
    assert document.status == "completed" and chunks


def test_a_refused_document_fails_clearly_and_keeps_its_chunks(
    document_row, monkeypatch
):
    db, document_id, company_id = document_row
    monkeypatch.setattr(ingestion, "LocalEmbeddingProvider", _embedder(lambda: None))
    process_document_task.run(document_id=document_id, company_id=company_id)
    _, before = _stored(db, document_id)
    table = "|" + "长" * 40_000 + "|b|\n|---|---|\n" + "\n".join(["|甲|1|"] * 60)
    db.execute(
        update(Documents)
        .where(Documents.id == document_id)
        .values(content=table, status="pending")
    )
    db.commit()

    with pytest.raises(DocumentTooLargeError):
        process_document_task.run(document_id=document_id, company_id=company_id)
    document, chunks = _stored(db, document_id)
    assert (document.status, document.content) == ("failed", table)
    assert "repeats too much" in document.error_message
    assert before and chunks == before


@pytest.mark.parametrize("status", ["processing", "pending"])
def test_a_stranded_document_is_picked_up_again(document_row, monkeypatch, status):
    db, document_id, company_id = document_row
    db.execute(
        update(Documents)
        .where(Documents.id == document_id)
        .values(
            status=status,
            updated_at=func.now()
            - document_tasks.STRANDED_AFTER
            - timedelta(minutes=1),
        )
    )
    db.commit()
    queued = []
    monkeypatch.setattr(
        document_tasks.process_document_task,
        "delay",
        lambda *a, **k: queued.append((a, k)),
    )
    document_tasks.recover_stranded_documents.run()
    document, _ = _stored(db, document_id)
    assert document.status == "pending"
    assert ((), {"document_id": document_id, "company_id": company_id}) in queued


def test_a_fresh_document_is_left_alone(document_row, monkeypatch):
    _db, document_id, company_id = document_row
    queued = []
    monkeypatch.setattr(
        document_tasks.process_document_task,
        "delay",
        lambda *a, **k: queued.append((a, k)),
    )
    document_tasks.recover_stranded_documents.run()
    assert ((), {"document_id": document_id, "company_id": company_id}) not in queued


def test_a_document_without_its_index_is_skipped_and_named(document_row, monkeypatch):
    from app.modules.knowledge.rag import retrieval

    db, document_id, company_id = document_row
    monkeypatch.setattr(ingestion, "LocalEmbeddingProvider", _embedder(lambda: None))
    process_document_task.run(document_id=document_id, company_id=company_id)
    monkeypatch.setattr(retrieval, "search_similar_chunks", lambda **_: [])
    monkeypatch.setattr(
        retrieval, "search_keyword_chunks", lambda **_: [], raising=False
    )
    embedder = type("E", (), {"embed": lambda self, q: [0.1] * 384})()
    unindexed: list[int] = []
    set_tenant_scope(db, company_id)
    retrieval.retrieve_evidence(
        db,
        "制度",
        company_id,
        embedder,
        document_ids=[document_id, 999_999_999],
        unindexed=unindexed,
    )
    assert unindexed == [999_999_999]
    with pytest.raises(VectorSearchError):
        retrieval.retrieve_evidence(
            db, "制度", company_id, embedder, document_ids=[999_999_999]
        )


def test_the_report_says_a_document_was_skipped():
    from app.modules.reporting.composer import compose_report

    report = compose_report(
        data_result={"status": "not_run"},
        knowledge_result={
            "status": "ready",
            "answer": "制度规定续约需提前通知。",
            "evidences": [
                {"chunk_id": 1, "document_id": 1, "content": "续约需提前通知。"}
            ],
            "attempts": {"unindexed_document_ids": [7]},
        },
        route="knowledge_only",
    )
    assert "documents_not_indexed" in {item.code for item in report.limitations}
    assert not report.complete


# antigravity #2009 follow-ups


def test_an_edit_between_the_claim_and_the_run_is_not_overwritten(
    document_row, monkeypatch
):
    db, document_id, company_id = document_row
    from app.core.settings import get_settings as real_settings

    def edit_and_claim_then_settings():
        # Right after A's claim commits: an edit, and worker B claims it.
        _edit(document_id, company_id)
        other = SessionLocal()
        try:
            set_tenant_scope(other, company_id)
            other.execute(
                update(Documents)
                .where(Documents.id == document_id)
                .values(status="processing", updated_at=func.now())
            )
            other.commit()
        finally:
            other.close()
        return real_settings()

    monkeypatch.setattr(document_tasks, "get_settings", edit_and_claim_then_settings)
    monkeypatch.setattr(ingestion, "LocalEmbeddingProvider", _embedder(lambda: None))
    process_document_task.run(document_id=document_id, company_id=company_id)
    document, chunks = _stored(db, document_id)
    # A drops its run: B owns the row, still processing, and nothing was written.
    assert document.status == "processing"
    assert chunks == []


def test_one_failed_requeue_does_not_stop_the_others(document_row, monkeypatch):
    db, document_id, company_id = document_row
    db.execute(
        update(Documents)
        .where(Documents.id == document_id)
        .values(
            updated_at=func.now() - document_tasks.STRANDED_AFTER - timedelta(minutes=1)
        )
    )
    db.commit()
    calls = []

    def delay(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise ConnectionError("broker down")

    monkeypatch.setattr(document_tasks.process_document_task, "delay", delay)
    # A second stranded document in the same company.
    set_tenant_scope(db, company_id)
    other = Documents(
        uploaded_by_user_id=db.get(Documents, document_id).uploaded_by_user_id,
        company_id=company_id,
        name="另一份",
        content=OLD,
        source="test",
        status="pending",
    )
    db.add(other)
    db.commit()
    db.execute(
        update(Documents)
        .where(Documents.id == other.id)
        .values(
            updated_at=func.now() - document_tasks.STRANDED_AFTER - timedelta(minutes=1)
        )
    )
    db.commit()
    try:
        document_tasks.recover_stranded_documents.run()
        queued = {call["document_id"] for call in calls}
        assert {document_id, other.id} <= queued
    finally:
        set_tenant_scope(db, company_id)
        db.query(Documents).filter(Documents.id == other.id).delete()
        db.commit()


def test_a_write_queues_indexing_only_after_the_outer_commit(monkeypatch):
    from types import SimpleNamespace

    from app.tool_service import writes

    queued = []
    monkeypatch.setattr(writes, "_enqueue_indexing", lambda *a: queued.append(a))
    db = SessionLocal()
    try:
        db.begin()
        savepoint = db.begin_nested()
        writes._index_after_commit(db, SimpleNamespace(id=5, company_id=7))
        savepoint.commit()
        assert queued == []  # the savepoint is not the outer commit
        db.commit()
        assert queued == [(5, 7)]
    finally:
        db.close()


def test_a_rolled_back_write_queues_nothing(monkeypatch):
    from types import SimpleNamespace

    from app.tool_service import writes

    queued = []
    monkeypatch.setattr(writes, "_enqueue_indexing", lambda *a: queued.append(a))
    db = SessionLocal()
    try:
        db.begin()
        writes._index_after_commit(db, SimpleNamespace(id=5, company_id=7))
        db.rollback()
        db.commit()
        assert queued == []
    finally:
        db.close()
