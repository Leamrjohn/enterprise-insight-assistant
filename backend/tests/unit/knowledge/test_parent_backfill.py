"""RAG R5: whole sections stand in for the passages found, off by default."""

import hashlib
import json
from dataclasses import replace
from datetime import UTC, date, datetime
from itertools import combinations

import pytest
from app.core.settings import get_settings
from app.db.session import set_tenant_scope
from app.modules.analysis.agent_protocol import AgentInput
from app.modules.analysis.tool_protocol import ToolInput
from app.modules.documents import ingestion
from app.modules.documents.chunk_repository import standing_citations
from app.modules.documents.chunk_schemas import ChunkMeta
from app.modules.documents.chunks import DocumentChunk
from app.modules.documents.ingestion import build_chunks, process_document_chunks
from app.modules.documents.models import Documents
from app.modules.knowledge import tool as tool_module
from app.modules.knowledge.agent import KnowledgeAgent, _is_whole
from app.modules.knowledge.rag.engine import (
    PARENT_FILL_MAX_CHARS,
    EvidenceRef,
    build_prompt,
    evidence_payload,
    expand_to_parents,
    fit_evidences,
)
from app.modules.knowledge.rag.policy import PASSAGE_V2_RETRIEVAL_POLICY
from app.modules.knowledge.rag.retrieval import retrieve_parents
from app.modules.knowledge.rag.validity import ValidityWindow
from app.modules.knowledge.tool import RAGTool
from app.modules.organizations.models import Company
from app.modules.reporting.schemas import CitationSource
from app.modules.runtime.schemas import RAGSearchInputSchema
from app.utils.document_chunk import PASSAGE_V2_CHUNK_STRATEGY, SECTION_CHUNK_STRATEGY
from scripts.evaluation.run_retrieval_evaluation import (
    CORPUS_ROOT,
    _pages_of,
    select_prompt_evidences,
    worst_case_hybrid_budget,
)
from sqlalchemy.orm import Session
from tests.unit.knowledge.test_tool_calling_knowledge_agent import (
    _agent,
    _call,
    _evidence,
    _input,
    _Rag,
    _ready,
    _Scripted,
    _submit,
)

ROWS = "\n".join(f"| 产品{n} | {n * 100} | {'说明' * 6} |" for n in range(1, 13))
ITEMS = "\n".join(f"- 第{n}项材料，{'须盖章' * 5}" for n in range(1, 9))
HANDBOOK = "\n\n".join(
    [
        "# 员工手册",
        "## 退货",
        *(f"第{n}条，客户的退货说明，{'内容' * 20}。" for n in range(1, 17)),
        "## 价格",
        f"单位：元\n\n| 产品 | 单价 | 备注 |\n|---|---|---|\n{ROWS}",
        "## 材料",
        f"要求如下：\n\n{ITEMS}",
        "## 联系",
        "请找行政部。",
    ]
)


def _refs(content: str) -> tuple[list[EvidenceRef], dict[int, EvidenceRef]]:
    """The children of a document as evidences, and their parents by child id."""
    _, by_strategy = build_chunks(
        [content], document_name="手册", file_type=".md", count=len
    )

    def ref(chunk_id: int, chunk) -> EvidenceRef:
        meta = ChunkMeta.model_validate(chunk)
        return EvidenceRef(
            chunk_id=chunk_id,
            document_id=1,
            content=chunk.content,
            paragraph_start=chunk.paragraph_start,
            paragraph_end=chunk.paragraph_end,
            meta=meta.model_dump(mode="json", exclude_defaults=True),
        )

    children = by_strategy[PASSAGE_V2_CHUNK_STRATEGY]
    sections = by_strategy[SECTION_CHUNK_STRATEGY]
    found = [ref(n, child) for n, child in enumerate(children, start=1)]
    parents = {
        n: ref(1000 + child.parent_index, sections[child.parent_index])
        for n, child in enumerate(children, start=1)
        if child.parent_index is not None
    }
    return found, parents


