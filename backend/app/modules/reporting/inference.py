"""W2-3: the causes and open questions a model writes about facts code has stated.

The model only proposes.  Code checks every reference and number, gives the ids, and
caps how well supported a cause may be called; the evidence review can only lower it.
"""

import logging
from typing import Any

from app.modules.reporting.citation_patterns import has_citation
from app.modules.reporting.composer import (
    UNVERIFIED_LIMITATION,
    summary_text,
    with_hypotheses,
)
from app.modules.reporting.numeric_validation import numbers_backed_by
from app.modules.reporting.object_check import misplaced_figures
from app.modules.reporting.placeholders import Figures, check_text, read_quantities
from app.modules.reporting.schemas import (
    QUANTITY,
    FinalAnalysisReport,
    Hypothesis,
    Recommendation,
)
from app.modules.reporting.semantic_review import InferenceReview
from app.modules.runtime.context_budget import DERIVED_FACT_PREFIX
from pydantic import BaseModel, ConfigDict, Field, ValidationError

logger = logging.getLogger(__name__)

MAX_ITEMS = 3
_LEVELS = ("low", "medium", "high")


class _Draft(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)


class HypothesisDraft(_Draft):
    ref: str = ""
    statement: str = Field(min_length=1, max_length=200)
    reasoning: str = Field(min_length=1, max_length=300)
    fact_ids: list[str] = Field(min_length=1)
    citation_chunk_ids: list[int] = Field(default_factory=list)


class DirectionDraft(_Draft):
    action: str = Field(min_length=1, max_length=200)
    rationale: str = Field(min_length=1, max_length=200)
    method: str = Field(min_length=1, max_length=200)
    basis: list[str] = Field(min_length=1)


class InferenceDraft(BaseModel):
    # Items are checked one by one, so one bad item does not cost the others.
    hypotheses: list[Any] = Field(default_factory=list)
    directions: list[Any] = Field(default_factory=list)


def attach_inferences(
    report: FinalAnalysisReport,
    draft: InferenceDraft,
    figures: Figures | None = None,
) -> FinalAnalysisReport:
    """The report with the drafts that hold up, all of them unverified so far.

    Checked one by one: a direction the report would refuse must not cost the
    report, only itself.
    """
    facts = {fact.fact_id: fact.statement for fact in report.confirmed_facts}
    excerpts = {c.chunk_id: c.excerpt for c in report.document_citations}
    hypotheses: list[Hypothesis] = []
    ids_by_ref: dict[str, str] = {}
    for raw in draft.hypotheses[:MAX_ITEMS]:
        try:
            item = HypothesisDraft.model_validate(raw)
        except ValidationError:
            continue
        if (
            not set(item.fact_ids) <= facts.keys()
            or not set(item.citation_chunk_ids) <= excerpts.keys()
        ):
            continue
        # Only what it refers to may vouch for its numbers.
        passages = [excerpts[chunk_id] for chunk_id in item.citation_chunk_ids]
        sources = [facts[fact_id] for fact_id in item.fact_ids] + passages
        if figures is not None:
            own = figures.of(item.fact_ids)
            quantities = [
                quantity
                for text in [
                    *passages,
                    *(t for cell in own.texts.values() for t in cell),
                ]
                for quantity in read_quantities(text)
            ]
            item.statement, bad = check_text(item.statement, own.values, quantities)
            item.reasoning, worse = check_text(item.reasoning, own.values, quantities)
            if bad or worse:
                continue
            sources += own.values.values()
        text = f"{item.statement} {item.reasoning}"
        if has_citation(text) or not _numbers_backed(text, sources):
            continue
        computed = [
            facts[fact_id]
            for fact_id in item.fact_ids
            if fact_id.startswith(DERIVED_FACT_PREFIX)
        ]
        if misplaced_figures(text, report.data_evidence, [*passages, *computed]):
            continue
        hypothesis_id = f"inference-{len(hypotheses) + 1}"
        if item.ref:
            ids_by_ref[item.ref] = hypothesis_id
        hypotheses.append(
            Hypothesis(
                hypothesis_id=hypothesis_id,
                statement=_one_line(item.statement),
                reasoning=_one_line(item.reasoning),
                related_fact_ids=list(dict.fromkeys(item.fact_ids)),
                citation_chunk_ids=list(dict.fromkeys(item.citation_chunk_ids)),
                support_level="low",
                unverified=True,
            )
        )
    directions: list[Recommendation] = []
    for raw in draft.directions[:MAX_ITEMS] if hypotheses else []:
        try:
            item = DirectionDraft.model_validate(raw)
            if not set(item.basis) <= facts.keys() | ids_by_ref.keys() or has_citation(
                f"{item.action} {item.rationale} {item.method}"
            ):
                continue
            directions.append(
                Recommendation(
                    recommendation_id=f"direction-{len(directions) + 1}",
                    kind="direction",
                    priority="medium",
                    action=_one_line(item.action),
                    rationale=_one_line(item.rationale),
                    verification_metric=_one_line(item.method),
                    basis_fact_ids=[ref for ref in item.basis if ref in facts],
                    basis_hypothesis_ids=[
                        ids_by_ref[ref] for ref in item.basis if ref not in facts
                    ],
                )
            )
        except ValidationError:
            continue
    logger.info(
        "Inferences checked",
        extra={
            "hypotheses_proposed": len(draft.hypotheses),
            "hypotheses_kept": len(hypotheses),
            "directions_proposed": len(draft.directions),
            "directions_kept": len(directions),
        },
    )
    return report.model_copy(
        update={"hypotheses": hypotheses, "recommendations": directions}
    )


