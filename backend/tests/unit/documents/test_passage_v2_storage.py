"""RAG R4: storing passage_v2 children and section_v1 parents, off by default."""

import pytest
from app.core.settings import get_settings
from app.db.session import set_tenant_scope
from app.modules.documents import ingestion
from app.modules.documents.chunk_repository import (
    POLICY_CHUNK_STRATEGY,
    add_chunk,
    get_chunks_by_document_id,
)
from app.modules.documents.chunk_schemas import ChunkMeta
from app.modules.documents.chunks import DocumentChunk
from app.modules.documents.ingestion import build_chunks, process_document_chunks
from app.modules.documents.models import Documents
from app.modules.documents.search_tokens import index_tokenizer
from app.modules.documents.vector_repository import (
    search_keyword_chunks,
    search_similar_chunks,
)
from app.modules.knowledge.rag.policy import (
    PASSAGE_RETRIEVAL_POLICY,
    PASSAGE_V2_RETRIEVAL_POLICY,
    SELECTABLE_RETRIEVAL_POLICIES,
)
from app.modules.organizations.models import Company, CompanyMember
from app.utils.document_chunk import (
    PARAGRAPH_CHUNK_STRATEGY,
    PASSAGE_CHUNK_STRATEGY,
    PASSAGE_V2_CHUNK_STRATEGY,
    SECTION_CHUNK_STRATEGY,
    SLIDING_WINDOW_CHUNK_STRATEGY,
    ChunkText,
)
from scripts.evaluation.run_retrieval_evaluation import _index_keywords
from scripts.ops.backfill_chunk_search_vectors import (
    backfill_company as backfill_search_vectors,
)
from scripts.ops.backfill_passage_chunks import backfill_company as backfill_passages
from sqlalchemy import func, select, text

OLD_STRATEGIES = {
    PARAGRAPH_CHUNK_STRATEGY,
    PASSAGE_CHUNK_STRATEGY,
    SLIDING_WINDOW_CHUNK_STRATEGY,
}
NEW_STRATEGIES = {PASSAGE_V2_CHUNK_STRATEGY, SECTION_CHUNK_STRATEGY}
VECTOR = [0.1] * 384
HANDBOOK = "\n\n".join(
    [
        "# 员工手册",
        "## 华东区",
        "### 退货",
        *(f"第{n}条，客户CUST-0153的退货说明，{'内容' * 20}。" for n in range(1, 17)),
        "| 区域 | 天数 |\n|---|---|\n| 上海 | 7 |\n| 杭州 | 9 |",
    ]
)


class _FakeEmbedder:
    def count_tokens(self, text: str) -> int:
        return len(text) + 2

    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        return [VECTOR for _ in texts]


@pytest.fixture
def company(db_session, test_user, monkeypatch) -> Company:
    monkeypatch.setattr(ingestion, "LocalEmbeddingProvider", _FakeEmbedder)
    company = Company(name="passage-v2-company")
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
    return company


def _document(db, company, user, content=HANDBOOK, name="手册.md") -> Documents:
    document = Documents(
        uploaded_by_user_id=user.id,
        company_id=company.id,
        name=name,
        content=content,
        source="test",
        file_type=".md",
        status="completed",
    )
    db.add(document)
    db.flush()
    return document


def _index(db, document, *, on: bool) -> dict[str, list[DocumentChunk]]:
    settings = get_settings().model_copy(update={"rag_index_passage_v2": on})
    process_document_chunks(db=db, document=document, settings=settings)
    found: dict[str, list[DocumentChunk]] = {}
    for chunk in (
        db.query(DocumentChunk)
        .filter(DocumentChunk.document_id == document.id)
        .order_by(DocumentChunk.chunk_strategy, DocumentChunk.chunk_index)
    ):
        found.setdefault(chunk.chunk_strategy, []).append(chunk)
    return found


def _texts(chunks: list[DocumentChunk]) -> list[tuple]:
    return [(c.content, c.token_count, c.meta, c.search_vector) for c in chunks]


def test_the_switch_is_off_and_then_no_new_chunk_is_written(
    db_session, test_user, company
) -> None:
    assert get_settings().rag_index_passage_v2 is False
    document = _document(db_session, company, test_user)

    off = _index(db_session, document, on=False)

    assert set(off) == OLD_STRATEGIES
    assert all(chunk.meta is None for chunks in off.values() for chunk in chunks)
    # SQL NULL, not the JSON value null.
    assert db_session.scalar(
        text("SELECT bool_and(meta IS NULL) FROM document_chunks WHERE document_id=:d"),
        {"d": document.id},
    )