def _ranked(refs: list[EvidenceRef]) -> list[EvidenceRef]:
    return [
        replace(ref, rerank_score=round(0.99 - n / 100, 2), score=n / 100)
        for n, ref in enumerate(refs)
    ]


def _plain(chunk_id: int, chars: int, rerank_score: float, **fields) -> EvidenceRef:
    return EvidenceRef(
        chunk_id=chunk_id,
        document_id=1,
        content=f"{chunk_id}" + "字" * (chars - len(f"{chunk_id}")),
        rerank_score=rerank_score,
        **fields,
    )


@pytest.mark.parametrize("mode", ["shared", "room"])
def test_every_found_chunk_stays_or_its_own_parent_stands_in(mode) -> None:
    children, parents = _refs(HANDBOOK)
    assert len(children) > 12 and len({p.chunk_id for p in parents.values()}) > 3
    filled = 0
    for found in combinations(children, 3):
        hits = _ranked(list(found))
        result = expand_to_parents(hits, parents, mode=mode)

        by_id = {evidence.chunk_id: evidence for evidence in result}
        assert len(by_id) == len(result)
        assert sum(len(e.content) for e in result) <= PARENT_FILL_MAX_CHARS
        # Nothing is dropped or excerpted afterwards.
        assert {e.content for e in fit_evidences("退货", result)} == {
            e.content for e in result
        }
        for hit in hits:
            if hit.chunk_id in by_id:
                assert by_id[hit.chunk_id] is hit
                continue
            filled += 1
            parent = by_id[parents[hit.chunk_id].chunk_id]
            assert hit.chunk_id in parent.matched_chunk_ids
            assert parent.paragraph_start <= hit.paragraph_start
            assert hit.paragraph_end <= parent.paragraph_end
            whole = {t["table"]: t for t in parent.meta.get("tables", [])}
            for rows in hit.meta.get("tables", []):
                assert whole[rows["table"]]["row_start"] <= rows["row_start"]
                assert rows["row_end"] <= whole[rows["table"]]["row_end"]
    assert filled


def test_too_much_text_is_left_exactly_as_it_was() -> None:
    # 8 passages of 3100 characters: the last one is cut to an excerpt.
    found = [_plain(n, 400, 0.99 - n / 100) for n in range(1, 8)]
    found.append(
        replace(_plain(8, 300, 0.6), content="退货须经主管审批。" * 33 + "完。")
    )
    assert sum(len(e.content) for e in found) == 3099
    parents = {n: _plain(100 + n, 401, 0.0) for n in range(1, 9)}

    result = expand_to_parents(found, parents, mode="room")

    assert result == found
    assert build_prompt("退货", result) == build_prompt("退货", found)
    assert len(fit_evidences("退货", result)[-1].content) < 300


def test_the_best_chunk_takes_the_room_and_the_rest_stay() -> None:
    found = [_plain(1, 500, 0.7), _plain(2, 500, 0.9), _plain(3, 500, 0.8)]
    parents = {1: _plain(11, 600, 0), 2: _plain(12, 1500, 0), 3: _plain(13, 1000, 0)}

    result = expand_to_parents(found, parents, mode="room")

    # 1200 to spare: 2 takes 1000, 3 finds no room, and 1 still fits.
    assert [e.chunk_id for e in result] == [11, 12, 3]
    assert result == expand_to_parents(found, parents, mode="room")
    exact = {2: _plain(12, 1700, 0)}
    assert expand_to_parents(found, exact, mode="room")[1].chunk_id == 12
    over = {2: _plain(12, 1701, 0)}
    assert expand_to_parents(found, over, mode="room") == found


