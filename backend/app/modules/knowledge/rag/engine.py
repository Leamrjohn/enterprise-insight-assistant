"""可靠RAG引擎

核心流程：检索证据 → 组装Prompt → 调用模型 → 校验引用 → 判断是否充分
"""

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, replace
from html import escape
from itertools import groupby
from typing import Any, Literal

from app.modules.runtime.context.compressors import excerpt
from app.modules.runtime.prompts import get_prompt_registry, inside_tag
from app.modules.runtime.tools.result_size import result_tokens
from app.utils.document_chunk import LIST_ITEM


@dataclass
class EvidenceRef:
    """一条证据引用"""

    chunk_id: int
    document_id: int
    content: str
    score: float = 0.0  # 向量召回分数
    rerank_score: float | None = None  # CrossEncoder 相关性分数
    document_name: str | None = None
    document_type: str | None = None
    page_number: int | None = None
    paragraph_start: int | None = None
    paragraph_end: int | None = None
    chunk_strategy: str | None = None
    retrieval_strategies: tuple[str, ...] = ()
    effective_from: str | None = None
    effective_to: str | None = None
    applies_to: str | None = None
    version_number: int | None = None
    document_sha256: str | None = None
    content_sha256: str | None = None  # of the whole chunk, also when excerpted
    meta: dict[str, Any] | None = None  # a stored ChunkMeta
    # For a parent: the chunks the search found, which it stands in for.
    matched_chunk_ids: tuple[int, ...] = ()


@dataclass
class RAGResult:
    """RAG 处理结果"""

    answer: str
    evidence_used: list[EvidenceRef]
    is_sufficient: bool
    rejection_reason: str | None = None


def _validity_attributes(evidence: EvidenceRef) -> str:
    """Registered validity for the model; absent when nothing was registered."""
    attributes = ""
    if evidence.effective_from is not None:
        attributes += f' valid_from="{evidence.effective_from}"'
        attributes += f' valid_to="{evidence.effective_to or "至今"}"'
    if evidence.applies_to:
        attributes += f' applies_to="{escape(evidence.applies_to)}"'
    return attributes


def _pages(evidence: EvidenceRef) -> str | int:
    first, last = evidence.page_number, (evidence.meta or {}).get("page_end")
    if first and last and last != first:
        return f"{first}-{last}"
    return first or "unknown"


MAX_HEADING_CHARS = 40
# For all headings of one evidence.  Six evidences with 2700 characters of the densest
# text in the corpus take about 6600 of a tool result's 8000 tokens without headings.
MAX_HEADING_PATH_TOKENS = 64


def _shown_headings(heading_path: Sequence[str]) -> list[str]:
    """The headings as returned; "…" stands for what was cut, outer headings first.

    A document may call any line a heading; a result too long is refused whole.
    """
    headings = [
        heading
        if len(heading) <= MAX_HEADING_CHARS
        else f"{heading[:MAX_HEADING_CHARS]}…"
        for heading in heading_path
    ]
    shown = headings
    while len(headings) > 1 and result_tokens(shown) > MAX_HEADING_PATH_TOKENS:
        headings = headings[1:]
        shown = ["…", *headings]
    return shown


def evidence_payload(evidence: EvidenceRef) -> dict[str, Any]:
    """One evidence as rag_search returns it."""
    meta = evidence.meta or {}
    headings = _shown_headings(meta.get("heading_path", ()))
    return {
        "chunk_id": evidence.chunk_id,
        "document_id": evidence.document_id,
        "content": evidence.content,
        "document_name": evidence.document_name,
        "document_type": evidence.document_type,
        "page_number": evidence.page_number,
        "paragraph_start": evidence.paragraph_start,
        "paragraph_end": evidence.paragraph_end,
        "score": evidence.score,
        "rerank_score": evidence.rerank_score,
        "chunk_strategy": evidence.chunk_strategy,
        "retrieval_strategies": list(evidence.retrieval_strategies),
        "effective_from": evidence.effective_from,
        "effective_to": evidence.effective_to,
        "applies_to": evidence.applies_to,
        # W2-2: what the report's citation freezes.
        "source": {
            "document_name": evidence.document_name,
            "version_number": evidence.version_number,
            "page_number": evidence.page_number,
            "effective_from": evidence.effective_from,
            "effective_to": evidence.effective_to,
            "document_sha256": evidence.document_sha256,
            "content_sha256": evidence.content_sha256,
            **{key: meta[key] for key in ("page_end", "ocr") if meta.get(key)},
            **({"heading_path": headings} if headings else {}),
        },
        **(
            {"matched_chunk_ids": list(evidence.matched_chunk_ids)}
            if evidence.matched_chunk_ids
            else {}
        ),
    }