def test_reindexing_with_the_switch_on_adds_the_new_sets_beside_the_old(
    db_session, test_user, company
) -> None:
    document = _document(db_session, company, test_user)
    before = {
        strategy: _texts(chunks)
        for strategy, chunks in _index(db_session, document, on=False).items()
    }

    on = _index(db_session, document, on=True)

    assert set(on) == OLD_STRATEGIES | NEW_STRATEGIES
    assert {s: _texts(on[s]) for s in OLD_STRATEGIES} == before
    assert document.content == HANDBOOK
    children, parents = on[PASSAGE_V2_CHUNK_STRATEGY], on[SECTION_CHUNK_STRATEGY]
    # As the embedding model counts, not words between spaces.
    assert all(c.token_count == len(c.content) + 2 for c in (*children, *parents))
    assert all(c.token_count <= ingestion.PASSAGE_V2_MAX_TOKENS for c in children)
    assert len(children) > len(parents) > 1
    assert {c.meta["parent_index"] for c in children} == {
        parent.chunk_index for parent in parents
    }
    for child in children:
        parent = parents[child.meta["parent_index"]]
        assert child.meta["heading_path"] == ["员工手册", "华东区", "退货"]
        assert parent.paragraph_start <= child.paragraph_start
        assert child.paragraph_end <= parent.paragraph_end
    tables = [c.meta["tables"] for c in children if "tables" in c.meta]
    assert tables == [[{"table": 1, "row_start": 1, "row_end": 2}]]


def test_no_search_finds_a_parent(db_session, test_user, company) -> None:
    document = _document(db_session, company, test_user)
    parents = _index(db_session, document, on=True)[SECTION_CHUNK_STRATEGY]
    assert parents
    assert all(p.embedding is None and p.search_vector is None for p in parents)

    # The script that fills missing keyword indexes leaves them alone too.
    assert backfill_search_vectors(db_session, company.id) == 0

    for strategy, found in ((SECTION_CHUNK_STRATEGY, False), ("passage_v2", True)):
        scope = {"company_id": company.id, "chunk_strategy": strategy}
        assert found == bool(
            search_similar_chunks(db_session, VECTOR, min_score=-1.0, **scope)
        )
        assert found == bool(
            search_keyword_chunks(db_session, ["cust0153", "退货"], VECTOR, **scope)
        )


def test_another_company_cannot_read_a_parent(db_session, test_user, company) -> None:
    parents = _index(db_session, _document(db_session, company, test_user), on=True)[
        SECTION_CHUNK_STRATEGY
    ]
    ids = [parent.id for parent in parents]
    other = Company(name="passage-v2-outsider")
    db_session.add(other)
    db_session.flush()
    db_session.commit()
    count = select(func.count()).where(DocumentChunk.id.in_(ids))

    set_tenant_scope(db_session, other.id)
    assert db_session.scalar(count) == 0
    set_tenant_scope(db_session, company.id)
    assert db_session.scalar(count) == len(ids)


def test_pages_of_a_pdf_reach_children_and_parents() -> None:
    long = "。".join(f"第{n}句说明退货的办理方法" for n in range(12)) + "。"
    _, by_strategy = build_chunks(
        [
            ChunkText(f"第一章 退货\r\n\r\n{long}", 1, 2, page_number=3),
            ChunkText("\u200b", 3, 3, page_number=4),
            ChunkText(f"{long}\r\n\r\n结尾。", 4, 5, page_number=5),
        ],
        document_name="手册",
        file_type=".pdf",
        count=len,
    )

    children = by_strategy[PASSAGE_V2_CHUNK_STRATEGY]
    parents = by_strategy[SECTION_CHUNK_STRATEGY]
    assert {child.page_number for child in children} == {3, 5}
    assert all(child.page_end == child.page_number for child in children)
    assert [(p.page_number, p.page_end) for p in parents] == [(3, 5)]
    assert ChunkMeta.model_validate(parents[0]).page_end == 5
    assert children[0].heading_path == ("手册", "第一章 退货")


def test_a_document_without_any_block_still_has_every_searched_set() -> None:
    _, by_strategy = build_chunks(["---"], document_name="空", count=len)

    assert [c.content for c in by_strategy[PASSAGE_V2_CHUNK_STRATEGY]] == ["---"]
    assert by_strategy[SECTION_CHUNK_STRATEGY] == []