def test_chunks_of_one_parent_become_one_with_the_best_score() -> None:
    parent = _plain(9, 300, 0)
    found = [
        _plain(1, 100, 0.6, score=0.8, retrieval_strategies=("keyword:p",)),
        _plain(2, 100, 0.7),
        _plain(3, 100, 0.9, score=0.4, retrieval_strategies=("p", "keyword:p")),
    ]

    result = expand_to_parents(found, {1: parent, 3: parent}, mode="shared")

    assert [e.chunk_id for e in result] == [9, 2]
    assert (result[0].rerank_score, result[0].score) == (0.9, 0.8)
    assert result[0].matched_chunk_ids == (3, 1)
    assert result[0].retrieval_strategies == ("p", "keyword:p")
    assert result[0].content == parent.content


def _single_hits(content: str) -> dict[str, bool]:
    """For each chunk found alone, whether "shared" puts its parent in."""
    children, parents = _refs(content)
    return {
        child.content: expand_to_parents([child], parents, mode="shared") != [child]
        for child in children
        if child.chunk_id in parents
    }


def test_shared_fills_a_single_hit_only_from_a_cut_table_or_list() -> None:
    hits = _single_hits(HANDBOOK)
    assert {"退货" in text.split("\n")[0] for text, fills in hits.items() if fills} == {
        False
    }
    assert all(
        fills == ("价格" in text.split("\n")[0] or "材料" in text.split("\n")[0])
        for text, fills in hits.items()
    )
    assert any(hits.values()) and not all(hits.values())


def test_a_whole_table_or_list_beside_other_text_is_not_cut() -> None:
    prose = "\n\n".join(f"第{n}段，{'内容' * 25}。" for n in range(1, 6))
    table = "| 区域 | 天数 |\n|---|---|\n| 上海 | 7 |\n| 杭州 | 9 |"
    hits = _single_hits(f"# 手册\n\n## 退货\n\n{prose}\n\n{table}\n\n- 甲\n- 乙")
    assert len(hits) > 2 and not any(hits.values())


def test_a_long_item_or_row_cut_in_the_middle_counts_as_cut() -> None:
    item = "- " + "，".join(f"第{n}个条件必须满足" for n in range(30))
    assert set(_single_hits(f"# 手册\n\n## 条件\n\n{item}").values()) == {True}
    names = "|".join(f"第{n}季度销售额" for n in range(1, 20))
    row = "|".join(str(n * 1000) for n in range(1, 20))
    table = f"|{names}|\n|{'---|' * 19}\n|{row}|"
    assert set(_single_hits(f"# 手册\n\n## 销售\n\n{table}").values()) == {True}


# --- The tool -------------------------------------------------------------------


class _Embedder:
    def count_tokens(self, text: str) -> int:
        return len(text)

    def embed(self, _text: str) -> list[float]:
        return [0.1] * 384

    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        return [self.embed(text) for text in texts]


class _Reranker:
    def score(self, _question: str, passages: list[str]) -> list[float]:
        return [0.9 if "第3条" in text or "第4条" in text else 0.6 for text in passages]


class _Broken:
    def score(self, *_args) -> list[float]:
        raise RuntimeError("reranker down")


@pytest.fixture
def indexed(db_session, test_user, monkeypatch):
    monkeypatch.setattr(ingestion, "LocalEmbeddingProvider", _Embedder)
    monkeypatch.setattr(tool_module, "LocalEmbeddingProvider", _Embedder)
    monkeypatch.setattr(
        tool_module,
        "SessionLocal",
        lambda: Session(
            bind=db_session.connection(), join_transaction_mode="create_savepoint"
        ),
    )
    company = Company(name="r5-company")
    db_session.add(company)
    db_session.flush()
    set_tenant_scope(db_session, company.id)
    document = Documents(
        uploaded_by_user_id=test_user.id,
        company_id=company.id,
        name="手册.md",
        content=HANDBOOK,
        source="test",
        file_type=".md",
    )
    db_session.add(document)
    db_session.commit()
    _index(db_session, document)
    return document


def _index(db, document) -> None:
    settings = get_settings().model_copy(update={"rag_index_passage_v2": True})
    process_document_chunks(db, document, settings)


