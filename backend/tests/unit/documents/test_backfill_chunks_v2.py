"""RAG R9: giving stored documents passage_v2 chunks, and when a switch is safe."""

from datetime import UTC, datetime

import pytest
from app.core.settings import get_settings
from app.db.session import set_tenant_scope
from app.modules.analysis.tool_protocol import ToolInput
from app.modules.documents import ingestion
from app.modules.documents.chunk_repository import (
    passage_versions,
    standing_citations,
)
from app.modules.documents.chunks import DocumentChunk
from app.modules.documents.ingestion import build_chunks, process_document_chunks
from app.modules.documents.models import Documents
from app.modules.knowledge import tool as tool_module
from app.modules.knowledge.tool import RAGTool
from app.modules.organizations.models import Company, CompanyMember
from app.utils.document_chunk import (
    PARAGRAPH_CHUNK_STRATEGY,
    PASSAGE_CHUNK_STRATEGY,
    PASSAGE_V2_CHUNK_STRATEGY,
    SECTION_CHUNK_STRATEGY,
    page_paragraph_groups,
    split_paragraph_groups,
)
from scripts.ops import backfill_chunks_v2 as script
from scripts.ops.backfill_chunks_v2 import backfill_company, paged_groups, run
from sqlalchemy import func, update
from sqlalchemy.orm import Session

HANDBOOK = "\n\n".join(
    [
        "# 员工手册",
        "## 退货",
        *(f"第{n}条，客户的退货说明，{'内容' * 20}。" for n in range(1, 17)),
        "| 区域 | 天数 |\n|---|---|\n| 上海 | 7 |\n| 杭州 | 9 |",
    ]
)
TOO_LONG = "|" + "长" * 40_000 + "|b|\n|---|---|\n" + "\n".join(["|甲|1|"] * 60)
NEW = {PASSAGE_V2_CHUNK_STRATEGY, SECTION_CHUNK_STRATEGY}


class _Embedder:
    def __init__(self) -> None:
        self.texts: list[str] = []

    def count_tokens(self, text: str) -> int:
        return len(text)

    def embed(self, text: str) -> list[float]:
        return [0.1] * 384

    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        self.texts.extend(texts)
        return [[0.1] * 384 for _ in texts]


@pytest.fixture
def company(db_session, test_user, monkeypatch) -> Company:
    monkeypatch.setattr(ingestion, "LocalEmbeddingProvider", _Embedder)
    company = Company(name="backfill-v2-company")
    db_session.add(company)
    db_session.flush()
    db_session.add(
        CompanyMember(
            user_id=test_user.id, company_id=company.id, role="owner", status="approved"
        )
    )
    db_session.flush()
    set_tenant_scope(db_session, company.id)
    return company


@pytest.fixture
def add(db_session, test_user, company):
    """Add a document; ``indexed`` as every document was before the switch."""

    def _add(content, *, indexed=True, **fields) -> Documents:
        document = Documents(
            uploaded_by_user_id=test_user.id,
            company_id=company.id,
            content=content,
            source="test",
            **{"name": "手册.md", "file_type": ".md", "status": "completed", **fields},
        )
        db_session.add(document)
        db_session.commit()
        if indexed:
            process_document_chunks(db_session, document, _settings(on=False))
        return document

    return _add


def _settings(*, on: bool):
    return get_settings().model_copy(update={"rag_index_passage_v2": on})


def _rows(db, document) -> dict[int, tuple]:
    db.expire_all()
    return {
        c.id: (c.chunk_strategy, c.chunk_index, c.content, c.search_vector, c.meta)
        for c in db.query(DocumentChunk).filter_by(document_id=document.id)
    }


def _new(rows: dict[int, tuple]) -> list[tuple]:
    return sorted((r for r in rows.values() if r[0] in NEW), key=lambda r: r[:2])


def test_adds_what_ingestion_would_and_changes_nothing_else(
    db_session, company, add
) -> None:
    document = add(HANDBOOK)
    before = _rows(db_session, document)
    row = (document.content, document.updated_at, document.status)

    assert backfill_company(db_session, company.id, _Embedder()) == 0

    after = _rows(db_session, document)
    assert {id_: after[id_] for id_ in before} == before
    assert (document.content, document.updated_at, document.status) == row
    assert {strategy for strategy, *_ in _new(after)} == NEW
    process_document_chunks(db_session, document, _settings(on=True))
    assert _new(_rows(db_session, document)) == _new(after)


def test_an_older_citation_still_stands(db_session, company, add) -> None:
    document = add(HANDBOOK)
    chunk_id = next(
        id_
        for id_, row in _rows(db_session, document).items()
        if row[0] == PASSAGE_CHUNK_STRATEGY
    )
    source = passage_versions(db_session, company_id=company.id, chunk_ids=[chunk_id])
    citation = {
        "chunk_id": chunk_id,
        "document_id": document.id,
        "source": source[chunk_id],
    }

    backfill_company(db_session, company.id, _Embedder())

    assert standing_citations(
        db_session, company_id=company.id, citations=[citation]
    ) == {chunk_id: document.id}