def test_chunk_list_shows_one_set_with_a_fallback(
    db_session, test_user, company
) -> None:
    document = _document(db_session, company, test_user)

    def add(strategy: str) -> None:
        add_chunk(
            db_session,
            document_id=document.id,
            company_id=company.id,
            chunk_strategy=strategy,
            chunk_index=0,
            content=strategy,
            token_count=1,
            embedding=VECTOR,
        )

    def shown(policy_id: str | None) -> list[str]:
        chunks = get_chunks_by_document_id(
            db_session, document.id, retrieval_policy=policy_id
        )
        return [chunk.chunk_strategy for chunk in chunks]

    v2 = PASSAGE_V2_RETRIEVAL_POLICY.policy_id
    assert shown(v2) == []
    add(PARAGRAPH_CHUNK_STRATEGY)
    add(SLIDING_WINDOW_CHUNK_STRATEGY)
    add(SECTION_CHUNK_STRATEGY)
    assert shown(v2) == [PARAGRAPH_CHUNK_STRATEGY]
    add(PASSAGE_CHUNK_STRATEGY)
    assert shown(v2) == [PASSAGE_CHUNK_STRATEGY]
    add(PASSAGE_V2_CHUNK_STRATEGY)
    assert shown(v2) == [PASSAGE_V2_CHUNK_STRATEGY]
    assert shown(PASSAGE_RETRIEVAL_POLICY.policy_id) == [PASSAGE_CHUNK_STRATEGY]
    # Switch off: the list as it always was, all older sets together.
    assert shown(None) == sorted(OLD_STRATEGIES)


def test_chunk_list_endpoint_changes_only_with_the_switch(
    db_session, test_user, company, client, monkeypatch
) -> None:
    import app.modules.documents.api as documents_api

    document = _document(db_session, company, test_user)
    rows = _index(db_session, document, on=True)
    url = f"/documents/{document.id}/chunks"

    off = client.get(url).json()
    settings = get_settings().model_copy(update={"rag_index_passage_v2": True})
    monkeypatch.setattr(documents_api, "get_settings", lambda: settings)
    on = client.get(url).json()

    assert [c["id"] for c in off] == [
        chunk.id for strategy in sorted(OLD_STRATEGIES) for chunk in rows[strategy]
    ]
    assert [c["id"] for c in on] == [c.id for c in rows[PASSAGE_CHUNK_STRATEGY]]


def test_every_policy_searches_what_ingestion_indexes_for_it() -> None:
    assert {
        policy_id: (strategy,) for policy_id, strategy in POLICY_CHUNK_STRATEGY.items()
    } == {
        p: policy.chunk_strategies
        for p, policy in SELECTABLE_RETRIEVAL_POLICIES.items()
    }
    for policy in SELECTABLE_RETRIEVAL_POLICIES.values():
        assert {index_tokenizer(s) for s in policy.chunk_strategies} == {
            policy.keyword_tokenizer
        }
    assert index_tokenizer(SECTION_CHUNK_STRATEGY) is None


def test_evaluation_rebuilds_only_the_keyword_index_of_the_policy(
    db_session, test_user, company
) -> None:
    document = _document(db_session, company, test_user)
    before = {s: _texts(c) for s, c in _index(db_session, document, on=True).items()}

    db_session.execute(text("UPDATE document_chunks SET search_vector = NULL"))
    _index_keywords(db_session, company.id, PASSAGE_V2_RETRIEVAL_POLICY)
    db_session.expire_all()

    for strategy in OLD_STRATEGIES | NEW_STRATEGIES:
        vectors = [
            chunk.search_vector
            for chunk in db_session.query(DocumentChunk)
            .filter(DocumentChunk.chunk_strategy == strategy)
            .order_by(DocumentChunk.chunk_index)
        ]
        expected = [row[3] for row in before[strategy]]
        if strategy == PASSAGE_V2_CHUNK_STRATEGY:
            assert vectors == expected
        else:
            assert vectors == [None] * len(expected)


def test_a_blank_document_does_not_stop_the_passage_backfill(
    db_session, test_user, company
) -> None:
    _document(db_session, company, test_user, content=" \n\n ")
    document = _document(
        db_session, company, test_user, content="无标题正文", name="规定.md"
    )

    backfill_passages(db_session, company.id, _FakeEmbedder())

    chunks = db_session.query(DocumentChunk).all()
    assert [(c.document_id, c.content) for c in chunks] == [
        (document.id, "规定\n无标题正文")
    ]
