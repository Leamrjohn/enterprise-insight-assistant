"""Deterministic metrics for a fixed, permission-safe retrieval evaluation set."""

from dataclasses import dataclass


@dataclass(frozen=True)
class RetrievalEvaluationCase:
    case_id: str
    expected_chunk_ids: set[int]
    retrieved_chunk_ids: set[int]
    result_status: str
    citation_chunk_ids: set[int]
    expected_refusal: bool = False


@dataclass(frozen=True)
class RetrievalEvaluationMetrics:
    cases: int
    case_hit_rate: float
    chunk_recall: float
    chunk_precision: float
    citation_in_retrieval_rate: float
    refusal_accuracy: float


def evaluate_retrieval(
    cases: list[RetrievalEvaluationCase],
) -> RetrievalEvaluationMetrics:
    """Score retrieval output without inferring any business facts or quality claims."""
    if not cases:
        raise ValueError("at least one evaluation case is required")
    case_hits = 0
    expected_chunks = 0
    retrieved_chunks = 0
    matched_chunks = 0
    citation_total = 0
    citation_valid = 0
    refusal_correct = 0
    for case in cases:
        if (
            case.expected_chunk_ids
            and case.expected_chunk_ids & case.retrieved_chunk_ids
        ):
            case_hits += 1
        expected_chunks += len(case.expected_chunk_ids)
        retrieved_chunks += len(case.retrieved_chunk_ids)
        matched_chunks += len(case.expected_chunk_ids & case.retrieved_chunk_ids)
        citation_total += len(case.citation_chunk_ids)
        citation_valid += len(case.citation_chunk_ids & case.retrieved_chunk_ids)
        refused = case.result_status == "insufficient_evidence"
        refusal_correct += int(refused == case.expected_refusal)
    return RetrievalEvaluationMetrics(
        cases=len(cases),
        case_hit_rate=case_hits / len(cases),
        chunk_recall=(matched_chunks / expected_chunks if expected_chunks else 1.0),
        chunk_precision=(
            matched_chunks / retrieved_chunks if retrieved_chunks else 1.0
        ),
        citation_in_retrieval_rate=(
            citation_valid / citation_total if citation_total else 1.0
        ),
        refusal_accuracy=refusal_correct / len(cases),
    )


@dataclass(frozen=True)
class RankedRetrievalCase:
    """One question with document-level relevance and the ranked document ids returned."""

    case_id: str
    split: str
    relevant_document_ids: frozenset[int]
    ranked_document_ids: list[int]


def _dedupe(ids: list[int]) -> list[int]:
    # Several chunks of one document must not inflate its rank or recall.
    return list(dict.fromkeys(ids))


def _aggregate(cases: list[RankedRetrievalCase], ks: tuple[int, ...]) -> dict:
    totals: dict[str, float] = {f"hit_at_{k}": 0.0 for k in ks}
    totals.update({f"recall_at_{k}": 0.0 for k in ks})
    totals["mrr"] = 0.0
    for case in cases:
        ranked = _dedupe(case.ranked_document_ids)
        relevant = case.relevant_document_ids
        for k in ks:
            found = relevant.intersection(ranked[:k])
            totals[f"hit_at_{k}"] += 1.0 if found else 0.0
            totals[f"recall_at_{k}"] += len(found) / len(relevant)
        first = next(
            (rank for rank, doc in enumerate(ranked, start=1) if doc in relevant),
            None,
        )
        totals["mrr"] += 1.0 / first if first else 0.0
    count = len(cases)
    return {"cases": count, **{name: value / count for name, value in totals.items()}}


def evaluate_ranked_retrieval(
    cases: list[RankedRetrievalCase], *, ks: tuple[int, ...]
) -> dict:
    """Hit@k, Recall@k and MRR at document level, overall and per split."""
    if not cases or not ks:
        raise ValueError("ranked retrieval evaluation requires cases and k values")
    if any(not case.relevant_document_ids for case in cases):
        raise ValueError("every ranked retrieval case needs relevant documents")
    max_k = max(ks)
    splits = sorted({case.split for case in cases})
    return {
        "overall": _aggregate(cases, ks),
        "by_split": {
            split: _aggregate([c for c in cases if c.split == split], ks)
            for split in splits
        },
        "misses_at_max_k": [
            case.case_id
            for case in cases
            if not case.relevant_document_ids.intersection(
                _dedupe(case.ranked_document_ids)[:max_k]
            )
        ],
    }