def test_a_second_run_has_nothing_to_do(db_session, company, add) -> None:
    document = add(HANDBOOK)
    backfill_company(db_session, company.id, _Embedder())
    rows, embedder = _rows(db_session, document), _Embedder()

    assert backfill_company(db_session, company.id, embedder) == 0

    assert embedder.texts == []
    assert _rows(db_session, document) == rows


def test_a_run_goes_on_where_a_failure_stopped_it(db_session, company, add) -> None:
    first, second = add(HANDBOOK), add("# 乙\n\n第二篇正文")

    class Failing(_Embedder):
        def embed_batch(self, texts):
            if any("第二篇" in text for text in texts):
                raise RuntimeError("stopped")
            return super().embed_batch(texts)

    with pytest.raises(RuntimeError):
        backfill_company(db_session, company.id, Failing())
    db_session.rollback()
    held = _rows(db_session, first)
    assert _new(held) and not _new(_rows(db_session, second))

    assert backfill_company(db_session, company.id, _Embedder()) == 0
    assert _rows(db_session, first) == held
    assert _new(_rows(db_session, second))


def test_a_dry_run_counts_the_same_and_writes_nothing(
    db_session, company, add, capsys
) -> None:
    document = add(HANDBOOK)
    before = _rows(db_session, document)

    assert backfill_company(db_session, company.id, _Embedder(), dry_run=True) == 1

    assert _rows(db_session, document) == before
    planned = capsys.readouterr().out
    assert "可补 1 篇" in planned and f"文档 {document.id}" not in planned
    backfill_company(db_session, company.id, _Embedder())
    done = capsys.readouterr().out
    assert planned.splitlines()[0].replace("可补", "已补") == done.splitlines()[0]


def test_a_document_over_the_limit_keeps_its_index_and_stops_the_switch(
    db_session, company, add, capsys
) -> None:
    refused = add(TOO_LONG, indexed=False)
    db_session.add(
        DocumentChunk(
            document_id=refused.id,
            company_id=company.id,
            chunk_strategy=PASSAGE_CHUNK_STRATEGY,
            chunk_index=0,
            content="旧分块",
            token_count=1,
            embedding=[0.2] * 384,
        )
    )
    db_session.commit()
    before = _rows(db_session, refused)
    other = add(HANDBOOK)

    for dry_run in (True, False):
        lost = backfill_company(db_session, company.id, _Embedder(), dry_run=dry_run)
        assert lost == (2 if dry_run else 1)
        assert f"文档 {refused.id}：{script.TOO_LARGE}" in capsys.readouterr().out
    assert _rows(db_session, refused) == before
    assert _new(_rows(db_session, other))

    # Out of every search already, so the switch loses nothing by it.
    refused.retired_at = datetime.now(UTC)
    db_session.commit()
    assert backfill_company(db_session, company.id, _Embedder()) == 0
    assert "已停用" in capsys.readouterr().out


def test_what_else_does_and_does_not_stop_the_switch(db_session, company, add) -> None:
    def lost() -> int:
        return backfill_company(db_session, company.id, _Embedder())

    add(" \n", indexed=False)
    add(None, indexed=False, status="failed")
    assert lost() == 0
    # Searchable today, but there is no stored text to cut.
    held = add(HANDBOOK)
    held.content = None
    db_session.commit()
    assert lost() == 1
    add(HANDBOOK, indexed=False, status="pending")
    assert lost() == 2


def test_an_edit_during_the_run_wins(db_session, company, add, capsys) -> None:
    document = add(HANDBOOK)

    class Edited(_Embedder):
        def embed_batch(self, texts):
            db_session.execute(
                update(Documents)
                .where(Documents.id == document.id)
                .values(content="新正文", updated_at=func.clock_timestamp())
            )
            db_session.commit()
            return super().embed_batch(texts)

    assert backfill_company(db_session, company.id, Edited()) == 1

    assert script.CHANGED in capsys.readouterr().out
    assert not _new(_rows(db_session, document))


def test_a_second_backfill_at_the_same_time_adds_nothing_twice(
    db_session, company, add
) -> None:
    document = add(HANDBOOK)

    class Overtaken(_Embedder):
        def embed_batch(self, texts):
            backfill_company(db_session, company.id, _Embedder())
            return super().embed_batch(texts)

    assert backfill_company(db_session, company.id, Overtaken()) == 0
    new = _new(_rows(db_session, document))
    assert new and len({row[:2] for row in new}) == len(new)


def test_only_the_named_company_is_touched(db_session, test_user, company, add) -> None:
    mine = add(HANDBOOK)
    other = Company(name="backfill-v2-outsider")
    db_session.add(other)
    db_session.flush()

    assert backfill_company(db_session, other.id, _Embedder()) == 0

    set_tenant_scope(db_session, company.id)
    assert not _new(_rows(db_session, mine))