def _search(monkeypatch, document, *, mode="room", reranker=None, **parameters) -> dict:
    settings = get_settings().model_copy(update={"rag_parent_mode": mode})
    monkeypatch.setattr(tool_module, "runtime_settings", lambda: settings)
    output = RAGTool(
        reranker=reranker or _Reranker(),
        retrieval_policy=PASSAGE_V2_RETRIEVAL_POLICY,
        degrade_on_rerank_failure=True,
    ).execute(
        ToolInput(
            parameters={
                "question": "退货说明",
                "company_id": document.company_id,
                "document_ids": [document.id],
                **parameters,
            }
        )
    )
    assert output.success
    return output.data


def _strategies(data: dict) -> set[str]:
    return {evidence["chunk_strategy"] for evidence in data["evidences"]}


def test_a_parent_is_cited_as_its_own_row(db_session, indexed, monkeypatch) -> None:
    data = _search(monkeypatch, indexed, expand_parents=True)

    filled = [e for e in data["evidences"] if "matched_chunk_ids" in e]
    assert filled and _strategies(data) >= {SECTION_CHUNK_STRATEGY}
    for evidence in filled:
        row = db_session.get(DocumentChunk, evidence["chunk_id"])
        assert row.chunk_strategy == SECTION_CHUNK_STRATEGY
        assert evidence["content"] == row.content
        assert _is_whole(evidence)
        assert evidence["source"]["heading_path"] == ["员工手册", "退货"]
        for child_id in evidence["matched_chunk_ids"]:
            child = db_session.get(DocumentChunk, child_id)
            assert child.meta["parent_index"] == row.chunk_index
            assert child_id not in data["allowed_chunk_ids"]
    assert standing_citations(
        db_session, company_id=indexed.company_id, citations=data["evidences"]
    ) == {e["chunk_id"]: indexed.id for e in data["evidences"]}
    assert set(data["allowed_chunk_ids"]) == {e["chunk_id"] for e in data["evidences"]}


def test_nothing_changes_unless_both_the_caller_and_the_setting_say_so(
    indexed, monkeypatch
) -> None:
    assert get_settings().rag_parent_mode == "room"
    plain = _search(monkeypatch, indexed, mode="off")
    assert _strategies(plain) == {PASSAGE_V2_CHUNK_STRATEGY}

    for mode, parameters in (("off", {"expand_parents": True}), ("room", {})):
        data = _search(monkeypatch, indexed, mode=mode, **parameters)
        assert json.dumps(data, sort_keys=True) == json.dumps(plain, sort_keys=True)


def test_a_degraded_search_is_not_filled(indexed, monkeypatch) -> None:
    data = _search(monkeypatch, indexed, reranker=_Broken(), expand_parents=True)
    assert data["degraded"] and _strategies(data) == {PASSAGE_V2_CHUNK_STRATEGY}


def test_sufficiency_is_judged_on_what_the_search_found(indexed, monkeypatch) -> None:
    judged = []
    check = tool_module.check_sufficiency

    def record(evidences, **kwargs):
        judged.append([(e.chunk_id, e.rerank_score) for e in evidences])
        return check(evidences, **kwargs)

    monkeypatch.setattr(tool_module, "check_sufficiency", record)
    _search(monkeypatch, indexed, mode="off", expand_parents=True)
    _search(monkeypatch, indexed, mode="room", expand_parents=True)
    assert judged[0] and judged[0] == judged[1]


def test_the_evaluation_reads_what_the_tool_sends(
    db_session, indexed, monkeypatch
) -> None:
    data = _search(monkeypatch, indexed, expand_parents=True)
    plain = _search(monkeypatch, indexed, mode="off")
    names = EvidenceRef.__dataclass_fields__.keys()
    ranked = [
        EvidenceRef(
            **{k: v for k, v in e.items() if k in names},
            meta=db_session.get(DocumentChunk, e["chunk_id"]).meta,
        )
        for e in plain["evidences"]
    ]

    sent = select_prompt_evidences(
        "退货说明",
        ranked,
        rerank_enabled=True,
        min_rerank_score=0.5,
        final_k=6,
        expand=lambda selected: expand_to_parents(
            selected,
            retrieve_parents(db_session, selected, indexed.company_id),
            mode="room",
        ),
    )

    assert {(e.chunk_id, e.content) for e in sent} == {
        (e["chunk_id"], e["content"]) for e in data["evidences"]
    }


