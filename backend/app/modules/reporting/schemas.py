"""Persistable, evidence-bound contract for a business analysis response."""

import re
from typing import Any, Literal

from app.modules.analysis.metrics.metric_catalog import MetricUnit
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ModelWrapValidatorHandler,
    computed_field,
    model_serializer,
    model_validator,
)

# Digits, and the usual Chinese ways to write a share, a multiple or an amount.
# "统一成", "成本", "部分之间" and "单一元素" are not such.
QUANTITY = re.compile(
    r"\d|一半|翻番|[一二三四五六七八九十百千万]+分之[一二三四五六七八九十百零]*"
    r"|(?<!统)[一二三四五六七八九十两半几][一二三四五六七八九十百千万亿两半]*"
    r"(?:成(?!本)|倍|折|个百分点|元(?!素))"
)


class ConfirmedFact(BaseModel):
    fact_id: str = Field(min_length=1)
    statement: str = Field(min_length=1)
    data_evidence_ids: list[str] = Field(min_length=1)


class Hypothesis(BaseModel):
    hypothesis_id: str = Field(min_length=1)
    statement: str = Field(min_length=1)
    related_fact_ids: list[str] = Field(min_length=1)
    citation_chunk_ids: list[int] = Field(default_factory=list)
    attachment_citation_ids: list[str] = Field(default_factory=list)
    support_level: Literal["low", "medium", "high"]
    verdict: Literal["supported", "weak"] | None = None
    reasoning: str | None = None
    # W2-3: no evidence review judged it.  Not a verdict value, so that code from
    # before this field can still open a published report.
    unverified: bool = False

    @computed_field
    @property
    def basis(self) -> Literal["data", "data_document", "data_attachment"]:
        """What it rests on beside the facts, read off its citations."""
        if self.citation_chunk_ids:
            return "data_document"
        return "data_attachment" if self.attachment_citation_ids else "data"

    @model_validator(mode="after")
    def unverified_claims_no_support(self) -> "Hypothesis":
        if self.unverified and (self.verdict or self.support_level != "low"):
            raise ValueError("未核验的推断不能带核验结论或更高的支持度")
        return self


class Recommendation(BaseModel):
    recommendation_id: str = Field(min_length=1)
    priority: Literal["high", "medium", "low"]
    action: str = Field(min_length=1)
    rationale: str = Field(min_length=1)
    basis_fact_ids: list[str] = Field(default_factory=list)
    basis_hypothesis_ids: list[str] = Field(default_factory=list)
    verification_metric: str | None = None
    # W2-3: a "direction" is something still to be checked, not advice; its
    # verification_metric says how to check it.
    kind: Literal["action", "direction"] = "action"

    @model_validator(mode="after")
    def requires_a_basis(self) -> "Recommendation":
        if not self.basis_fact_ids and not self.basis_hypothesis_ids:
            raise ValueError("建议必须关联至少一条事实或假设")
        if self.kind == "direction":
            method = (self.verification_metric or "").strip()
            if not method:
                raise ValueError("待验证方向必须写明验证方法")
            if QUANTITY.search(f"{self.action}{self.rationale}{method}"):
                raise ValueError("待验证方向不能带数字")
        return self


class DataEvidence(BaseModel):
    evidence_id: str = Field(min_length=1)
    purpose: str = Field(min_length=1)
    sql: str | None = None
    columns: list[str] = Field(default_factory=list)
    rows: list[list[object]] = Field(default_factory=list)
    truncated: bool = False  # a system cap dropped rows (N-3)
    metric_assessment: "MetricAssessment | None" = None
    claim_assessment: "ClaimAssessment | None" = None


# W3-8: how far the business data reached, and whether it changed since.
WATERMARK_CODES = frozenset({"data_as_of", "data_changed", "data_not_rechecked"})

# Limitations that state a premise or a note, not a gap in the evidence.
# N-3: "facts_first_rows" only says the facts list the first rows.
NOTE_CODES = frozenset(
    {
        "assumption",
        "suspected_data",
        "all_time",
        "facts_first_rows",
        "documents_not_reranked",
        "metric_unregistered",
        "answered_from_documents",
        *WATERMARK_CODES,
    }
)


def is_review_text(code: object) -> bool:
    """A limitation the review model wrote, after reading the documents."""
    return isinstance(code, str) and (
        code == "semantic_support_insufficient"
        or code.startswith("semantic_limitation_")
    )