def inferences_for_review(report: FinalAnalysisReport) -> list[dict[str, Any]]:
    """What the evidence review judges, each item beside the facts it rests on."""
    facts = {fact.fact_id: fact.statement for fact in report.confirmed_facts}
    causes = {h.hypothesis_id: h.statement for h in report.hypotheses}
    return [
        {
            "id": item.hypothesis_id,
            "kind": "hypothesis",
            "statement": item.statement,
            "reasoning": item.reasoning,
            "facts": [facts[fact_id] for fact_id in item.related_fact_ids],
            "citation_chunk_ids": item.citation_chunk_ids,
        }
        for item in report.hypotheses
    ] + [
        {
            "id": item.recommendation_id,
            "kind": "direction",
            "statement": item.action,
            "reasoning": item.rationale,
            "facts": [facts[fact_id] for fact_id in item.basis_fact_ids]
            + [causes[cause_id] for cause_id in item.basis_hypothesis_ids],
        }
        for item in report.recommendations
    ]


def add_inferences(
    report: FinalAnalysisReport,
    proposed: FinalAnalysisReport,
    reviews: list[InferenceReview],
    *,
    documents_contradicted: bool = False,
) -> FinalAnalysisReport:
    """The reviewed report with the proposals the evidence review let through.

    A cause it did not mention stays, marked unverified; a direction has no such
    mark, so it stays only when the review found it relevant.  What the review
    refused goes without a word: nobody has seen it, and the answer is no poorer.
    """
    judged = {review.id: review for review in reviews}
    hypotheses: list[Hypothesis] = []
    for item in proposed.hypotheses:
        review = judged.get(item.hypothesis_id)
        if review is None:
            # It may repeat the document's cause that the data just refuted.
            if not (documents_contradicted and item.citation_chunk_ids):
                hypotheses.append(item)
        elif review.verdict in ("supported", "weak"):
            limits = [review.support_level]
            if review.verdict == "weak" or item.basis == "data":
                limits.append("medium")  # figures show that, rarely why
            hypotheses.append(
                item.model_copy(
                    update={
                        "unverified": False,
                        "verdict": review.verdict,
                        "support_level": min(limits, key=_LEVELS.index),
                    }
                )
            )
    relevant = [
        item
        for item in proposed.recommendations
        if (review := judged.get(item.recommendation_id)) is not None
        and review.verdict in ("supported", "weak")
    ]
    # Only on causes that stayed: a direction never stands on a removed one.
    kept = with_hypotheses(
        proposed.model_copy(update={"recommendations": relevant}), hypotheses
    )
    limitations = list(report.limitations)
    if any(item.unverified for item in hypotheses) and not any(
        item.code == UNVERIFIED_LIMITATION.code for item in limitations
    ):
        limitations.append(UNVERIFIED_LIMITATION)
    logger.info(
        "Inferences reviewed",
        extra={"verdicts": [review.verdict for review in reviews]},
    )
    hypotheses = [*report.hypotheses, *kept["hypotheses"]]
    return report.model_copy(
        update={
            "executive_summary": summary_text(
                report.confirmed_facts,
                report.document_findings,
                hypotheses,
                limitations,
            ),
            "hypotheses": hypotheses,
            "recommendations": [*report.recommendations, *kept["recommendations"]],
            "limitations": limitations,
        }
    )


def _numbers_backed(text: str, sources: list[str]) -> bool:
    """Chinese quantities ("三成") must stand in a source as written."""
    return numbers_backed_by(text, sources) and all(
        quantity.isdigit() or any(quantity in source for source in sources)
        for quantity in QUANTITY.findall(text)
    )


def _one_line(text: str) -> str:
    return " ".join(text.split())