def answer_hit_rates(rows: list[dict]) -> dict:
    """Share of questions whose answer text appears in a final retrieved chunk."""

    def rate(subset: list[dict]) -> float | None:
        return sum(r["found"] for r in subset) / len(subset) if subset else None

    return {
        "cases": len(rows),
        "rate": rate(rows),
        "by_split": {
            split: rate([r for r in rows if r["split"] == split])
            for split in sorted({r["split"] for r in rows})
        },
        "misses": [r["case_id"] for r in rows if not r["found"]],
    }


def score_version_traps(rows: list[dict]) -> dict:
    """How often retrieval hands the model a version that does not apply."""

    def summary(subset: list[dict]) -> dict | None:
        if not subset:
            return None
        return {
            "cases": len(subset),
            "right_version_first": sum(
                bool(r["ranked"]) and r["ranked"][0] == r["fresh"] for r in subset
            ),
            "wrong_version_retrieved": sum(r["stale"] in r["ranked"] for r in subset),
            "wrong_version_above_right": sum(
                r["stale"] in r["ranked"]
                and (
                    r["fresh"] not in r["ranked"]
                    or r["ranked"].index(r["stale"]) < r["ranked"].index(r["fresh"])
                )
                for r in subset
            ),
            "answer_found": sum(r["answer_found"] for r in subset),
        }

    return {
        "overall": summary(rows),
        "by_kind": {
            kind: summary([r for r in rows if r["kind"] == kind])
            for kind in sorted({r["kind"] for r in rows})
        },
    }


def spans_matched(
    required_spans: list[str],
    evidence_texts: list[str],
    *,
    same_evidence: bool,
) -> bool:
    """Whether all required spans appear in one evidence or across the prompt."""
    if not required_spans or not evidence_texts:
        return False
    if same_evidence:
        return any(
            all(span in text for span in required_spans) for text in evidence_texts
        )
    return all(any(span in text for text in evidence_texts) for span in required_spans)


def span_evidence_pages(
    required_spans: list[str],
    evidences: list[tuple[str, int | None]],
    *,
    same_evidence: bool,
) -> list[int | None]:
    """Page numbers of evidences that actually contain required_spans.

    With ``same_evidence=True``, only an evidence carrying every required span
    contributes its page number; otherwise any evidence carrying at least one
    required span contributes.  An empty return causes ``page_citation_matched``
    to mark expected pages as missed.
    """
    if not required_spans or not evidences:
        return []
    if same_evidence:
        return [
            page
            for text, page in evidences
            if all(span in text for span in required_spans)
        ]
    return [
        page for text, page in evidences if any(span in text for span in required_spans)
    ]


def page_citation_matched(
    expected_pages: list[int], evidence_pages: list[int | None]
) -> bool:
    """Whether every expected page is represented among cited evidence pages."""
    if not expected_pages:
        return True
    present = {page for page in evidence_pages if page is not None}
    return set(expected_pages).issubset(present)


def evaluate_format_retrieval(rows: list[dict]) -> dict:
    """Aggregate required-span hits (same-evidence & prompt-wide) and page accuracy."""

    def _summarize(subset: list[dict]) -> dict:
        total = len(subset)
        if not total:
            return {
                "cases": 0,
                "spans_in_prompt": 0,
                "spans_in_prompt_rate": 0.0,
                "same_evidence_hits": 0,
                "same_evidence_rate": 0.0,
                "any_prompt_hits": 0,
                "any_prompt_rate": 0.0,
                "page_cases": 0,
                "page_correct": 0,
                "page_accuracy": None,
            }
        spans_hits = sum(1 for row in subset if row["spans_in_prompt"])
        same_hits = sum(1 for row in subset if row["spans_same_evidence"])
        any_hits = sum(1 for row in subset if row["spans_any_prompt"])
        page_rows = [row for row in subset if row["has_expected_pages"]]
        page_ok = sum(1 for row in page_rows if row["page_correct"])
        return {
            "cases": total,
            "spans_in_prompt": spans_hits,
            "spans_in_prompt_rate": spans_hits / total,
            "same_evidence_hits": same_hits,
            "same_evidence_rate": same_hits / total,
            "any_prompt_hits": any_hits,
            "any_prompt_rate": any_hits / total,
            "page_cases": len(page_rows),
            "page_correct": page_ok,
            "page_accuracy": (page_ok / len(page_rows)) if page_rows else None,
        }

    return {
        "overall": _summarize(rows),
        "by_split": {
            split: _summarize([row for row in rows if row["split"] == split])
            for split in sorted({row["split"] for row in rows})
        },
        "by_category": {
            category: _summarize([row for row in rows if row["category"] == category])
            for category in sorted({row["category"] for row in rows})
        },
        "misses": [row["case_id"] for row in rows if not row["spans_in_prompt"]],
        "page_misses": [
            row["case_id"]
            for row in rows
            if row["has_expected_pages"] and not row["page_correct"]
        ],
    }
