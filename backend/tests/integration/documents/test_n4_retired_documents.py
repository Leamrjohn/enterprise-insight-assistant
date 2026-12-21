"""N-4 (user approved #2053/#2060, option A): a retired document disappears from
the ordinary listing, detail and chunk reads, from retrieval itself, and from
the titles an agent is shown; a document still being processed is not searched."""

from datetime import UTC, datetime

import app.modules.workflow.orchestration.nodes.action_loop as action_loop_node
import pytest
from app.db.session import set_tenant_scope
from app.modules.documents.chunks import DocumentChunk
from app.modules.documents.models import Documents
from app.modules.documents.repository import get_document, get_document_by_id
from app.modules.documents.vector_repository import (
    search_keyword_chunks,
    search_similar_chunks,
)
from app.modules.organizations.models import Company, CompanyMember
from sqlalchemy import func

EMBEDDING = [0.1] * 384


@pytest.fixture
def documents(db_session, test_user):
    company = Company(name="n4-company")
    db_session.add(company)
    db_session.flush()
    db_session.add(
        CompanyMember(
            user_id=test_user.id, company_id=company.id, role="owner", status="approved"
        )
    )
    set_tenant_scope(db_session, company.id)
    rows = {}
    for key, status, retired in (
        ("active", "completed", None),
        ("retired", "completed", datetime.now(UTC)),
        ("pending", "pending", None),
    ):
        document = Documents(
            uploaded_by_user_id=test_user.id,
            company_id=company.id,
            name=f"差旅制度-{key}",
            content="差旅标准",
            source="test",
            status=status,
            min_view_role="any",
            retired_at=retired,
            sha256=f"{key:0<64}"[:64],
        )
        db_session.add(document)
        db_session.flush()
        db_session.add(
            DocumentChunk(
                document_id=document.id,
                company_id=company.id,
                chunk_strategy="paragraph_v1",
                chunk_index=0,
                content="差旅 标准",
                token_count=2,
                embedding=EMBEDDING,
                search_vector=func.to_tsvector("simple", "差旅 标准"),
            )
        )
        rows[key] = document
    db_session.flush()
    return db_session, company.id, rows


@pytest.mark.parametrize("scoped", [False, True])
def test_retrieval_skips_retired_and_unfinished_documents(documents, scoped):
    db, company_id, rows = documents
    # A stale scope (queued task, old retry) may still name them: the SQL decides.
    ids = sorted(d.id for d in rows.values()) if scoped else None
    similar = search_similar_chunks(
        db, EMBEDDING, company_id, top_k=10, min_score=0.0, document_ids=ids
    )
    keyword = search_keyword_chunks(
        db, ["差旅"], EMBEDDING, company_id, top_k=10, document_ids=ids
    )
    assert {c["document_id"] for c in similar} == {rows["active"].id}
    assert {c["document_id"] for c in keyword} == {rows["active"].id}


def test_listing_and_detail_hide_retired_documents(documents):
    db, company_id, rows = documents
    listed = {d.id for d in get_document(db, company_id=company_id, role="owner")}
    assert rows["retired"].id not in listed
    assert rows["active"].id in listed
    assert get_document_by_id(db, rows["retired"].id, company_id, "owner") is None


class _Borrowed:
    """The node opens its own session; lend it the test's, minus close()."""

    def __init__(self, db):
        self._db = db

    def __getattr__(self, name):
        return getattr(self._db, name)

    def close(self):
        pass


def test_the_agent_is_not_shown_retired_or_unfinished_titles(documents, monkeypatch):
    db, company_id, rows = documents
    monkeypatch.setattr(action_loop_node, "SessionLocal", lambda: _Borrowed(db))
    monkeypatch.setattr(action_loop_node, "set_tenant_scope", lambda *_: None)
    titles = action_loop_node._frozen_document_titles(
        {"company_id": company_id, "document_ids": [d.id for d in rows.values()]}
    )
    assert [t["document_id"] for t in titles] == [rows["active"].id]


def test_a_retired_document_can_still_be_deleted(documents, test_user):
    from app.modules.documents.repository import delete_document

    db, company_id, rows = documents
    deleted = delete_document(
        db, rows["retired"].id, company_id, "owner", actor_user_id=test_user.id
    )
    assert deleted is not None and deleted.id == rows["retired"].id