# --- Reading parents ------------------------------------------------------------


def _children(db, document) -> list[EvidenceRef]:
    rows = (
        db.query(DocumentChunk)
        .filter(
            DocumentChunk.document_id == document.id,
            DocumentChunk.chunk_strategy == PASSAGE_V2_CHUNK_STRATEGY,
        )
        .order_by(DocumentChunk.chunk_index)
    )
    return [
        EvidenceRef(row.id, document.id, row.content, meta=row.meta) for row in rows
    ]


def test_parents_pass_the_same_filters_as_the_search(
    db_session, test_user, indexed
) -> None:
    db, company_id = db_session, indexed.company_id
    children = _children(db, indexed)
    with_parent = {c.chunk_id for c in children if "parent_index" in c.meta}
    today = ValidityWindow(date(2026, 1, 1), date(2026, 1, 1))

    def held(company=company_id, **scope) -> set[int]:
        return set(retrieve_parents(db, children, company, **scope))

    assert with_parent and len(with_parent) < len(children)
    assert held() == held(document_ids=[indexed.id], validity=today) == with_parent
    assert held(document_ids=[indexed.id + 1]) == held(document_ids=[]) == set()

    other = Company(name="r5-outsider")
    db.add(other)
    db.flush()
    # By the filter alone, and by row level security alone.
    assert held(other.id) == set()
    set_tenant_scope(db, other.id)
    assert held() == set()
    set_tenant_scope(db, company_id)
    assert held() == with_parent

    for field, value in (
        ("retired_at", datetime.now(UTC)),
        ("status", "pending"),
        ("effective_from", date(2027, 1, 1)),
    ):
        before = getattr(indexed, field)
        setattr(indexed, field, value)
        db.flush()
        assert held(validity=today) == set()
        setattr(indexed, field, before)
        db.flush()
    assert held(validity=today) == with_parent


def test_a_document_indexed_again_leaves_the_found_chunks(db_session, indexed) -> None:
    children = _children(db_session, indexed)
    _index(db_session, indexed)

    parents = retrieve_parents(db_session, children, indexed.company_id)

    assert parents == {}
    assert expand_to_parents(children[:3], parents, mode="room") == children[:3]


# --- Who asks for it ------------------------------------------------------------


def test_the_runtime_keeps_the_parameter() -> None:
    asked = {"company_id": 1, "question": "q", "expand_parents": True}
    assert RAGSearchInputSchema.model_validate(asked).model_dump()["expand_parents"]
    plain = {"company_id": 1, "question": "q", "document_ids": None}
    assert RAGSearchInputSchema.model_validate(plain).model_dump() == plain


def test_only_the_search_for_the_whole_question_asks_for_parents() -> None:
    answer = json.dumps({"answer": "须审批。", "citations": [{"chunk_id": 7}]})

    def seen(points: dict | None) -> list[bool]:
        rag = _Rag(_ready(_evidence()))
        KnowledgeAgent(rag_tool=rag, gateway=_Scripted([], answer)).run(
            AgentInput(
                question="退货流程和差旅标准？",
                user_id=1,
                context={"company_id": 3, "document_ids": [1], "points": points},
            )
        )
        return [call.get("expand_parents", False) for call in rag.seen]

    assert seen(None) == [True]
    assert seen({1: "退货流程", 2: "差旅标准"}) == [False, False]


def test_the_search_loop_of_the_model_does_not_ask_for_parents() -> None:
    rag = _Rag(_ready(_evidence()))
    gateway = _Scripted([_call("search_documents", {"query": "退货 审批"}), _submit()])
    _agent(rag, gateway).run(_input())
    assert len(rag.seen) == 2
    assert not any("expand_parents" in call for call in rag.seen)