EVIDENCE_MAX_CHARS = 3000
# Less room than this is not worth an excerpt.
MIN_EXCERPT_CHARS = 40


def fit_evidences(
    question: str, evidences: list[EvidenceRef], max_chars: int = EVIDENCE_MAX_CHARS
) -> list[EvidenceRef]:
    """The evidences the answer reads, best first, within ``max_chars``.

    The best one is always whole.  C7: one that no longer fits is cut to the
    sentences about the question (compressors.excerpt) instead of being
    dropped with everything after it.  Fitting the result again changes
    nothing, so build_prompt can be given it.
    """
    if max_chars <= 0:
        raise ValueError("max_chars must be positive")
    sorted_evidences = sorted(
        evidences,
        key=lambda evidence: (
            evidence.rerank_score
            if evidence.rerank_score is not None
            else evidence.score
        ),
        reverse=True,
    )
    selected: list[EvidenceRef] = []
    total_chars = 0
    for evidence in sorted_evidences:
        if not selected or total_chars + len(evidence.content) <= max_chars:
            selected.append(evidence)
            total_chars += len(evidence.content)
            continue
        room = max_chars - total_chars
        if room < MIN_EXCERPT_CHARS:
            break
        text = excerpt(evidence.content, question, room)
        if text is not None:
            selected.append(replace(evidence, content=text))
            total_chars += len(text)
    return selected


def build_prompt(
    question: str, evidences: list[EvidenceRef], max_chars: int = EVIDENCE_MAX_CHARS
) -> tuple[str, str, set[int]]:
    """返回 (system_prompt, user_prompt, allowed_chunk_ids)。"""
    selected = fit_evidences(question, evidences, max_chars)
    context = "\n\n".join(
        (
            f'<evidence chunk_id="{evidence.chunk_id}" '
            f'document="{escape(evidence.document_name or "unknown")}" '
            f'type="{evidence.document_type or "unknown"}" '
            f'page="{_pages(evidence)}" '
            f'paragraphs="{evidence.paragraph_start or "unknown"}-{evidence.paragraph_end or "unknown"}"'
            f"{_validity_attributes(evidence)}>\n"
            f"{inside_tag('evidence', evidence.content)}\n</evidence>"
        )
        for evidence in selected
    )
    system_prompt = get_prompt_registry().text("knowledge.answer_system")
    user_prompt = f"""资料：
{context}
问题：
<question>
{inside_tag("question", question)}
</question>
要求：
1. answer 只能基于提供的资料回答。
2. citations 必须列出支撑答案的 chunk_id。
3. citations 只能使用资料中出现的 chunk_id。"""
    return system_prompt, user_prompt, {e.chunk_id for e in selected}


def keep_relevant(evidences: list[EvidenceRef], min_score: float) -> list[EvidenceRef]:
    """Drop chunks the reranker considers irrelevant.

    Its scores are close to 0 or 1, so one good chunk among unrelated ones is a
    normal result; averaging them would refuse a question that has its answer.
    """
    return [e for e in evidences if (e.rerank_score or 0.0) >= min_score]


def _evidence_score(evidence: EvidenceRef) -> float:
    return (
        evidence.rerank_score if evidence.rerank_score is not None else evidence.score
    )


_DEDUP_SPACE = re.compile(r"\s+")
# #494: punctuation touching a digit is part of the figure (1.5%, -3%, | 1 | 23 |).
_DEDUP_PUNCT = re.compile(r"(?<!\d)[\W_](?!\d)")


def _normalize_for_dedup(text: str) -> str:
    text = _DEDUP_SPACE.sub("", unicodedata.normalize("NFKC", text).lower())
    return _DEDUP_PUNCT.sub("", text)


def _contained(short: str, long: str) -> bool:
    """``short`` appears in ``long`` without cutting a number (华东1 is not in 华东12)."""
    start = long.find(short)
    while start != -1:
        end = start + len(short)
        cuts_before = start and long[start - 1].isdigit() and short[0].isdigit()
        cuts_after = end < len(long) and long[end].isdigit() and short[-1].isdigit()
        if not cuts_before and not cuts_after:
            return True
        start = long.find(short, start + 1)
    return False


def deduplicate_evidences(
    evidences: list[EvidenceRef],
    *,
    preserve_order: bool = False,
) -> list[EvidenceRef]:
    """Drop chunks identical to or contained in an earlier chunk of the same
    ``(document_id, version_number)``.

    Never deduplicates across different documents or different versions.
    When ``preserve_order`` is True (degraded or non-reranked retrieval),
    the caller's input order is preserved instead of sorting by score.
    """
    if len(evidences) <= 1:
        return list(evidences)
    ordered = (
        list(evidences)
        if preserve_order
        else sorted(evidences, key=_evidence_score, reverse=True)
    )
    kept: list[EvidenceRef] = []
    seen_by_doc_version: dict[tuple[int, int | None], list[str]] = {}
    for candidate in ordered:
        key = (candidate.document_id, candidate.version_number)
        norm = _normalize_for_dedup(candidate.content)
        existing = seen_by_doc_version.setdefault(key, [])
        if any(
            norm == prev or (bool(norm) and _contained(norm, prev)) for prev in existing
        ):
            continue
        existing.append(norm)
        kept.append(candidate)
    return kept


