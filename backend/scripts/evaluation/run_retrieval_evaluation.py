"""Offline document-level retrieval evaluation over the full knowledge corpus.

Indexes every corpus artifact into the isolated test database inside one
transaction, scores the fixture questions that declare a document scope, and
rolls everything back.  Only local embedding and reranking models are used.

Run (evaluation container, agent_platform_test):
    python scripts/evaluation/run_retrieval_evaluation.py > result.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections.abc import Callable, Sequence
from datetime import date
from pathlib import Path
from statistics import fmean
from time import perf_counter
from typing import Literal

from app.core.exceptions import EmptyDocumentError
from app.core.settings import get_settings
from app.db.session import engine, set_tenant_scope
from app.modules.documents import ingestion
from app.modules.documents.chunk_repository import add_chunk
from app.modules.documents.chunks import DocumentChunk
from app.modules.documents.ingestion import (
    build_chunks,
    chunk_rows,
    embed_rows,
    read_document_file,
)
from app.modules.documents.models import Documents
from app.modules.documents.search_tokens import search_vector_expression
from app.modules.documents.versioning import register_document_version
from app.modules.evaluation.retrieval import (
    RankedRetrievalCase,
    answer_hit_rates,
    evaluate_format_retrieval,
    evaluate_ranked_retrieval,
    page_citation_matched,
    score_version_traps,
    span_evidence_pages,
    spans_matched,
)
from app.modules.identity.models import User
from app.modules.knowledge.rag.embeddings_local import (
    LOCAL_EMBEDDING_MODEL_NAME,
    LocalEmbeddingProvider,
    _get_model,
)
from app.modules.knowledge.rag.engine import (
    EvidenceRef,
    build_prompt,
    evidence_payload,
    expand_to_parents,
    fit_evidences,
    select_evidences,
)
from app.modules.knowledge.rag.policy import (
    BASELINE_RETRIEVAL_POLICY,
    DUAL_CHUNK_RETRIEVAL_POLICY,
    HYBRID_RETRIEVAL_POLICY,
    PASSAGE_RETRIEVAL_POLICY,
    PASSAGE_V2_RETRIEVAL_POLICY,
    RetrievalPolicy,
)
from app.modules.knowledge.rag.reranker import (
    LocalCrossEncoderReranker,
    rerank_evidences,
)
from app.modules.knowledge.rag.retrieval import retrieve_evidence, retrieve_parents
from app.modules.knowledge.rag.support import (
    _render_material as render_support_material,
)
from app.modules.knowledge.rag.support import (
    _system_prompt as support_system_prompt,
)
from app.modules.knowledge.rag.validity import (
    business_today,
    resolve_validity_window,
)
from app.modules.organizations.models import Company
from app.modules.runtime.context.engine import build_context
from app.modules.runtime.context.policies.knowledge import KNOWLEDGE_ANSWER
from app.modules.runtime.context.policies.support import SUPPORT
from app.modules.runtime.prompts import get_prompt_registry
from app.modules.runtime.tools.registry import default_registry
from app.modules.runtime.tools.result_size import result_tokens
from app.utils.document_chunk import (
    PARAGRAPH_CHUNK_STRATEGY,
    PASSAGE_V2_CHUNK_STRATEGY,
    SECTION_CHUNK_STRATEGY,
    SLIDING_WINDOW_CHUNK_STRATEGY,
    paragraph_groups,
)
from app.utils.html_blocks import HTML_EXTENSIONS
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

BACKEND_ROOT = Path(__file__).resolve().parents[2]
CORPUS_ROOT = BACKEND_ROOT.parent / "data" / "business_knowledge_base"
FIXTURE_ROOT = BACKEND_ROOT / "tests" / "fixtures" / "evaluation"
RETRIEVAL_FIXTURES = BACKEND_ROOT / "tests" / "fixtures" / "evaluation_retrieval"
GOLD_FIXTURE = RETRIEVAL_FIXTURES / "retrieval_gold_v2.json"
MULTI_DOC_FIXTURE = RETRIEVAL_FIXTURES / "retrieval_multi_doc_v1.json"
TRAP_FIXTURE = RETRIEVAL_FIXTURES / "version_traps_v1.json"
FORMATS_FIXTURES = BACKEND_ROOT / "tests" / "fixtures" / "evaluation_rag_formats"
EXPECTED_DATABASE = "agent_platform_test"

# Representative 5 confirmed data facts and answer sentences for worst-case
# hybrid-question context budget checks (plan-rag.md section 5.4).
WORST_CASE_CONFIRMED_FACTS: tuple[str, ...] = (
    "2025年第二季度华东大区已交付订单销售额为 12,480,350.60 元，毛利率为 26.85%，同比下降 1.42 个百分点。",
    "2025年第二季度华北大区已交付订单销售额为 8,920,145.20 元，累计订单 142 笔，平均单笔金额 62,817.92 元。",
    "截至2025年6月30日，重点客户 CUST-0001 应收余额为 758,531.08 元，其中已逾期超过 30 天金额为 214,300.00 元。",
    "2025年5月至6月传感控制品类共发生高优先级质量工单 36 件，累计退款金额为 79,464.00 元。",
    "2025年上半年公司综合采购成本同比上升 4.80%，其中核心传动部件采购单价上调约 12.0%。",
)
WORST_CASE_SUPPORT_SENTENCES: tuple[str, ...] = (
    "根据公司内部制度文档，华东区标准整机无理由退货窗口为签收后 7 个自然日内，且需保证防拆封条完好。",
    "结合已确认的经营数据，2025年第二季度华东大区销售额为 12,480,350.60 元，毛利率为 26.85%。",
    "若单笔退货金额超过 15 万元或客户年度退货率超过 6%，则适用例外审批规则并需提供第三方检测证明。",
    "现有资料未说明下一季度华东区退货窗口是否调整，因此无法据此预测未来政策变化。",
)

POLICIES = (
    BASELINE_RETRIEVAL_POLICY,
    RetrievalPolicy(
        policy_id="paragraph_vector_no_rerank_v1",
        chunk_strategies=(PARAGRAPH_CHUNK_STRATEGY,),
        rerank_enabled=False,
    ),
    DUAL_CHUNK_RETRIEVAL_POLICY,
    RetrievalPolicy(
        policy_id="paragraph_jieba_rrf_no_rerank_v1",
        chunk_strategies=(PARAGRAPH_CHUNK_STRATEGY,),
        rerank_enabled=False,
        keyword_tokenizer="jieba",
    ),
    RetrievalPolicy(
        policy_id="paragraph_bigram_rrf_no_rerank_v1",
        chunk_strategies=(PARAGRAPH_CHUNK_STRATEGY,),
        rerank_enabled=False,
        keyword_tokenizer="bigram",
    ),
    RetrievalPolicy(
        policy_id="paragraph_bigram_rrf_rerank_v1",
        chunk_strategies=(PARAGRAPH_CHUNK_STRATEGY,),
        rerank_enabled=True,
        keyword_tokenizer="bigram",
    ),
    HYBRID_RETRIEVAL_POLICY,
    PASSAGE_RETRIEVAL_POLICY,
    PASSAGE_V2_RETRIEVAL_POLICY,
)

VOLUME_DOCUMENTS = 8
VOLUME_FRONT_MATTER = """## 修订记录
本文件由公司文件管理部门统一维护，修订时须经部门负责人审批，并在发布后通知相关人员。