class MetricAssessment(BaseModel):
    # W0-1: the same statuses metric validation produces ("incomplete": the
    # comparison scope is partial), so degraded evidence does not crash here.
    # W2-0: "unregistered" passed its checks under the model's own definition.  Keep it
    # readable even if the switch is removed: stored reports carry it.
    status: Literal[
        "supported", "unregistered", "insufficient", "irrelevant", "incomplete"
    ]
    reason: str = Field(min_length=1)
    # W2-0: beside the declared metric, the result shows a figure nobody registered.
    has_undeclared_figures: bool = False
    # W2-0: a column holds the metric in the unit its name states (万元).
    converted: bool = False
    metric_definition_ref: str | None = None
    unit: MetricUnit | None = None
    time_column: str | None = None
    time_semantics: Literal["business_calendar_date"] | None = None
    lineage_columns: list[str] = Field(default_factory=list)


class ClaimAssessment(BaseModel):
    status: Literal["supported", "refuted", "insufficient", "irrelevant"]
    reason: str = Field(min_length=1)


class CitationSource(BaseModel):
    """Where the passage stood when it was retrieved; frozen with the report."""

    document_name: str | None = None
    version_number: int | None = None
    page_number: int | None = None
    effective_from: str | None = None
    effective_to: str | None = None
    document_sha256: str | None = None
    content_sha256: str | None = None
    # RAG R5: known only for passages of the passage_v2 kind.
    page_end: int | None = None
    heading_path: list[str] | None = None
    ocr: bool | None = None

    @model_serializer(mode="wrap")
    def _omit_unknown_place(self, handler):
        """A source without them is stored as it was before they existed."""
        dumped = handler(self)
        for key in ("page_end", "heading_path", "ocr"):
            if dumped.get(key) is None:
                dumped.pop(key, None)
        return dumped


class DocumentCitation(BaseModel):
    chunk_id: int
    document_id: int | None = None
    excerpt: str = Field(min_length=1)
    score: float | None = None
    source: CitationSource | None = None  # absent in reports before W2-2


class DocumentQualification(BaseModel):
    """A verbatim, citation-bound boundary on a document finding."""

    statement: str = Field(min_length=1)
    citation_chunk_ids: list[int] = Field(min_length=1)


class DocumentFinding(BaseModel):
    """A directly supported document fact, distinct from a data-backed fact."""

    finding_id: str = Field(min_length=1)
    statement: str = Field(min_length=1)
    citation_chunk_ids: list[int] = Field(min_length=1)
    qualifications: list[DocumentQualification] = Field(default_factory=list)


def build_attachment_citation_id(
    *,
    artifact_version_id: int,
    parse_result_id: int,
    char_start: int,
    char_end: int,
    fragment_sha256: str,
) -> str:
    """Return the deterministic identity for one immutable parsed-text span."""
    return (
        f"artifact:{artifact_version_id}:{parse_result_id}:"
        f"{char_start}:{char_end}:{fragment_sha256}"
    )


class AttachmentCitation(BaseModel):
    """A storage-verifiable attachment span; extracted text is never persisted here."""

    citation_id: str = Field(min_length=1, max_length=256)
    artifact_version_id: int = Field(gt=0)
    parse_result_id: int = Field(gt=0)
    char_start: int = Field(ge=0)
    char_end: int = Field(gt=0)
    fragment_sha256: str = Field(
        min_length=64,
        max_length=64,
        pattern=r"^[0-9a-f]{64}$",
    )

    @model_validator(mode="after")
    def validates_identity_and_range(self) -> "AttachmentCitation":
        if self.char_end <= self.char_start:
            raise ValueError("附件引用的字符范围必须为非空区间")
        expected_id = build_attachment_citation_id(
            artifact_version_id=self.artifact_version_id,
            parse_result_id=self.parse_result_id,
            char_start=self.char_start,
            char_end=self.char_end,
            fragment_sha256=self.fragment_sha256,
        )
        if self.citation_id != expected_id:
            raise ValueError("附件引用标识与版本、范围或哈希不匹配")
        return self


class Limitation(BaseModel):
    code: str = Field(min_length=1)
    message: str = Field(min_length=1)
    next_step: str = Field(min_length=1)


# Versions that carried a status field.
_OLDER = ("1.0", "1.1", "1.2")


def has_gaps(limitations: list[dict[str, Any]]) -> bool:
    """Whether a dumped report's limitations leave part of the question open."""
    return any(item.get("code") not in NOTE_CODES for item in limitations)


