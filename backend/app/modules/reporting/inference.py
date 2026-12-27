"""W2-3: the causes and open questions a model writes about facts code has stated.

The model only proposes.  Code checks every reference and number and gives the ids;
of what is left, only what the evidence review lets through is published.
"""

import logging
import re
from typing import Any

from app.modules.analysis.metrics.derived import NO_RECORDS
from app.modules.reporting.citation_patterns import has_citation
from app.modules.reporting.composer import (
    summary_text,
    with_hypotheses,
)
from app.modules.reporting.numeric_validation import numbers_backed_by
from app.modules.reporting.object_check import misplaced_figures
from app.modules.reporting.placeholders import Figures, check_text, read_quantities
from app.modules.reporting.schemas import (
    QUANTITY,
    ConfirmedFact,
    FinalAnalysisReport,
    Hypothesis,
    Recommendation,
)
from app.modules.reporting.semantic_review import InferenceReview
from app.modules.runtime.context_budget import DERIVED_FACT_PREFIX
from pydantic import BaseModel, ConfigDict, Field, ValidationError

logger = logging.getLogger(__name__)

MAX_ITEMS = 3
_ASKED_MONTH = re.compile(r"(?<!\d)(1[0-2]|0?[1-9])\s*月")
_DATED_MONTH = re.compile(r"(?<!\d)20\d\d[-年](1[0-2]|0?[1-9])(?!\d)")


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


def lacks_an_asked_month(question: str, facts: list[ConfirmedFact]) -> bool:
    """Whether the results leave out a month the question may be about (#444).

    The months left do not say which way things went, so there is nothing to explain.
    Results that name no month cannot be told.
    """
    if any(
        fact.fact_id.startswith(DERIVED_FACT_PREFIX) and NO_RECORDS in fact.statement
        for fact in facts
    ):
        return True
    dated = {int(n) for f in facts for n in _DATED_MONTH.findall(f.statement)}
    return bool(dated) and not dated.issuperset(
        int(month) for month in _ASKED_MONTH.findall(question)
    )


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
    # What a direction that names the draft rests on.
    basis_by_ref: dict[str, list[str]] = {}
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
        if not item.citation_chunk_ids or "可能" not in item.statement:
            # #290: figures alone do not say why, and a passage never proves it.  What
            # to check may stay, on the facts the guess started from.
            basis_by_ref[item.ref] = item.fact_ids
            continue
        hypothesis_id = f"inference-{len(hypotheses) + 1}"
        basis_by_ref[item.ref] = [hypothesis_id]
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
    for raw in draft.directions[:MAX_ITEMS]:
        try:
            item = DirectionDraft.model_validate(raw)
            if not set(
                item.basis
            ) <= facts.keys() | basis_by_ref.keys() or has_citation(
                f"{item.action} {item.rationale} {item.method}"
            ):
                continue
            basis = dict.fromkeys(
                source
                for ref in item.basis
                for source in ([ref] if ref in facts else basis_by_ref[ref])
            )
            directions.append(
                Recommendation(
                    recommendation_id=f"direction-{len(directions) + 1}",
                    kind="direction",
                    priority="medium",
                    action=_one_line(item.action),
                    rationale=_one_line(item.rationale),
                    verification_metric=_one_line(item.method),
                    basis_fact_ids=[source for source in basis if source in facts],
                    basis_hypothesis_ids=[
                        source for source in basis if source not in facts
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
) -> FinalAnalysisReport:
    """The reviewed report with the proposals the evidence review let through.

    Only the review can tell whether a passage states the cause that cites it (#290),
    so what it did not judge goes like what it refused, without a word: nobody has
    seen it, and the answer is no poorer.
    """
    judged = {review.id: review for review in reviews}
    hypotheses: list[Hypothesis] = []
    for item in proposed.hypotheses:
        review = judged.get(item.hypothesis_id)
        # "weak" means other causes explain it as well: that is still a guess (#290).
        if review is not None and review.verdict == "supported":
            hypotheses.append(
                item.model_copy(
                    update={
                        "unverified": False,
                        "verdict": review.verdict,
                        "support_level": review.support_level,
                    }
                )
            )
    relevant = [
        item
        for item in proposed.recommendations
        if (review := judged.get(item.recommendation_id)) is not None
        and review.verdict == "supported"
    ]
    # A direction never stands on a removed cause.
    kept = with_hypotheses(
        proposed.model_copy(update={"recommendations": relevant}), hypotheses
    )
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
                report.limitations,
                directions=bool(kept["recommendations"]),
            ),
            "hypotheses": hypotheses,
            "recommendations": [*report.recommendations, *kept["recommendations"]],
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
