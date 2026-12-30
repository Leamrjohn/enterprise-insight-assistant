"""可靠RAG引擎

核心流程：检索证据 → 组装Prompt → 调用模型 → 校验引用 → 判断是否充分
"""

import re
from dataclasses import dataclass, replace
from html import escape

from app.modules.runtime.context.compressors import excerpt
from app.modules.runtime.prompts import get_prompt_registry, inside_tag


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
            f'page="{evidence.page_number or "unknown"}" '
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


def _normalize_for_dedup(text: str) -> str:
    return re.sub(r"[\s\W_]+", "", text.lower())


def _is_near_duplicate(
    first: str, second: str, similarity_threshold: float = 0.85
) -> bool:
    norm_a = _normalize_for_dedup(first)
    norm_b = _normalize_for_dedup(second)
    if norm_a == norm_b:
        return True
    if not norm_a or not norm_b:
        return False
    if min(len(norm_a), len(norm_b)) >= 20 and (norm_a in norm_b or norm_b in norm_a):
        return True
    if len(norm_a) < 3 or len(norm_b) < 3:
        return False
    ngrams_a = {norm_a[i : i + 3] for i in range(len(norm_a) - 2)}
    ngrams_b = {norm_b[i : i + 3] for i in range(len(norm_b) - 2)}
    union = ngrams_a | ngrams_b
    return bool(union) and len(ngrams_a & ngrams_b) / len(union) >= similarity_threshold


def _merge_text_with_overlap(left: str, right: str, min_overlap: int = 10) -> str:
    left_s = left.rstrip()
    right_s = right.lstrip()
    if not left_s:
        return right_s
    if not right_s:
        return left_s
    if right_s in left_s:
        return left_s
    if left_s in right_s:
        return right_s
    max_len = min(len(left_s), len(right_s))
    for overlap in range(max_len, min_overlap - 1, -1):
        if left_s.endswith(right_s[:overlap]):
            return left_s + right_s[overlap:]
    return f"{left_s}\n{right_s}"


def _are_adjacent(first: EvidenceRef, second: EvidenceRef) -> bool:
    if first.document_id != second.document_id:
        return False
    if (
        first.version_number is not None
        and second.version_number is not None
        and first.version_number != second.version_number
    ):
        return False
    if (
        first.paragraph_start is not None
        and first.paragraph_end is not None
        and second.paragraph_start is not None
        and second.paragraph_end is not None
    ):
        if (
            first.page_number is not None
            and second.page_number is not None
            and not (0 <= second.page_number - first.page_number <= 1)
        ):
            return False
        # Require strictly advancing paragraph_start so identical stub ranges do not merge.
        return first.paragraph_start < second.paragraph_start <= first.paragraph_end + 1
    if first.page_number is not None and second.page_number is not None:
        return second.page_number == first.page_number + 1
    return False


def deduplicate_and_merge_evidences(
    evidences: list[EvidenceRef],
    *,
    similarity_threshold: float = 0.85,
    max_merged_chars: int = EVIDENCE_MAX_CHARS,
) -> list[EvidenceRef]:
    """Deduplicate near-identical chunks and merge adjacent chunks per document.

    Always keeps the highest-scoring representative's ``chunk_id`` and source
    metadata so downstream citation validation stays intact.
    """
    if len(evidences) <= 1:
        return list(evidences)
    by_score = sorted(evidences, key=_evidence_score, reverse=True)
    unique: list[EvidenceRef] = []
    for candidate in by_score:
        if any(
            _is_near_duplicate(kept.content, candidate.content, similarity_threshold)
            for kept in unique
        ):
            continue
        unique.append(candidate)

    by_doc_version: dict[tuple[int, int | None], list[EvidenceRef]] = {}
    for item in unique:
        by_doc_version.setdefault((item.document_id, item.version_number), []).append(
            item
        )

    merged_all: list[EvidenceRef] = []
    for items in by_doc_version.values():
        ordered = sorted(
            items,
            key=lambda e: (
                e.page_number if e.page_number is not None else -1,
                e.paragraph_start if e.paragraph_start is not None else -1,
                e.chunk_id,
            ),
        )
        runs: list[list[EvidenceRef]] = [[ordered[0]]]
        run_len = len(ordered[0].content)
        for item in ordered[1:]:
            combined = _merge_text_with_overlap(runs[-1][-1].content, item.content)
            extra = len(combined) - len(runs[-1][-1].content)
            if (
                _are_adjacent(runs[-1][-1], item)
                and run_len + extra <= max_merged_chars
            ):
                runs[-1].append(item)
                run_len += extra
            else:
                runs.append([item])
                run_len = len(item.content)

        for run in runs:
            if len(run) == 1:
                merged_all.append(run[0])
                continue
            representative = max(run, key=_evidence_score)
            content = run[0].content
            for item in run[1:]:
                content = _merge_text_with_overlap(content, item.content)
            starts = [e.paragraph_start for e in run if e.paragraph_start is not None]
            ends = [e.paragraph_end for e in run if e.paragraph_end is not None]
            merged_all.append(
                replace(
                    representative,
                    content=content,
                    paragraph_start=min(starts)
                    if starts
                    else representative.paragraph_start,
                    paragraph_end=max(ends) if ends else representative.paragraph_end,
                )
            )
    return sorted(merged_all, key=_evidence_score, reverse=True)


def select_evidences(
    evidences: list[EvidenceRef],
    *,
    min_score: float | None,
    top_k: int,
) -> list[EvidenceRef]:
    """Filter irrelevant chunks (when ``min_score`` is given), dedup/merge, and cap at ``top_k``."""
    if top_k <= 0:
        raise ValueError("top_k must be positive")
    selected = (
        keep_relevant(evidences, min_score)
        if min_score is not None
        else list(evidences)
    )
    selected = deduplicate_and_merge_evidences(selected)
    return selected[:top_k]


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