## 保密声明
本文件内容仅供公司内部使用，未经书面许可不得复制、转发或向第三方披露，违者依公司制度处理。

## 使用须知
使用人应确认所持版本为最新有效版本，打印件仅作参考，归档、借阅和销毁均按档案管理规定办理。"""


def compile_volumes(
    sources: list[tuple[str, str]], *, documents_per_volume: int = VOLUME_DOCUMENTS
) -> tuple[list[tuple[str, str]], dict[str, str]]:
    """Bind short documents into long ones, the shape real company files tend to have.

    Each folder becomes numbered volumes with shared front matter.  No wording is
    changed, so the answers the existing questions expect are still in the text.
    """
    folders: dict[str, list[tuple[str, str]]] = {}
    for path, content in sorted(sources):
        folders.setdefault(path.split("/", 1)[0], []).append((path, content))
    volumes: list[tuple[str, str]] = []
    volume_of: dict[str, str] = {}
    for folder, documents in folders.items():
        for index in range(0, len(documents), documents_per_volume):
            bound = documents[index : index + documents_per_volume]
            number = index // documents_per_volume + 1
            name = f"volume:{folder}-{number}"
            cover = f"# {folder} 资料汇编 第{number}册\n\n{VOLUME_FRONT_MATTER}"
            body = "\n\n".join(content for _, content in bound)
            volumes.append((name, f"{cover}\n\n{body}"))
            volume_of.update({path: name for path, _ in bound})
    return volumes, volume_of


def load_scoped_questions(fixture_root: Path) -> list[dict]:
    """Unique (question, document scope) pairs from analysis fixtures."""
    seen: dict[tuple[str, tuple[str, ...]], dict] = {}
    for path in sorted(fixture_root.glob("*.json")):
        for case in json.loads(path.read_text(encoding="utf-8")).get("cases", []):
            scope = tuple(sorted(case.get("document_scope") or []))
            if not scope or case.get("evaluation_kind", "analysis") != "analysis":
                continue
            key = (case["question"], scope)
            # Keep the first case id; a held-out label wins so it is never trained on.
            if key not in seen or case["split"] == "heldout":
                seen[key] = {
                    "case_id": case["case_id"],
                    "split": case["split"],
                    "question": case["question"],
                    "scope": list(scope),
                }
    return list(seen.values())


def load_gold_questions(path: Path = GOLD_FIXTURE) -> list[dict]:
    """Hand-labelled questions whose answer text must appear in a retrieved chunk."""
    return [
        {
            "case_id": case["case_id"],
            "split": case["split"],
            "question": case["question"],
            "scope": case["relevant"],
            "answer": case["answer"],
        }
        for case in json.loads(path.read_text(encoding="utf-8"))["cases"]
    ]


def load_multi_doc_questions(path: Path = MULTI_DOC_FIXTURE) -> list[dict]:
    """Multi-document questions (2-5 relevant docs each), scored separately from legacy 64."""
    return [
        {
            "case_id": case["case_id"],
            "split": case["split"],
            "question": case["question"],
            "scope": case["relevant"],
            "answers": case["answers"],
        }
        for case in json.loads(path.read_text(encoding="utf-8"))["cases"]
    ]


def load_format_samples(root: Path = FORMATS_FIXTURES) -> list[dict]:
    """Load the R2 multi-format sample manifest entries."""
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    return list(manifest["samples"])


def load_format_questions(root: Path = FORMATS_FIXTURES) -> list[dict]:
    """Load development (and any authored heldout) R2 format evaluation questions."""
    questions: list[dict] = []
    for filename in ("questions_dev.json", "questions_heldout.json"):
        path = root / filename
        if not path.is_file():
            continue
        payload = json.loads(path.read_text(encoding="utf-8"))
        for case in payload.get("cases", []):
            questions.append(
                {
                    "case_id": case["case_id"],
                    "split": case["split"],
                    "category": case["category"],
                    "question": case["question"],
                    "scope": [f"formats:{rel}" for rel in case["relevant"]],
                    "expected_pages": list(case.get("expected_pages") or []),
                    "span_mode": case["span_mode"],
                    "required_spans": list(case["required_spans"]),
                }
            )
    return questions


def select_prompt_evidences(
    question: str,
    ranked_evidences: list[EvidenceRef],
    *,
    rerank_enabled: bool,
    min_rerank_score: float,
    final_k: int,
    expand: Callable[[list[EvidenceRef]], list[EvidenceRef]] = list,
) -> list[EvidenceRef]:
    """Exact same post-rerank selection and fitting pipeline as RAGTool.

    ``expand`` puts parents in place of the chunks they are of."""
    selected = select_evidences(
        ranked_evidences,
        min_score=min_rerank_score if rerank_enabled else None,
        top_k=final_k,
    )
    if not selected:
        return []
    return fit_evidences(question, expand(selected))


def evaluate_multi_doc_prompt_hits(rows: list[dict]) -> dict:
    """Aggregate how many multi-doc cases get every required document into the prompt."""

    def _summarize(subset: list[dict]) -> dict:
        if not subset:
            return {
                "cases": 0,
                "all_docs_in_prompt": 0,
                "all_docs_in_prompt_rate": 0.0,
                "mean_doc_recall": 0.0,
            }
        complete = sum(1 for row in subset if row["all_docs_in_prompt"])
        recalls = [
            row["covered_doc_count"] / row["required_doc_count"]
            for row in subset
            if row["required_doc_count"] > 0
        ]
        return {
            "cases": len(subset),
            "all_docs_in_prompt": complete,
            "all_docs_in_prompt_rate": complete / len(subset),
            "mean_doc_recall": fmean(recalls) if recalls else 0.0,
        }

    overall = _summarize(rows)
    return {
        **overall,
        "by_split": {
            split: _summarize([row for row in rows if row["split"] == split])
            for split in sorted({row["split"] for row in rows})
        },
    }


def _token_counter(strategies: tuple[str, ...]) -> Callable[[str], int] | None:
    """What build_chunks needs for passage_v2; nothing else loads the model early."""
    if PASSAGE_V2_CHUNK_STRATEGY not in strategies:
        return None
    return LocalEmbeddingProvider().count_tokens


def _store_rows(db: Session, company_id: int, rows: list[tuple[int, dict]]) -> None:
    """Embed the chunks of all documents at once; _index_keywords adds the words."""
    if not rows:
        return
    embed_rows([row for _, row in rows], LocalEmbeddingProvider().embed_batch)
    for document_id, row in rows:
        add_chunk(
            db,
            document_id=document_id,
            company_id=company_id,
            **{**row, "keyword_tokenizer": None},
        )


def _index_corpus(
    db: Session,
    *,
    company_id: int,
    user_id: int,
    trap_documents: list[dict],
    strategies: tuple[str, ...] = (
        PARAGRAPH_CHUNK_STRATEGY,
        SLIDING_WINDOW_CHUNK_STRATEGY,
    ),
    register_versions: bool = True,
    compiled: bool = False,
) -> dict[str, int]:
    manifest = json.loads((CORPUS_ROOT / "manifest.json").read_text(encoding="utf-8"))
    sources = [
        (
            artifact["path"],
            (CORPUS_ROOT / artifact["path"]).read_text(encoding="utf-8"),
        )
        for artifact in manifest["artifacts"]
    ]
    volume_of: dict[str, str] = {}
    if compiled:
        sources, volume_of = compile_volumes(sources)
    # Trap documents exist only in this rolled-back transaction.
    sources += [(f"trap:{doc['key']}", doc["content"]) for doc in trap_documents]
    trap_by_path = {f"trap:{doc['key']}": doc for doc in trap_documents}
    document_ids: dict[str, int] = {}
    rows: list[tuple[int, dict]] = []
    count = _token_counter(strategies)
    for relative_path, content in sources:
        full_text, by_strategy = build_chunks(
            paragraph_groups(content),
            document_name=Path(relative_path).stem,
            file_type=".md",
            count=count,
        )
        document = Documents(
            uploaded_by_user_id=user_id,
            company_id=company_id,
            name=relative_path,
            content=full_text,
            source=f"evaluation:{relative_path}",
            file_type=".md",
            file_size=len(content.encode("utf-8")),
            sha256=hashlib.sha256(content.encode("utf-8")).hexdigest(),
            status="completed",
        )
        db.add(document)
        db.flush()
        document_ids[relative_path] = document.id
        if register_versions and relative_path in trap_by_path:
            trap = trap_by_path[relative_path]
            register_document_version(
                db,
                document=document,
                version_group=trap["group"],
                version_number=trap["version"],
                effective_from=date.fromisoformat(trap["effective_from"]),
            )
        wanted = {strategy: by_strategy[strategy] for strategy in strategies}
        rows += [(document.id, row) for row in chunk_rows(wanted, count=count)]
    _store_rows(db, company_id, rows)
    # Questions name the original files; each now lives inside a volume.
    document_ids.update(
        {path: document_ids[volume] for path, volume in volume_of.items()}
    )
    return document_ids


def _index_format_samples(
    db: Session,
    *,
    company_id: int,
    user_id: int,
    strategies: tuple[str, ...],
    formats_root: Path = FORMATS_FIXTURES,
) -> tuple[dict[str, int], list[str]]:
    """Index R2 format samples through the current file chunking pipeline.

    Unsupported formats are skipped and reported so their questions score 0 in
    the baseline rather than crashing evaluation.
    """
    document_ids: dict[str, int] = {}
    skipped: list[str] = []
    rows: list[tuple[int, dict]] = []
    count = _token_counter(strategies)
    for sample in load_format_samples(formats_root):
        rel = sample["path"]
        file_type = sample["file_type"].lower()
        key = f"formats:{rel}"
        if file_type not in {".md", ".txt", ".markdown", ".pdf", *HTML_EXTENSIONS}:
            skipped.append(rel)
            continue
        file_path = formats_root / rel
        raw_bytes = file_path.read_bytes()
        try:
            source = read_document_file(
                file_path, document_name=Path(rel).stem, as_blocks=count is not None
            )
            full_text, by_strategy = build_chunks(
                source.groups,
                document_name=Path(rel).stem,
                file_type=file_type,
                count=count,
                blocks=source.blocks,
            )
        except EmptyDocumentError:
            skipped.append(rel)
            continue
        document = Documents(
            uploaded_by_user_id=user_id,
            company_id=company_id,
            name=rel,
            content=full_text,
            source=f"evaluation:{key}",
            file_type=file_type,
            file_size=len(raw_bytes),
            sha256=hashlib.sha256(raw_bytes).hexdigest(),
            status="completed",
        )
        db.add(document)
        db.flush()
        document_ids[key] = document.id
        wanted = {strategy: by_strategy[strategy] for strategy in strategies}
        rows += [(document.id, row) for row in chunk_rows(wanted, count=count)]
    _store_rows(db, company_id, rows)
    return document_ids, skipped


def chunk_stats(db: Session, company_id: int, max_seq_length: int) -> dict:
    """Chunks per strategy, and how many the embedding model cannot read whole.

    Only passage_v2 stores the model's own token count, so only it has the latter.
    """
    rows = db.execute(
        select(
            DocumentChunk.chunk_strategy,
            func.count(),
            func.count().filter(DocumentChunk.token_count > max_seq_length),
        )
        .where(DocumentChunk.company_id == company_id)
        .group_by(DocumentChunk.chunk_strategy)
    ).all()
    return {
        strategy: {"chunks": total}
        | ({"truncated": over} if strategy == PASSAGE_V2_CHUNK_STRATEGY else {})
        for strategy, total, over in rows
    }


def answer_over_budget(question: str, sent: list) -> bool:
    """Whether the knowledge_answer context for ``sent`` exceeds its budget.

    Measured as agent.answer_context_manifest builds it: the answer's system
    prompt, the question and each sent chunk's words; the evaluation has no
    confirmed data facts.  Nothing sent means no answer call, so not over.
    """
    if not sent:
        return False
    build = build_context(
        KNOWLEDGE_ANSWER,
        {
            "system": get_prompt_registry().text("knowledge.answer_system"),
            "question": question,
            "evidences": [evidence.content for evidence in sent],
            "confirmed_facts": [],
        },
    )
    return not build.fits


def worst_case_hybrid_budget(
    question: str,
    sent: list[EvidenceRef],
    *,
    policy_id: str,
    confirmed_facts: tuple[str, ...] = WORST_CASE_CONFIRMED_FACTS,
    support_sentences: tuple[str, ...] = WORST_CASE_SUPPORT_SENTENCES,
) -> dict[str, int | bool]:
    """Check worst-case hybrid prompt & tool-result budgets (plan-rag.md 5.4).

    Measures three limits when ``sent`` is combined with 5 confirmed data facts,
    number rules and confirmed-fact rules:
    1. knowledge_answer prompt <= KNOWLEDGE_ANSWER available tokens (2976)
    2. support_check prompt <= SUPPORT available tokens (3488)
    3. rag_search tool result payload <= rag_search.max_result_tokens (8000)
    """
    if not sent:
        return {
            "answer_over_budget": False,
            "support_over_budget": False,
            "tool_result_over_budget": False,
            "any_over_budget": False,
            "answer_tokens": 0,
            "support_tokens": 0,
            "tool_result_tokens": 0,
        }
    registry = get_prompt_registry()
    answer_system = (
        registry.text("knowledge.answer_system")
        + registry.text("knowledge.number_rule")
        + registry.text("knowledge.confirmed_facts_rule")
    )
    answer_build = build_context(
        KNOWLEDGE_ANSWER,
        {
            "system": answer_system,
            "question": question,
            "evidences": [evidence.content for evidence in sent],
            "confirmed_facts": list(confirmed_facts),
        },
    )
    evidence_dicts = [evidence_payload(evidence) for evidence in sent]
    support_build = build_context(
        SUPPORT,
        {
            "system": support_system_prompt(has_confirmed_facts=True),
            "question": question,
            "sentences": list(support_sentences),
            "evidences": render_support_material(evidence_dicts),
            "confirmed_facts": list(confirmed_facts),
        },
    )
    system_prompt, user_prompt, allowed_chunk_ids = build_prompt(question, sent)
    tool_payload = {
        "status": "ready",
        "retrieval_policy_id": policy_id,
        "evidences": evidence_dicts,
        "system_prompt": system_prompt,
        "user_prompt": user_prompt,
        "allowed_chunk_ids": sorted(allowed_chunk_ids),
    }
    rag_def = default_registry().get("rag_search")
    tool_limit = rag_def.max_result_tokens if rag_def is not None else 8_000
    tool_tokens = result_tokens(tool_payload)
    answer_over = not answer_build.fits
    support_over = not support_build.fits
    tool_over = tool_tokens > tool_limit
    return {
        "answer_over_budget": answer_over,
        "support_over_budget": support_over,
        "tool_result_over_budget": tool_over,
        "any_over_budget": answer_over or support_over or tool_over,
        "answer_tokens": answer_build.tokens,
        "support_tokens": support_build.tokens,
        "tool_result_tokens": tool_tokens,
    }


def _pages_of(evidence: EvidenceRef) -> Sequence[int | None]:
    """Every page a citation of the evidence names; a parent may span several."""
    first = evidence.page_number
    if first is None:
        return [None]
    return range(first, ((evidence.meta or {}).get("page_end") or first) + 1)


def _index_keywords(db: Session, company_id: int, policy: RetrievalPolicy) -> None:
    """Rebuild the keyword index of the policy's own chunks with its tokenizer."""
    tokenizer = policy.keyword_tokenizer
    if not tokenizer:
        return
    chunks = db.execute(
        select(DocumentChunk.id, DocumentChunk.content).where(
            DocumentChunk.company_id == company_id,
            DocumentChunk.chunk_strategy.in_(policy.chunk_strategies),
        )
    ).all()
    for chunk_id, content in chunks:
        db.execute(
            update(DocumentChunk)
            .where(DocumentChunk.id == chunk_id)
            .values(search_vector=search_vector_expression(content, tokenizer))
        )
    db.flush()