@pytest.mark.parametrize("on", [False, True])
def test_the_exit_code_says_whether_to_switch(
    db_session, company, add, monkeypatch, capsys, on
) -> None:
    monkeypatch.setattr(script, "get_settings", lambda: _settings(on=on))
    add(HANDBOOK)
    damaged = add("| a | b | | 甲 | 1 | | 乙 | 2 | | 丙 | 3 |")
    whole = add("| a | b |\n|---|---|\n| 甲 |  |\n| 乙 | |")

    assert run(db_session, _Embedder(), dry_run=True) == 1
    report = capsys.readouterr().out
    assert f"文档 {damaged.id}：表格可能被压成一行" in report
    assert f"文档 {whole.id}：表格" not in report
    assert "不能切换" in report

    run(db_session, _Embedder(), dry_run=False)
    assert run(db_session, _Embedder(), dry_run=True) == (0 if on else 1)
    assert ("可以切换" in capsys.readouterr().out) is on


def test_a_backfill_is_refused_while_the_switch_is_off(monkeypatch, capsys) -> None:
    monkeypatch.setattr("sys.argv", ["backfill_chunks_v2"])
    monkeypatch.setattr(script, "get_settings", lambda: _settings(on=False))
    monkeypatch.setattr(script, "SessionLocal", None)

    assert script.main() == 2
    assert "没有执行" in capsys.readouterr().out


def test_pages_come_back_from_the_older_rows() -> None:
    pages = [
        (1, "第一页\n\n重复的话\n\n" + "长 " * 600),
        (2, "重复的话\n\n第二页"),
        (3, "重复的话"),
    ]
    groups = page_paragraph_groups(pages)
    content = "\n\n".join(group.content for group in groups)
    rows = [(c.content, c.page_number) for c in split_paragraph_groups(groups)]
    assert len(rows) > len(groups)

    assert paged_groups(content, rows) == groups
    # Without every row in place no page is known, rather than a wrong one.
    for incomplete in (rows[1:], rows[:-1], rows[:1] + rows[2:], [("别的", 1)]):
        found = paged_groups(content, incomplete)
        assert {group.page_number for group in found} == {None}
        assert "\n\n".join(group.content for group in found) == content


def test_after_the_switch_an_old_document_is_found_with_its_section(
    db_session, company, add, monkeypatch
) -> None:
    """The defaults R8 set (room, 10/6) at work on backfilled chunks."""
    document = add(HANDBOOK)
    backfill_company(db_session, company.id, _Embedder())
    settings = get_settings().model_copy(
        update={"rag_retrieval_policy": "passage_v2_jieba_rrf_rerank_v1"}
    )
    monkeypatch.setattr(tool_module, "runtime_settings", lambda: settings)
    monkeypatch.setattr(
        tool_module,
        "SessionLocal",
        lambda: Session(
            bind=db_session.connection(), join_transaction_mode="create_savepoint"
        ),
    )
    monkeypatch.setattr(tool_module, "LocalEmbeddingProvider", _Embedder)

    class Reranker:
        def score(self, question, passages):
            return [0.9 for _ in passages]

    output = RAGTool(reranker=Reranker()).execute(
        ToolInput(
            parameters={
                "question": "退货说明",
                "company_id": company.id,
                "document_ids": [document.id],
                "expand_parents": True,
            }
        )
    )

    assert output.success, output.error
    data = output.data or {}
    assert data["retrieval_policy_id"] == "passage_v2_jieba_rrf_rerank_v1"
    assert "unindexed_document_ids" not in data
    found = {evidence["chunk_strategy"] for evidence in data["evidences"]}
    assert SECTION_CHUNK_STRATEGY in found and found <= NEW


def test_the_older_rows_of_a_pdf_give_the_new_chunks_their_pages(
    db_session, company, add
) -> None:
    pages = [(1, "第一页的说明。"), (2, "第二页的说明。")]
    groups = page_paragraph_groups(pages)
    content, by_strategy = build_chunks(groups, document_name="手册")
    document = add(content, indexed=False, name="手册.pdf", file_type=".pdf")
    for index, chunk in enumerate(by_strategy[PARAGRAPH_CHUNK_STRATEGY]):
        db_session.add(
            DocumentChunk(
                document_id=document.id,
                company_id=company.id,
                chunk_strategy=PARAGRAPH_CHUNK_STRATEGY,
                chunk_index=index,
                content=chunk.content,
                page_number=chunk.page_number,
                token_count=1,
            )
        )
    db_session.commit()

    backfill_company(db_session, company.id, _Embedder())

    assert {
        (chunk.page_number, "第一页" in chunk.content, "第二页" in chunk.content)
        for chunk in db_session.query(DocumentChunk).filter_by(
            document_id=document.id, chunk_strategy=PASSAGE_V2_CHUNK_STRATEGY
        )
    } == {(1, True, False), (2, False, True)}