# --- What the model and the reader see --------------------------------------------


def test_pages_and_headings_reach_the_prompt_and_the_citation() -> None:
    meta = {"page_end": 4, "heading_path": ["手册", "长" * 100], "ocr": True}
    parent = _plain(1, 50, 0.9, page_number=3, meta=meta)

    assert 'page="3-4"' in build_prompt("q", [parent])[1]
    assert list(_pages_of(parent)) == [3, 4]
    source = evidence_payload(parent)["source"]
    assert (source["page_end"], source["ocr"]) == (4, True)
    assert source["heading_path"] == ["手册", "长" * 40 + "…"]
    stored = CitationSource.model_validate(source).model_dump(mode="json")
    assert stored == source

    child = replace(parent, meta={"page_end": 3})
    assert 'page="3"' in build_prompt("q", [child])[1]
    assert _pages_of(_plain(2, 50, 0.9)) == [None]


def test_an_older_source_is_stored_as_before() -> None:
    old = evidence_payload(_plain(1, 50, 0.9, page_number=3))["source"]
    assert list(old) == [
        "document_name",
        "version_number",
        "page_number",
        "effective_from",
        "effective_to",
        "document_sha256",
        "content_sha256",
    ]
    assert CitationSource.model_validate(old).model_dump(mode="json") == old


def test_too_long_a_heading_path_gives_up_its_outer_headings_visibly() -> None:
    def shown(*path: str) -> list[str]:
        evidence = _plain(1, 50, 0.9, meta={"heading_path": list(path)})
        return evidence_payload(evidence)["source"]["heading_path"]

    usual = ["员工手册", "第三章 差旅", "3.2 住宿标准", "一线城市"]
    assert shown(*usual) == usual
    long = [f"{n}{'员工手册' * 10}" for n in range(7)]
    assert shown(*long) == ["…", long[-1][:40] + "…"]
    # The nearest heading stays even when it is over the limit alone.
    assert shown("手册", "龘靐齉爩" * 10) == ["…", "龘靐齉爩" * 10]


@pytest.mark.parametrize("heading", ["员工手册" * 20, "龘靐齉爩" * 20])
@pytest.mark.parametrize("count", [1, 6])
def test_a_full_fill_stays_within_every_budget(count, heading) -> None:
    """The mixed question at its worst: 2700 characters of the real corpus, five
    confirmed facts, and seven levels of headings longer than are kept."""
    corpus = "\n\n".join(
        path.read_text(encoding="utf-8") for path in sorted(CORPUS_ROOT.rglob("*.md"))
    )
    size = PARENT_FILL_MAX_CHARS // count
    most = 0
    for start in range(0, len(corpus) - PARENT_FILL_MAX_CHARS, 8100):
        sent = [
            EvidenceRef(
                chunk_id=100_000 + n,
                document_id=1_000 + n,
                content=corpus[start + n * size : start + (n + 1) * size],
                score=0.7654,
                rerank_score=0.98765432,
                document_name=f"公司制度/2026年度/员工手册与附则-{n}.md",
                document_type=".md",
                page_number=3,
                effective_from="2025-01-01",
                effective_to="2026-12-31",
                version_number=2,
                document_sha256=hashlib.sha256(b"document").hexdigest(),
                content_sha256=hashlib.sha256(str(n).encode()).hexdigest(),
                chunk_strategy=SECTION_CHUNK_STRATEGY,
                retrieval_strategies=("passage_v2", "keyword:passage_v2"),
                matched_chunk_ids=(200_000 + n, 300_000 + n),
                meta={"page_end": 4, "heading_path": [heading] * 7},
            )
            for n in range(count)
        ]
        checked = worst_case_hybrid_budget("退货说明？", sent, policy_id="passage_v2")
        assert not checked["any_over_budget"], (start, checked)
        most = max(most, checked["answer_tokens"])
    assert most > 2500  # dense enough to mean something