def _evaluate_policy(
    db: Session,
    *,
    policy: RetrievalPolicy,
    questions: list[dict],
    multi_doc_questions: list[dict],
    trap_cases: list[dict],
    company_id: int,
    document_ids: dict[str, int],
    embedder: LocalEmbeddingProvider,
    reranker: LocalCrossEncoderReranker,
    final_k: int,
    candidate_k: int,
    min_retrieval_score: float,
    min_rerank_score: float,
    format_questions: list[dict] | None = None,
    parent_mode: Literal["off", "shared", "room"] = "off",
) -> dict:
    started = perf_counter()
    print(f"evaluating {policy.policy_id}", file=sys.stderr, flush=True)
    _index_keywords(db, company_id, policy)
    candidates: list[RankedRetrievalCase] = []
    finals: list[RankedRetrievalCase] = []
    answers: list[dict] = []
    prompt_answers: list[dict] = []
    prompt_chars: list[int] = []

    over_budget = 0
    hybrid_budget_checks: list[dict[str, int | bool]] = []

    def in_prompt(question: str, ranked_all: list[EvidenceRef]) -> list[EvidenceRef]:
        """What the model would really read: the steps RAGTool runs after reranking,
        with the words of an excerpted chunk, not its whole text (C8a)."""

        def expand(selected: list[EvidenceRef]) -> list[EvidenceRef]:
            if parent_mode == "off":
                return selected
            validity = resolve_validity_window(question, business_today())
            parents = retrieve_parents(db, selected, company_id, validity=validity)
            return expand_to_parents(selected, parents, mode=parent_mode)

        return select_prompt_evidences(
            question,
            ranked_all,
            rerank_enabled=policy.rerank_enabled,
            min_rerank_score=min_rerank_score,
            final_k=final_k,
            expand=expand,
        )

    def retrieve_ranked(
        question: str,
    ) -> tuple[list[EvidenceRef], list[EvidenceRef], list[EvidenceRef]]:
        evidences = retrieve_evidence(
            db,
            question,
            company_id,
            embedder,
            top_k=candidate_k,
            min_score=min_retrieval_score,
            chunk_strategies=policy.chunk_strategies,
            # The same code path as production, not the fixture's label.
            validity=resolve_validity_window(question, business_today()),
            keyword_tokenizer=policy.keyword_tokenizer,
            identifier_route=policy.identifier_route,
        )
        if policy.rerank_enabled:
            ranked_all = rerank_evidences(
                question, evidences, reranker, top_k=max(len(evidences), 1)
            )
        else:
            ranked_all = list(evidences)
        # Legacy final keeps top-K directly after reranking (no min-score or merge).
        return evidences, ranked_all, ranked_all[:final_k]

    for item in questions:
        relevant = frozenset(document_ids[path] for path in item["scope"])
        evidences, ranked_all, final = retrieve_ranked(item["question"])
        candidates.append(
            RankedRetrievalCase(
                item["case_id"],
                item["split"],
                relevant,
                [e.document_id for e in evidences],
            )
        )
        finals.append(
            RankedRetrievalCase(
                item["case_id"],
                item["split"],
                relevant,
                [e.document_id for e in final],
            )
        )
        if "answer" in item:
            answers.append(
                {
                    "case_id": item["case_id"],
                    "split": item["split"],
                    "found": any(item["answer"] in e.content for e in final),
                }
            )
            sent = in_prompt(item["question"], ranked_all)
            over_budget += answer_over_budget(item["question"], sent)
            hybrid_budget_checks.append(
                worst_case_hybrid_budget(
                    item["question"], sent, policy_id=policy.policy_id
                )
            )
            prompt_chars.append(sum(len(e.content) for e in sent))
            prompt_answers.append(
                {
                    "case_id": item["case_id"],
                    "split": item["split"],
                    "found": any(item["answer"] in e.content for e in sent),
                }
            )
    multi_doc_rows: list[dict] = []
    multi_doc_prompt_chars: list[int] = []
    multi_doc_over_budget = 0
    for item in multi_doc_questions:
        relevant = frozenset(document_ids[path] for path in item["scope"])
        _, ranked_all, _ = retrieve_ranked(item["question"])
        sent = in_prompt(item["question"], ranked_all)
        sent_docs = {e.document_id for e in sent}
        covered = relevant.intersection(sent_docs)
        multi_doc_over_budget += answer_over_budget(item["question"], sent)
        hybrid_budget_checks.append(
            worst_case_hybrid_budget(item["question"], sent, policy_id=policy.policy_id)
        )
        multi_doc_prompt_chars.append(sum(len(e.content) for e in sent))
        multi_doc_rows.append(
            {
                "case_id": item["case_id"],
                "split": item["split"],
                "required_doc_count": len(relevant),
                "covered_doc_count": len(covered),
                "all_docs_in_prompt": relevant.issubset(sent_docs),
            }
        )
    trap_rows = []
    for case in trap_cases:
        _, _, final = retrieve_ranked(case["question"])
        trap_rows.append(
            {
                "case_id": case["case_id"],
                "kind": case["kind"],
                "ranked": [e.document_id for e in final],
                "fresh": document_ids[f"trap:{case['fresh']}"],
                "stale": document_ids[f"trap:{case['stale']}"],
                "answer_found": any(case["answer"] in e.content for e in final),
            }
        )
    original_ids = {q["case_id"] for q in questions if "answer" not in q}
    candidate_ks = tuple(sorted({1, 3, 5, 10, candidate_k}))
    final_ks = tuple(sorted({1, 3, final_k}))
    multi_doc_summary = evaluate_multi_doc_prompt_hits(multi_doc_rows)
    multi_doc_summary["prompt_chars"] = (
        {
            "mean": round(fmean(multi_doc_prompt_chars)),
            "max": max(multi_doc_prompt_chars),
        }
        if multi_doc_prompt_chars
        else {"mean": 0, "max": 0}
    )
    multi_doc_summary["context_over_budget"] = multi_doc_over_budget
    format_summary: dict | None = None
    if format_questions:
        format_rows: list[dict] = []
        format_prompt_chars: list[int] = []
        format_over_budget = 0
        for item in format_questions:
            relevant_ids = frozenset(
                document_ids[path] for path in item["scope"] if path in document_ids
            )
            _, ranked_all, _ = retrieve_ranked(item["question"])
            sent = in_prompt(item["question"], ranked_all)
            format_over_budget += answer_over_budget(item["question"], sent)
            hybrid_budget_checks.append(
                worst_case_hybrid_budget(
                    item["question"], sent, policy_id=policy.policy_id
                )
            )
            format_prompt_chars.append(sum(len(e.content) for e in sent))
            sent_texts = [e.content for e in sent]
            same_hit = spans_matched(
                item["required_spans"], sent_texts, same_evidence=True
            )
            any_hit = spans_matched(
                item["required_spans"], sent_texts, same_evidence=False
            )
            primary_hit = same_hit if item["span_mode"] == "same_evidence" else any_hit
            expected_pages = item["expected_pages"]
            relevant_evidences = [
                (e.content, page)
                for e in sent
                if e.document_id in relevant_ids
                for page in _pages_of(e)
            ]
            matched_pages = span_evidence_pages(
                item["required_spans"],
                relevant_evidences,
                same_evidence=item["span_mode"] == "same_evidence",
            )
            format_rows.append(
                {
                    "case_id": item["case_id"],
                    "split": item["split"],
                    "category": item["category"],
                    "span_mode": item["span_mode"],
                    "spans_in_prompt": primary_hit,
                    "spans_same_evidence": same_hit,
                    "spans_any_prompt": any_hit,
                    "has_expected_pages": bool(expected_pages),
                    "page_correct": (
                        page_citation_matched(expected_pages, matched_pages)
                        if expected_pages
                        else None
                    ),
                }
            )
        format_summary = evaluate_format_retrieval(format_rows)
        format_summary["prompt_chars"] = (
            {
                "mean": round(fmean(format_prompt_chars)),
                "max": max(format_prompt_chars),
            }
            if format_prompt_chars
            else {"mean": 0, "max": 0}
        )
        format_summary["context_over_budget"] = format_over_budget

    hybrid_budget_summary = {
        "cases": len(hybrid_budget_checks),
        "answer_over_budget": sum(
            1 for check in hybrid_budget_checks if check["answer_over_budget"]
        ),
        "support_over_budget": sum(
            1 for check in hybrid_budget_checks if check["support_over_budget"]
        ),
        "tool_result_over_budget": sum(
            1 for check in hybrid_budget_checks if check["tool_result_over_budget"]
        ),
        "any_over_budget": sum(
            1 for check in hybrid_budget_checks if check["any_over_budget"]
        ),
        "max_answer_tokens": max(
            (int(check["answer_tokens"]) for check in hybrid_budget_checks), default=0
        ),
        "max_support_tokens": max(
            (int(check["support_tokens"]) for check in hybrid_budget_checks), default=0
        ),
        "max_tool_result_tokens": max(
            (int(check["tool_result_tokens"]) for check in hybrid_budget_checks),
            default=0,
        ),
    }

    policy_report = {
        "policy_id": policy.policy_id,
        "candidates": evaluate_ranked_retrieval(candidates, ks=candidate_ks),
        "final": evaluate_ranked_retrieval(finals, ks=final_ks),
        # The original 19 questions, comparable with the earlier baseline.
        "final_original_questions": evaluate_ranked_retrieval(
            [case for case in finals if case.case_id in original_ids], ks=final_ks
        ),
        "answer_found": answer_hit_rates(answers),
        "answer_in_prompt": answer_hit_rates(prompt_answers),
        "prompt_chars": {"mean": round(fmean(prompt_chars)), "max": max(prompt_chars)},
        # Answers whose knowledge_answer context would not fit its token budget.
        "context_over_budget": over_budget,
        "hybrid_worst_case_budget": hybrid_budget_summary,
        "version_traps": score_version_traps(trap_rows),
        "multi_doc": multi_doc_summary,
        "duration_ms": round((perf_counter() - started) * 1000),
    }
    if format_summary is not None:
        policy_report["formats"] = format_summary
    return policy_report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--policies",
        nargs="*",
        help="policy ids to run; default all",
    )
    parser.add_argument(
        "--compiled",
        action="store_true",
        help="bind the corpus into long volumes before indexing",
    )
    parser.add_argument(
        "--formats",
        nargs="?",
        const="all",
        choices=("all", "development", "heldout"),
        help="also index R2 multi-format samples and score their questions",
    )
    # RAG R8: values under measurement.  The model is shared by the process, so
    # each setting needs a run of its own.
    parser.add_argument("--passage-tokens", type=int)
    parser.add_argument("--max-seq-length", type=int)
    parser.add_argument("--overlap-sentences", type=int)
    parser.add_argument("--section-chars", type=int)
    parser.add_argument("--candidate-k", type=int, default=None)
    parser.add_argument("--final-k", type=int, default=None)
    args = parser.parse_args()
    for name, value in (
        ("PASSAGE_V2_MAX_TOKENS", args.passage_tokens),
        ("PASSAGE_V2_OVERLAP_SENTENCES", args.overlap_sentences),
        ("SECTION_MAX_CHARS", args.section_chars),
    ):
        if value is not None:
            setattr(ingestion, name, value)
    if args.max_seq_length is not None:
        _get_model().max_seq_length = args.max_seq_length
    selected = [
        policy
        for policy in POLICIES
        if not args.policies or policy.policy_id in args.policies
    ]
    if engine.url.database != EXPECTED_DATABASE:
        sys.exit(f"refusing to run outside {EXPECTED_DATABASE}")
    settings = get_settings()
    candidate_k = (
        args.candidate_k
        if args.candidate_k is not None
        else settings.rag_retrieval_top_k
    )
    final_k = args.final_k if args.final_k is not None else settings.rag_rerank_top_k
    questions = [*load_scoped_questions(FIXTURE_ROOT), *load_gold_questions()]
    multi_doc_questions = (
        load_multi_doc_questions() if MULTI_DOC_FIXTURE.is_file() else []
    )
    format_questions = (
        [
            question
            for question in load_format_questions()
            if args.formats in ("all", question["split"])
        ]
        if args.formats and (FORMATS_FIXTURES / "manifest.json").is_file()
        else []
    )
    traps = json.loads(TRAP_FIXTURE.read_text(encoding="utf-8"))
    connection = engine.connect()
    transaction = connection.begin()
    db = Session(bind=connection, join_transaction_mode="create_savepoint")
    try:
        user = User(name="retrieval-evaluation", api_key="retrieval-evaluation-key")
        company = Company(name="retrieval-evaluation")
        db.add_all([user, company])
        db.flush()
        set_tenant_scope(db, company.id)
        indexing_started = perf_counter()
        strategies = tuple(
            dict.fromkeys(
                strategy for policy in selected for strategy in policy.chunk_strategies
            )
        )
        if (
            settings.rag_parent_mode != "off"
            and PASSAGE_V2_CHUNK_STRATEGY in strategies
        ):
            strategies += (SECTION_CHUNK_STRATEGY,)
        document_ids = _index_corpus(
            db,
            company_id=company.id,
            user_id=user.id,
            trap_documents=traps["documents"],
            strategies=strategies,
            compiled=args.compiled,
        )
        skipped_format_samples: list[str] = []
        if args.formats:
            format_doc_ids, skipped_format_samples = _index_format_samples(
                db,
                company_id=company.id,
                user_id=user.id,
                strategies=strategies,
            )
            document_ids.update(format_doc_ids)
        indexing_ms = round((perf_counter() - indexing_started) * 1000)
        print(
            f"indexed {len(document_ids)} documents in {indexing_ms} ms",
            file=sys.stderr,
        )
        embedder = LocalEmbeddingProvider()
        reranker = LocalCrossEncoderReranker(settings.reranker_model)
        result = {
            "corpus_shape": "compiled_volumes" if args.compiled else "original",
            "corpus_documents": len(set(document_ids.values())),
            "questions": len(questions),
            "multi_doc_questions": len(multi_doc_questions),
            **(
                {
                    "format_questions": len(format_questions),
                    "skipped_format_samples": skipped_format_samples,
                }
                if args.formats
                else {}
            ),
            "splits": {
                split: sum(q["split"] == split for q in questions)
                for split in sorted({q["split"] for q in questions})
            },
            "embedding_model": LOCAL_EMBEDDING_MODEL_NAME,
            "reranker_model": settings.reranker_model,
            "candidate_k": candidate_k,
            "final_k": final_k,
            **(
                {"parent_mode": settings.rag_parent_mode}
                if settings.rag_parent_mode != "off"
                else {}
            ),
            "indexing_ms": indexing_ms,
            "passage_v2_settings": {
                "max_tokens": ingestion.PASSAGE_V2_MAX_TOKENS,
                "max_seq_length": _get_model().max_seq_length,
                "overlap_sentences": ingestion.PASSAGE_V2_OVERLAP_SENTENCES,
                "section_chars": ingestion.SECTION_MAX_CHARS,
            },
            "chunks": chunk_stats(db, company.id, _get_model().max_seq_length),
            "policies": [
                _evaluate_policy(
                    db,
                    policy=policy,
                    questions=questions,
                    multi_doc_questions=multi_doc_questions,
                    trap_cases=traps["cases"],
                    company_id=company.id,
                    document_ids=document_ids,
                    embedder=embedder,
                    reranker=reranker,
                    final_k=final_k,
                    candidate_k=candidate_k,
                    min_retrieval_score=settings.rag_retrieval_min_score,
                    min_rerank_score=settings.rag_rerank_min_score,
                    parent_mode=settings.rag_parent_mode,
                    format_questions=format_questions or None,
                )
                for policy in selected
            ],
        }
    finally:
        db.close()
        transaction.rollback()
        connection.close()
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
