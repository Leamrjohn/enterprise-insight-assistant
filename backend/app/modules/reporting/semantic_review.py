"""Structured model-review contracts for plans, SQL candidates, and evidence."""

from typing import Literal

from pydantic import (
    BaseModel,
    Field,
    ValidationError,
    ValidationInfo,
    field_validator,
)

HypothesisVerdict = Literal["supported", "weak", "contradicted", "none"]
HypothesisSupportLevel = Literal["low", "medium", "high"]


class SQLSemanticReview(BaseModel):
    decision: Literal["execute", "repair", "insufficient_schema"]
    reason: str = Field(min_length=1, max_length=500)
    missing_requirements: list[str] = Field(default_factory=list, max_length=12)


class DocumentQualificationReview(BaseModel):
    """One exact source boundary proposed by semantic review."""

    statement: str = Field(min_length=1, max_length=500)
    citation_chunk_ids: list[int] = Field(min_length=1, max_length=8)


class ContradictedMemory(BaseModel):
    memory_id: int
    reason: str = Field(default="", max_length=500)


class InferenceReview(BaseModel):
    """One verdict on an inference or a direction (W2-3), by its id."""

    id: str
    verdict: Literal["supported", "weak", "contradicted", "irrelevant"]
    support_level: HypothesisSupportLevel = "low"


class EvidenceSemanticReview(BaseModel):
    verdict: Literal["supported", "partial", "unsupported"]
    reason: str = Field(min_length=1, max_length=500)
    limitations: list[str] = Field(default_factory=list, max_length=8)
    supported_document_chunk_ids: list[int] = Field(default_factory=list, max_length=8)
    document_qualifications: list[DocumentQualificationReview] = Field(
        default_factory=list, max_length=8
    )
    # Sentence references such as "17.2"; code resolves them to the source text.
    document_qualification_refs: list[str] = Field(default_factory=list, max_length=8)
    contradicted_memories: list[ContradictedMemory] = Field(
        default_factory=list, max_length=8
    )
    # On the document answer read as a cause; inference_reviews judges the others.
    hypothesis_verdict: HypothesisVerdict = "none"
    # A1 (#1987): with a contradicted hypothesis, which sentences of the
    # document answer ("A" plus their number) conflict with the data; the others
    # stay as document findings.
    contradicted_answer_refs: list[str] = Field(default_factory=list, max_length=16)
    hypothesis_support_level: HypothesisSupportLevel = "low"
    inference_reviews: list[InferenceReview] = Field(default_factory=list)

    @field_validator("hypothesis_support_level", mode="before")
    @classmethod
    def no_level_without_a_hypothesis(
        cls, value: object, info: ValidationInfo
    ) -> object:
        """#552: models answer "none" here too; the level of no hypothesis is unused."""
        if value == "none" and info.data.get("hypothesis_verdict") == "none":
            return "low"
        return value

    @field_validator("inference_reviews", mode="before")
    @classmethod
    def drop_malformed_inference_reviews(cls, value: object) -> list[object]:
        """A bad item costs its inference the review, not the report the whole one."""
        kept = []
        for item in value if isinstance(value, list) else []:
            try:
                kept.append(InferenceReview.model_validate(item))
            except ValidationError:
                continue
        return kept