def select_evidences(
    evidences: list[EvidenceRef],
    *,
    min_score: float | None,
    top_k: int,
) -> list[EvidenceRef]:
    """Filter irrelevant chunks (when ``min_score`` is given), dedup within each
    document/version, and cap at ``top_k``."""
    if top_k <= 0:
        raise ValueError("top_k must be positive")
    if min_score is not None:
        filtered = keep_relevant(evidences, min_score)
        deduped = deduplicate_evidences(filtered, preserve_order=False)
    else:
        deduped = deduplicate_evidences(evidences, preserve_order=True)
    return deduped[:top_k]


def check_sufficiency(
    evidences: list[EvidenceRef],
    question: str = "",
    min_evidences: int = 1,
    min_avg_score: float = 0.5,
) -> bool:
    """判断证据是否充分

    参数：
        evidences: 检索到的证据列表
        min_evidences: 最少需要几条证据
        min_avg_score: 证据的平均重排相关性最低门槛
    """
    if len(evidences) < min_evidences:
        return False
    avg_score = sum(
        evidence.rerank_score if evidence.rerank_score is not None else evidence.score
        for evidence in evidences
    ) / len(evidences)
    return not avg_score < min_avg_score


# Below EVIDENCE_MAX_CHARS, so that fit_evidences keeps every filled parent whole
# and five confirmed facts still fit in the answer's prompt.
PARENT_FILL_MAX_CHARS = 2700


def _is_cut(child: EvidenceRef, parent: EvidenceRef) -> bool:
    """Whether the child holds only a part of a table or list its parent has."""
    held, whole = child.meta or {}, parent.meta or {}
    kinds = held.get("block_types", ())
    rows = {t["table"]: (t["row_start"], t["row_end"]) for t in whole.get("tables", ())}
    if any(
        rows.get(t["table"]) != (t["row_start"], t["row_end"])
        for t in held.get("tables", ())
    ):
        return True
    # A row too long for its column names was rewritten as "column：value" pairs.
    if "table" in kinds and "\n|" not in child.content:
        return True
    if "list" not in kinds:
        return False
    # The first line of each is its label.
    lines = child.content.split("\n")[1:]
    for is_list, run in groupby(
        parent.content.split("\n")[1:],
        key=lambda line: bool(LIST_ITEM.match(line)) or line[:1].isspace(),
    ):
        items = list(run)
        text = "\n".join(items)
        if (
            is_list
            and any(line and line in text for line in lines)
            and not set(items) <= set(lines)
        ):
            return True
    return False


def expand_to_parents(
    evidences: list[EvidenceRef],
    parents: dict[int, EvidenceRef],
    *,
    mode: Literal["shared", "room"],
    max_chars: int = PARENT_FILL_MAX_CHARS,
) -> list[EvidenceRef]:
    """Let whole sections stand in for their chunks while all fit in ``max_chars``.

    ``parents`` is by chunk id.  The best chunks choose first; one whose parent
    has no room stays as it is.  "room" fills whatever fits, "shared" only a
    parent of two found chunks or of a table or list that was cut.
    """
    free = max_chars - sum(len(evidence.content) for evidence in evidences)
    if free <= 0:
        return evidences
    found: dict[int, list[EvidenceRef]] = {}
    for evidence in sorted(evidences, key=_evidence_score, reverse=True):
        if evidence.chunk_id in parents:
            found.setdefault(parents[evidence.chunk_id].chunk_id, []).append(evidence)
    stand_in: dict[int, EvidenceRef] = {}
    for children in found.values():
        best = children[0]
        parent = parents[best.chunk_id]
        added = len(parent.content) - sum(len(child.content) for child in children)
        if added > free or (
            mode == "shared" and len(children) == 1 and not _is_cut(best, parent)
        ):
            continue
        free -= added
        parent = replace(
            parent,
            score=max(child.score for child in children),
            rerank_score=best.rerank_score,
            retrieval_strategies=tuple(
                dict.fromkeys(
                    s for child in children for s in child.retrieval_strategies
                )
            ),
            matched_chunk_ids=tuple(child.chunk_id for child in children),
        )
        stand_in.update((child.chunk_id, parent) for child in children)
    kept = [stand_in.get(evidence.chunk_id, evidence) for evidence in evidences]
    return list({evidence.chunk_id: evidence for evidence in kept}.values())