class FinalAnalysisReport(BaseModel):
    """What was found and what is missing (decision 43): whether that is a full
    answer follows from the content, so no field can contradict it."""

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    schema_version: Literal["1.0", "1.1", "1.2", "1.3"] = "1.3"
    executive_summary: str = Field(min_length=1)
    confirmed_facts: list[ConfirmedFact] = Field(default_factory=list)
    hypotheses: list[Hypothesis] = Field(default_factory=list)
    recommendations: list[Recommendation] = Field(default_factory=list)
    data_evidence: list[DataEvidence] = Field(default_factory=list)
    document_citations: list[DocumentCitation] = Field(default_factory=list)
    document_findings: list[DocumentFinding] = Field(default_factory=list)
    attachment_citations: list[AttachmentCitation] = Field(default_factory=list)
    limitations: list[Limitation] = Field(default_factory=list)

    @property
    def complete(self) -> bool:
        # T9c: a stated assumption is a premise, not a gap in the evidence.
        # P0.5: so is a suspected-data label (T14); the review policy, not this,
        # decides whether such a report waits for a person.
        # "all_time" only states that the user asked for the whole history.
        return bool(self.confirmed_facts or self.document_findings) and all(
            item.code in NOTE_CODES for item in self.limitations
        )

    @model_validator(mode="after")
    def validate_evidence_contract(self) -> "FinalAnalysisReport":
        fact_ids = {fact.fact_id for fact in self.confirmed_facts}
        data_evidence_ids = {evidence.evidence_id for evidence in self.data_evidence}
        citation_ids = {citation.chunk_id for citation in self.document_citations}
        attachment_citation_ids = {
            citation.citation_id for citation in self.attachment_citations
        }
        if len(attachment_citation_ids) != len(self.attachment_citations):
            raise ValueError("附件引用不能重复")
        if self.attachment_citations and self.schema_version == "1.0":
            raise ValueError("附件引用只能出现在 schema_version 1.1 及以后的报告中")

        for fact in self.confirmed_facts:
            if not set(fact.data_evidence_ids).issubset(data_evidence_ids):
                raise ValueError("事实必须关联已有数据证据")
        for hypothesis in self.hypotheses:
            if not set(hypothesis.related_fact_ids).issubset(fact_ids):
                raise ValueError("假设必须关联已有确认事实")
            if not set(hypothesis.citation_chunk_ids).issubset(citation_ids):
                raise ValueError("假设必须关联已有文档引用")
            if not set(hypothesis.attachment_citation_ids).issubset(
                attachment_citation_ids
            ):
                raise ValueError("假设必须关联已有附件引用")
        for finding in self.document_findings:
            if not set(finding.citation_chunk_ids).issubset(citation_ids):
                raise ValueError("文档事实必须关联已有文档引用")
            for qualification in finding.qualifications:
                if not set(qualification.citation_chunk_ids).issubset(citation_ids):
                    raise ValueError("文档限定语必须关联已有文档引用")
        for recommendation in self.recommendations:
            if not set(recommendation.basis_fact_ids).issubset(fact_ids):
                raise ValueError("建议关联了不存在的事实")
            hypothesis_ids = {
                hypothesis.hypothesis_id for hypothesis in self.hypotheses
            }
            if not set(recommendation.basis_hypothesis_ids).issubset(hypothesis_ids):
                raise ValueError("建议关联了不存在的假设")

        if not (self.confirmed_facts or self.document_findings) and all(
            item.code in NOTE_CODES for item in self.limitations
        ):
            raise ValueError("没有结论的报告必须说明原因")
        return self

    # Declared last, so the rules above still see the version it was written in.
    @model_validator(mode="wrap")
    @classmethod
    def open_older_versions(
        cls, data: Any, handler: ModelWrapValidatorHandler["FinalAnalysisReport"]
    ) -> "FinalAnalysisReport":
        """Reports, drafts and checkpoints from before 1.3 carry a status.  It must
        still agree with the content, as their own version required."""
        if not isinstance(data, dict) or data.get("schema_version") not in _OLDER:
            return handler(data)
        content = {key: value for key, value in data.items() if key != "status"}
        status = data.get("status")
        report = handler(content)
        if status not in ("completed", "partial", "failed"):
            raise ValueError("旧版报告缺少有效的 status")
        if status == "completed" and not report.complete:
            raise ValueError("completed 状态不能包含限制")
        if status != "completed" and report.complete:
            raise ValueError("partial 状态必须说明资料或执行限制")
        if status == "failed" and (
            report.confirmed_facts
            or report.hypotheses
            or report.document_findings
            or report.recommendations
        ):
            raise ValueError("failed 状态不能包含分析结论")
        report.schema_version = "1.3"
        return report
