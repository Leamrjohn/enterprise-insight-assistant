"""Reviewer Agent —— 检查数据一致性和建议合理性，不替代确定性校验器"""

import logging
import re
from collections.abc import Callable
from dataclasses import replace

from app.core.exceptions import (
    PermanentModelError,
    RetryableModelError,
    StructuredOutputError,
)
from app.modules.analysis.agent_protocol import Agent, AgentInput, AgentOutput
from app.modules.analysis.metrics.facts import (
    StatedRows,
    build_data_evidence,
    evidence_title,
    stated_rows,
)
from app.modules.analysis.tool_protocol import Tool
from app.modules.reporting.citation_patterns import (
    citation_ids,
    has_loose_citation,
    has_unparsed_citation,
)
from app.modules.reporting.composer import (
    ANSWERED_FROM_DOCUMENTS,
    CAUSE_PREFIX,
    DATA_EMPTY,
    NO_MATCHING_RECORDS,
    UNVERIFIED_PREFIX,
    apply_reviewed_hypothesis,
    compose_report,
    every_result_empty,
    keep_unverified_hypothesis,
    summary_text,
    with_hypotheses,
)
from app.modules.reporting.coverage import calculate_coverage
from app.modules.reporting.inference import (
    add_inferences,
    attach_inferences,
    inferences_for_review,
    lacks_an_asked_month,
)
from app.modules.reporting.numeric_validation import validate_numbers
from app.modules.reporting.object_check import misplaced_figures
from app.modules.reporting.placeholders import fact_figures
from app.modules.reporting.qualification import resolve_references
from app.modules.reporting.query_wording import answer_wording
from app.modules.reporting.schema_validation import validate_schema
from app.modules.reporting.schemas import (
    DataEvidence,
    DocumentQualification,
    FinalAnalysisReport,
    Hypothesis,
    Limitation,
)
from app.modules.reporting.semantic_review import (
    EvidenceSemanticReview,
    InferenceReview,
)
from app.modules.reporting.semantic_review_service import SemanticReviewService
from app.modules.runtime.context.engine import ContextBudgetExceeded
from app.modules.runtime.model_governance import ModelBudgetExceeded, extra_calls_fit
from pydantic import ValidationError

logger = logging.getLogger(__name__)

_SUPPORT_LEVEL_LABELS = {
    "low": "低",
    "medium": "中",
    "high": "高",
}


def _format_data_result(data_result: dict) -> str | None:
    """The answer's data text: the same rows as the report's confirmed facts.

    The notes carry no digits: the number check only knows the query's values.  The
    lines on the query's conditions do, and the check takes them out whole.
    """
    rendered_evidences = []
    for evidence, rows, cut, derived in stated_rows(build_data_evidence(data_result)):
        purpose = evidence_title(evidence)
        if not rows:
            rendered_evidences.append(f"数据查询（{purpose}）未返回可展示的记录。")
            continue
        shown, conditions = answer_wording(StatedRows(evidence, rows, cut, derived))
        text = f"数据查询（{purpose}）：{'；'.join(shown)}"
        if conditions:
            text += f"\n{conditions}"
        if cut:
            text += "\n以上只列出了查询结果的前面一部分，其余见数据证据。"
        if evidence.truncated:
            text += "\n查询结果超过系统上限，只保留了前面一部分，结论只基于这些行。"
        if derived:
            text += f"\n计算得出：{''.join(derived)}"
        rendered_evidences.append(text)

    return "\n".join(rendered_evidences) or None


def _hypothesis_lines(hypotheses: list[Hypothesis]) -> str:
    lines = []
    for hypothesis in hypotheses:
        label = "未核验"
        if not hypothesis.unverified:
            label = f"待核验，支持度：{_SUPPORT_LEVEL_LABELS[hypothesis.support_level]}"
        if hypothesis.basis == "data":
            label += "，仅依据数据"
        text = hypothesis.statement.removeprefix(CAUSE_PREFIX)
        lines.append(f"可能原因（{label}）：{text.removeprefix(UNVERIFIED_PREFIX)}")
    return "\n".join(lines)


def _review_metadata(
    report: FinalAnalysisReport,
    **metadata: object,
) -> dict:
    """Keep legacy reviewer metadata while exposing the structured report."""
    return {**metadata, "report": report.model_dump(mode="json")}


def _validate_final_answer(
    *,
    answer: str,
    question: str,
    asked: str,
    user_id: int,
    data_result: dict,
    knowledge_evidences: list[dict],
    citation_validator: Callable[..., tuple[bool, list[int]]] | None,
    searched: str = "",
) -> tuple[bool, dict]:
    """Run deterministic guards after composition, before exposing model-derived text.

    ``searched`` is the sentence code wrote about the searched documents: a year in
    a document's name is no business figure, so only the number check skips it.
    ``question`` may be the Planner's wording; ``asked`` is what the user typed.
    """
    citation_required = bool(knowledge_evidences)
    schema_valid, schema_errors = validate_schema(
        answer,
        len(knowledge_evidences),
        citation_required=citation_required,
    )
    # W2-3: sentences code computed are taken out whole.  Their numbers never join
    # the values an answer may use, or a share of 5.8% would vouch for a made-up 6%.
    checked = answer.replace(searched, "") if searched else answer
    data_evidence = build_data_evidence(data_result)
    stated = stated_rows(data_evidence)
    derived = [sentence for item in stated for sentence in item.derived]
    wording = [answer_wording(item) for item in stated]
    # The dates in the condition lines are the query's own, not business figures.
    for sentence in [*derived, *(lines for _, lines in wording if lines)]:
        checked = checked.replace(sentence, " ")
    numbers_valid, number_errors = validate_numbers(
        checked,
        data_result,
        knowledge_evidences=knowledge_evidences,
        asked=asked,
    )
    # #340: not the rows as _format_data_result writes them; code copied those.
    written = checked
    for item, (shown, _) in zip(stated, wording):
        if shown:
            written = written.replace(f"）：{'；'.join(shown)}", " ")
    passages = [str(item.get("content") or "") for item in knowledge_evidences]
    misplaced = misplaced_figures(written, data_evidence, [*derived, *passages])
    numbers_valid = numbers_valid and not misplaced
    number_errors = [*number_errors, *misplaced]
    if citation_required:
        citations_valid, invalid_citation_ids = (
            citation_validator(
                answer,
                user_id,
                allowed_chunk_ids={
                    evidence["chunk_id"]
                    for evidence in knowledge_evidences
                    if isinstance(evidence.get("chunk_id"), int)
                },
            )
            if citation_validator is not None
            else (True, [])
        )
    else:
        # No document evidence: any citation is invented, and the number check
        # strips citations, so nothing else would stop it from being published.
        invalid_citation_ids = citation_ids(answer)
        citations_valid = not invalid_citation_ids and not has_loose_citation(answer)
    # A citation-looking fragment no parser read is refused in both branches.
    unparsed_citation = has_unparsed_citation(answer)
    citations_valid = citations_valid and not unparsed_citation
    coverage, uncovered = calculate_coverage(question, knowledge_evidences, answer)
    # Coverage is a diagnostic signal. Citation ownership and parser checks are
    # the hard boundary; a lexical score must not discard otherwise valid evidence.
    coverage_valid = True
    return (
        schema_valid and numbers_valid and citations_valid and coverage_valid,
        {
            "schema_valid": schema_valid,
            "schema_errors": schema_errors,
            "numbers_valid": numbers_valid,
            "number_errors": number_errors,
            "citations_valid": citations_valid,
            "unparsed_citation": unparsed_citation,
            "invalid_citation_ids": invalid_citation_ids,
            "coverage": coverage,
            "uncovered_entities": uncovered,
            "coverage_valid": coverage_valid,
        },
    )


def _safe_validation_failure_answer(data_summary: str | None) -> str:
    if data_summary:
        return f"{data_summary}\n文档回答未通过证据校验，未据此作出原因判断。"
    return "现有资料未通过证据校验，无法形成可引用的原因判断。"


def _resummarized(report: FinalAnalysisReport) -> FinalAnalysisReport:
    """The summary retold from what is left, after facts or findings were removed:
    it must not still say "已确认" about content the report no longer holds."""
    return report.model_copy(
        update={
            "executive_summary": summary_text(
                report.confirmed_facts,
                report.document_findings,
                report.hypotheses,
                report.limitations,
            )
        }
    )


def _validated_failure_answer(
    data_summary: str | None, input: AgentInput, data_result: dict
) -> str:
    """W0-2b: the failure notice repeats the data only if the data passes alone."""
    if not data_summary:
        return _safe_validation_failure_answer(None)
    valid, _ = _validate_final_answer(
        answer=data_summary,
        question=input.question,
        asked=input.context.get("asked_question", ""),
        user_id=input.user_id,
        data_result=data_result,
        knowledge_evidences=[],
        citation_validator=None,
    )
    if valid:
        return _safe_validation_failure_answer(data_summary)
    return "查询结果未通过数值或格式校验，未发布结论，请检查查询条件后重试。"


def _unsupported_claim_reason(data_result: dict) -> str | None:
    for evidence in data_result.get("evidence") or []:
        assessment = evidence.get("claim_assessment")
        if not isinstance(assessment, dict):
            continue
        status = assessment.get("status")
        if status == "refuted":
            return "受控数据查询结果不支持该数值断言，未将其发布为确认事实。"
        if status == "irrelevant":
            return "查询结果无法支撑该数值断言，未将其发布为确认事实。"
    return None


def _no_records_answer(knowledge_status: object, searched: str) -> str:
    """Issue #253: finding no records is an answer, not a missing metric or source."""
    if knowledge_status in (None, "not_run"):
        return NO_MATCHING_RECORDS
    documents = (
        "公司资料这次没有查成，无法判断其中有没有相关内容，请稍后重试。"
        if knowledge_status == "failed"
        else searched or "公司资料方面没有取得可引用的依据。"
    )
    return f"{NO_MATCHING_RECORDS}\n{documents}"


def _confirmed_no_records(data_result: dict, plan: dict) -> bool:
    """The queries ran and every one of them matched nothing."""
    # An action loop that was cut short may have failed queries too.
    if plan.get("action_loop_incomplete_reason"):
        return False
    if data_result.get("error_code") == "no_matching_records":
        return True
    return every_result_empty(data_result)


def _with_no_records(output: AgentOutput) -> AgentOutput:
    """Issue #355: whatever became of the documents, say that no record matched.

    Added after the checks, which it cannot change: a fixed sentence without any
    number or citation.
    """
    if not output.success:
        return output
    answer = output.answer or ""
    if not answer.startswith(NO_MATCHING_RECORDS):
        answer = f"{NO_MATCHING_RECORDS}\n{answer}"
    metadata = output.evidence[0]
    report = metadata["report"]
    # As in compose_report, for a report whose documents the review dropped since.
    if not (report["confirmed_facts"] or report["document_findings"]):
        report = {**report, "executive_summary": NO_MATCHING_RECORDS}
    return replace(
        output,
        answer=answer,
        evidence=[{**metadata, "report": report}],
    )


def _with_data_fallback(output: AgentOutput) -> AgentOutput:
    """B3b: the business data hit a dead end and the documents were searched instead.

    Decided after the review, which may have dropped the documents: what they still
    answer is a note, nothing left is the data gap (_confirmed_none reads it).
    """
    if not output.success:
        return output
    metadata = output.evidence[0]
    report = metadata["report"]
    added = ANSWERED_FROM_DOCUMENTS if report["document_findings"] else DATA_EMPTY
    limitations = [added.model_dump(mode="json"), *report["limitations"]]
    return replace(
        output,
        evidence=[{**metadata, "report": {**report, "limitations": limitations}}],
    )


def _semantic_limitations(review: object) -> list[Limitation]:
    semantic_limitation_messages = getattr(review, "limitations", [])
    reason = getattr(review, "reason", "证据语义复核未通过。")
    limitations = [
        Limitation(
            code="semantic_support_insufficient",
            message=reason,
            next_step="补充语义复核列出的数据、筛选条件或可引用资料后重试。",
        )
    ]
    limitations.extend(
        Limitation(
            code=f"semantic_limitation_{index}",
            message=message,
            next_step="补充或核验该限制涉及的资料后重试。",
        )
        for index, message in enumerate(semantic_limitation_messages, start=1)
        if message.strip()
    )
    return limitations


# N4: strip only explicit year/month/day/quarter markers before checking
# whether a partial document answer introduces unbacked business figures.
_EXPLICIT_DATE = re.compile(
    r"(?<![\d.,])(?:20\d{2}[-/]\d{1,2}(?:[-/]\d{1,2})?(?!\d)"
    r"|(?:20\d{2}|\d{1,2})\s*(?:年|月份?|[日号]|季度?))"
)


def _knowledge_figures_backed_by_data(
    *,
    knowledge_answer: object,
    data_result: dict,
    data_evidence: list[DataEvidence],
) -> bool:
    if not isinstance(knowledge_answer, str) or not knowledge_answer.strip():
        return False
    stripped = _EXPLICIT_DATE.sub(" ", knowledge_answer)
    numbers_valid, _ = validate_numbers(
        stripped,
        data_result,
        knowledge_evidences=[],
        asked="",
    )
    if not numbers_valid:
        return False
    return not misplaced_figures(knowledge_answer, data_evidence, [])


def _supported_document_chunks(
    *,
    plan: dict,
    semantic_review: EvidenceSemanticReview | None,
    retrieved_chunk_ids: set[int],
    has_data: bool,
    has_confirmed_facts: bool,
    support_checked: bool,
    data_result: dict,
    data_evidence: list[DataEvidence],
    knowledge_answer: object,
) -> set[int] | None:
    if semantic_review is None:
        return None
    supported = set(semantic_review.supported_document_chunk_ids)
    if not supported or not supported.issubset(retrieved_chunk_ids):
        return None
    if _is_document_question(plan):
        return supported
    if (
        plan.get("route") != "hybrid"
        or semantic_review.verdict != "partial"
        or supported != retrieved_chunk_ids
    ):
        return None
    if not has_data:
        return supported if semantic_review.hypothesis_verdict == "none" else None
    if (
        not has_confirmed_facts
        or semantic_review.hypothesis_verdict not in {"none", "weak"}
        or not support_checked
        or bool(semantic_review.contradicted_answer_refs)
        or not _knowledge_figures_backed_by_data(
            knowledge_answer=knowledge_answer,
            data_result=data_result,
            data_evidence=data_evidence,
        )
    ):
        return None
    return supported


def _is_document_question(plan: dict) -> bool:
    intent = plan.get("intent")
    return isinstance(intent, dict) and intent.get("kind") == "document_question"


def _verbatim_document_qualifications(
    *,
    semantic_review: EvidenceSemanticReview | None,
    supported_chunk_ids: set[int],
    knowledge_evidences: list[dict],
) -> list[DocumentQualification]:
    """Retain only review boundaries that are verbatim in cited retrieved text."""
    if semantic_review is None:
        return []
    content_by_chunk: dict[int, str] = {
        chunk_id: content
        for evidence in knowledge_evidences
        if isinstance(chunk_id := evidence.get("chunk_id"), int)
        and isinstance(content := evidence.get("content"), str)
    }
    referenced, unknown_references = resolve_references(
        semantic_review.document_qualification_refs, knowledge_evidences
    )
    proposals = [*semantic_review.document_qualifications, *referenced]
    qualifications: list[DocumentQualification] = []
    for proposed in proposals:
        cited_ids = set(proposed.citation_chunk_ids)
        if not cited_ids or not cited_ids.issubset(supported_chunk_ids):
            continue
        if not all(
            proposed.statement in content_by_chunk.get(chunk_id, "")
            for chunk_id in cited_ids
        ):
            continue
        if any(kept.statement == proposed.statement for kept in qualifications):
            continue
        qualifications.append(
            DocumentQualification(
                statement=proposed.statement,
                citation_chunk_ids=sorted(cited_ids),
            )
        )
    logger.info(
        "Document qualifications checked",
        extra={
            "qualifications_proposed": len(proposals),
            "qualifications_kept": len(qualifications),
            "qualification_refs_unknown": unknown_references,
        },
    )
    return qualifications


def _with_inferences(output: AgentOutput, proposed: FinalAnalysisReport) -> AgentOutput:
    """W2-3: the reviewed output plus the proposals that survive, or it unchanged.

    Added last, so that nothing a model proposed can change what the review and the
    checks above decided about the facts and the documents.
    """
    metadata = output.evidence[0] if output.evidence else {}
    checks = metadata.get("answer_validation") or {}
    try:
        report = FinalAnalysisReport.model_validate(metadata.get("report"))
    except ValidationError:
        return output  # the gate before publication refuses it as it always did
    if (
        not report.confirmed_facts
        or not all(
            checks.get(key)
            for key in ("schema_valid", "numbers_valid", "citations_valid")
        )
        # The writer read these passages.  A report that no longer cites them opens
        # to colleagues who may not read them, so nothing written from them stays.
        or not {item.chunk_id for item in proposed.document_citations}
        <= {item.chunk_id for item in report.document_citations}
    ):
        return output
    review = metadata.get("semantic_review") or {}
    if review.get("verdict") == "partial" and report.document_citations:
        return output
    added = add_inferences(
        report,
        proposed,
        [
            InferenceReview.model_validate(item)
            for item in review.get("inference_reviews") or []
        ],
    )
    # Their references and numbers were checked one by one against what each cites
    # (attach_inferences); the text before them passed the checks above.
    lines = _hypothesis_lines(added.hypotheses[len(report.hypotheses) :])
    return replace(
        output,
        answer=f"{output.answer}\n{lines}" if lines else output.answer,
        evidence=[{**metadata, "report": added.model_dump(mode="json")}],
    )


class ReviewerAgent(Agent):
    """检查多个 Agent 的结果是否存在冲突，不直接生成新结论"""

    def __init__(
        self,
        semantic_reviewer: SemanticReviewService | None = None,
        *,
        citation_validator: Callable[..., tuple[bool, list[int]]] | None = None,
    ) -> None:
        self._semantic_reviewer = semantic_reviewer
        self._citation_validator = citation_validator

    def set_citation_validator(
        self, validator: Callable[..., tuple[bool, list[int]]]
    ) -> None:
        """Attach the database-backed ownership check at the workflow boundary."""
        self._citation_validator = validator

    @property
    def name(self) -> str:
        return "reviewer"

    @property
    def description(self) -> str:
        return "检查 KnowledgeAgent 和 DataAgent 的结果是否一致"

    @property
    def allowed_tools(self) -> list[Tool]:
        return []  # Reviewer 不调任何工具

    def run(self, input: AgentInput) -> AgentOutput:
        """对比 context 中的两份证据，检查一致性"""
        data_result = input.context.get("data_result") or {}
        knowledge_result = input.context.get("knowledge_result") or {}
        plan = input.context.get("plan") or {}
        if not data_result and not knowledge_result:
            return AgentOutput(
                success=False,
                error="ReviewerAgent 需要 context 中有 data_result 或 knowledge_result",
                error_code="reviewer_context_missing",
            )

        report = compose_report(
            data_result=data_result,
            knowledge_result=knowledge_result,
            route=plan.get("route"),
        )
        proposed = self._propose_inferences(input, report)
        output = self._review(input, report, proposed)
        if _confirmed_no_records(data_result, plan):
            output = _with_no_records(output)
        if input.context.get("data_fallback") and plan.get("route") == "knowledge_only":
            output = _with_data_fallback(output)
        if proposed is None or not output.success:
            return output
        return _with_inferences(output, proposed)

    def _propose_inferences(
        self, input: AgentInput, report: FinalAnalysisReport
    ) -> FinalAnalysisReport | None:
        """The report with what a model proposes, checked by code; None: nothing."""
        plan = input.context.get("plan") or {}
        if (
            not input.context.get("inference_writer_enabled")
            or not input.context.get("semantic_review_enabled")
            or plan.get("analysis_depth") != "diagnostic"
            or _is_document_question(plan)
            or not report.confirmed_facts
            or lacks_an_asked_month(input.question, report.confirmed_facts)
            or _unsupported_claim_reason(input.context.get("data_result") or {})
            # This call, the review and its one repair; tokens at the p90 per call
            # (TOKENS_PER_CALL in model_governance).  The review matters more.
            or not extra_calls_fit({"reviewer": 3}, 9_600)
        ):
            return None
        if self._semantic_reviewer is None:
            self._semantic_reviewer = SemanticReviewService()
        knowledge_result = input.context.get("knowledge_result") or {}
        figures = (
            fact_figures(input.context.get("data_result") or {})
            if input.context.get("number_placeholders_enabled")
            else None
        )
        try:
            draft = self._semantic_reviewer.write_inferences(
                question=input.question,
                report=report,
                document_answer=(
                    knowledge_result.get("answer") or ""
                    if report.document_citations
                    else ""
                ),
                figures=figures,
            )
        except (
            PermanentModelError,
            RetryableModelError,
            StructuredOutputError,
            ContextBudgetExceeded,
            ModelBudgetExceeded,
        ) as error:
            logger.warning(
                "Inferences not written", extra={"error_type": type(error).__name__}
            )
            return None
        proposed = attach_inferences(report, draft, figures)
        return proposed if proposed.hypotheses or proposed.recommendations else None

    def _review(
        self,
        input: AgentInput,
        report: FinalAnalysisReport,
        proposed: FinalAnalysisReport | None,
    ) -> AgentOutput:
        data_result = input.context.get("data_result") or {}
        knowledge_result = input.context.get("knowledge_result") or {}
        plan = input.context.get("plan") or {}
        raw_incomplete = plan.get("action_loop_incomplete_reason")
        incomplete_reason = (
            raw_incomplete
            if isinstance(raw_incomplete, str) and raw_incomplete.strip()
            else None
        )
        # Neither source gave anything: there is nothing further to qualify.
        nothing_found = data_result.get("status") == "failed" and not (
            report.confirmed_facts
            or report.document_findings
            or report.document_citations
        )
        if incomplete_reason is not None and not nothing_found:
            report = report.model_copy(
                update={
                    "limitations": [
                        *report.limitations,
                        Limitation(
                            code="action_loop_incomplete",
                            message=(
                                f"探索循环因 {incomplete_reason} 提前结束，"
                                "已保留当前已核验的部分证据。"
                            ),
                            next_step="如需更完整结论，请缩小问题范围或补充条件后重试。",
                        ),
                    ],
                }
            )

        semantic_review = None
        if input.context.get("semantic_review_enabled") and (
            data_result.get("evidence") or knowledge_result.get("evidences")
        ):
            if self._semantic_reviewer is None:
                self._semantic_reviewer = SemanticReviewService()
            try:
                semantic_review = self._semantic_reviewer.review_evidence(
                    question=input.question,
                    plan=plan,
                    data_result=data_result,
                    knowledge_result=knowledge_result,
                    # The review model still reads the word it was evaluated with.
                    report={
                        "status": "failed"
                        if nothing_found
                        else "completed"
                        if report.complete
                        else "partial",
                        **report.model_dump(mode="json"),
                    },
                    memories_used=input.context.get("planner_memory"),
                    **(
                        {"inferences": inferences_for_review(proposed)}
                        if proposed
                        else {}
                    ),
                )
            except (
                PermanentModelError,
                RetryableModelError,
                StructuredOutputError,
                # C5: refused before any model call; publishing still rests on
                # the deterministic checks, as for any review that did not finish.
                ContextBudgetExceeded,
            ) as error:
                if (
                    isinstance(error, RetryableModelError)
                    and not report.confirmed_facts
                    and knowledge_result.get("error_code")
                    == "knowledge_support_unverified"
                ):
                    # W0-5: neither check of this answer finished and no fact
                    # is confirmed; the worker retries from here and the answer
                    # stays in the checkpoint.
                    raise
                semantic_review = None
                semantic_review_error = f"证据语义复核未完成: {error}"
            except ModelBudgetExceeded as error:
                # W2-3: writing causes may have spent what the review needed; an
                # extra must not cost the task its answer.
                if not input.context.get("inference_writer_enabled"):
                    raise
                semantic_review_error = f"证据语义复核未完成: {error}"
            else:
                semantic_review_error = None
                if semantic_review.verdict != "supported" and not nothing_found:
                    report = report.model_copy(
                        update={
                            "limitations": [
                                *report.limitations,
                                *_semantic_limitations(semantic_review),
                            ],
                        }
                    )
        else:
            semantic_review_error = None

        data_summary = _format_data_result(data_result)
        data_failed = data_result.get("status") == "failed"
        knowledge_failed = knowledge_result.get("status") == "failed"
        knowledge_evidences = knowledge_result.get("evidences") or []
        knowledge_answer = knowledge_result.get("answer")
        searched = (
            knowledge_result["attempts"]["searched"]["statement"]
            if knowledge_result.get("error_code") == "knowledge_confirmed_none"
            else ""
        )
        citation_chunk_ids = [
            evidence["chunk_id"]
            for evidence in knowledge_evidences
            if isinstance(evidence.get("chunk_id"), int)
        ]
        supported_document_chunk_ids = _supported_document_chunks(
            plan=plan,
            semantic_review=semantic_review,
            retrieved_chunk_ids=set(citation_chunk_ids),
            has_data=bool(data_summary),
            has_confirmed_facts=bool(report.confirmed_facts),
            support_checked=bool(
                (knowledge_result.get("attempts") or {}).get("support_checked")
            ),
            data_result=data_result,
            data_evidence=report.data_evidence,
            knowledge_answer=knowledge_answer,
        )
        if supported_document_chunk_ids is not None:
            document_qualifications = _verbatim_document_qualifications(
                semantic_review=semantic_review,
                supported_chunk_ids=supported_document_chunk_ids,
                knowledge_evidences=knowledge_evidences,
            )
            report = report.model_copy(
                update={
                    "document_citations": [
                        citation
                        for citation in report.document_citations
                        if citation.chunk_id in supported_document_chunk_ids
                    ],
                    "document_findings": [
                        finding.model_copy(
                            update={
                                "citation_chunk_ids": sorted(
                                    supported_document_chunk_ids
                                ),
                                "qualifications": document_qualifications,
                            }
                        )
                        for finding in report.document_findings
                    ],
                }
            )
            citation_chunk_ids = sorted(supported_document_chunk_ids)
        semantic_metadata = {
            "semantic_review": (
                semantic_review.model_dump() if semantic_review is not None else None
            ),
            "semantic_review_error": semantic_review_error,
        }
        unsupported_claim_reason = _unsupported_claim_reason(data_result)
        if unsupported_claim_reason is not None:
            return AgentOutput(
                success=True,
                answer=unsupported_claim_reason,
                evidence=[
                    _review_metadata(
                        report,
                        review_status="partial",
                        data_available=True,
                        knowledge_available=bool(citation_chunk_ids),
                        citation_chunk_ids=citation_chunk_ids,
                        limitations=[unsupported_claim_reason],
                        **semantic_metadata,
                    )
                ],
            )
        if (
            data_summary
            and semantic_review is not None
            and semantic_review.hypothesis_verdict == "contradicted"
            and semantic_review.verdict != "unsupported"
        ):
            report = apply_reviewed_hypothesis(
                report,
                semantic_review=semantic_review,
                knowledge_answer=knowledge_answer,
            )
            answer = (
                f"{data_summary}\n"
                "文档中的原因说明与已确认经营数据存在冲突，未将其作为可能原因发布。"
            )
            if report.document_findings:
                # A1: the document sentences the data does not contradict stay.
                finding = report.document_findings[0]
                kept_citations = " ".join(
                    f"[引用:{chunk_id}]" for chunk_id in finding.citation_chunk_ids
                )
                answer += f"\n文档说明：{finding.statement}\n文档引用：{kept_citations}"
            valid, validation = _validate_final_answer(
                answer=answer,
                question=input.question,
                asked=input.context.get("asked_question", ""),
                user_id=input.user_id,
                data_result=data_result,
                knowledge_evidences=knowledge_evidences
                if report.document_findings
                else [],
                citation_validator=self._citation_validator,
            )
            if not valid:
                report = report.model_copy(
                    update={
                        "limitations": [
                            *report.limitations,
                            Limitation(
                                code="final_answer_validation_failed",
                                message="数据回答未通过数值、引用或格式校验。",
                                next_step="检查查询结果后重试。",
                            ),
                        ],
                    }
                )
            return AgentOutput(
                success=True,
                answer=(
                    answer
                    if valid
                    else _validated_failure_answer(data_summary, input, data_result)
                ),
                evidence=[
                    _review_metadata(
                        report,
                        review_status="partial",
                        data_available=True,
                        knowledge_available=bool(report.document_findings),
                        citation_chunk_ids=[
                            chunk_id
                            for finding in report.document_findings
                            for chunk_id in finding.citation_chunk_ids
                        ],
                        limitations=[
                            limitation.message for limitation in report.limitations
                        ],
                        answer_validation=validation,
                        **semantic_metadata,
                    )
                ],
            )
        review_enabled = bool(input.context.get("semantic_review_enabled"))
        if (
            not review_enabled
            and report.document_findings
            # antigravity #2002: any answer resting on documents alone, not only
            # the document_question intent (a knowledge_only cause or policy).
            and (_is_document_question(plan) or not report.confirmed_facts)
        ):
            # B1 (decided 2026-12-20, #1987): with semantic review turned off a
            # document question is answered, but never as completed, and says
            # its documents were only checked for real citations.
            report = report.model_copy(
                update={
                    "limitations": [
                        *report.limitations,
                        Limitation(
                            code="semantic_review_disabled",
                            message="资料未经语义复核，只核对了引用确实存在于资料中。",
                            next_step="开启语义复核后重新提问，可得到经复核的结论。",
                        ),
                    ],
                }
            )
        if (
            semantic_review is None
            and data_summary
            and report.confirmed_facts
            and plan.get("analysis_depth") == "diagnostic"
            and not _is_document_question(plan)
            and isinstance(knowledge_answer, str)
            and knowledge_answer.strip()
            and report.document_citations
            # Each sentence was checked against its chunks; without that nothing
            # at all has judged this text.
            and (knowledge_result.get("attempts") or {}).get("support_checked")
        ):
            kept = keep_unverified_hypothesis(report, knowledge_answer)
            citations_text = " ".join(
                f"[引用:{chunk_id}]" for chunk_id in citation_chunk_ids
            )
            answer = (
                f"{data_summary}\n{_hypothesis_lines(kept.hypotheses)}\n"
                f"文档引用：{citations_text}"
            )
            valid, validation = _validate_final_answer(
                answer=answer,
                question=input.question,
                asked=input.context.get("asked_question", ""),
                user_id=input.user_id,
                data_result=data_result,
                knowledge_evidences=knowledge_evidences,
                citation_validator=self._citation_validator,
            )
            # Not valid: go on as before this rule, which drops the document half.
            if valid:
                return AgentOutput(
                    success=True,
                    answer=answer,
                    evidence=[
                        _review_metadata(
                            kept,
                            review_status="partial",
                            data_available=True,
                            knowledge_available=True,
                            citation_chunk_ids=citation_chunk_ids,
                            limitations=[item.message for item in kept.limitations],
                            answer_validation=validation,
                            **semantic_metadata,
                        )
                    ],
                )
        if (
            review_enabled
            and (
                _is_document_question(plan)
                or semantic_review is None
                or semantic_review.verdict != "supported"
            )
            and knowledge_answer
            and citation_chunk_ids
            and supported_document_chunk_ids is None
        ):
            report = report.model_copy(
                update={
                    **with_hypotheses(report, []),
                    "document_findings": [],
                    "document_citations": [],
                    "limitations": [
                        *report.limitations,
                        Limitation(
                            code="citation_relevance_unverified",
                            message="文档引用未通过问题与回答的语义相关性复核。",
                            next_step="补充直接支撑该问题的资料后重试。",
                        ),
                    ],
                }
            )
            report = _resummarized(report)
            documents_unverified = (
                "现有资料未通过问题相关性复核，无法据此形成原因判断。"
            )
            answer = documents_unverified
            validation = None
            if data_summary:
                # 提前-1: the document half failed review (partial, failed or too
                # long); the confirmed data still answers, checked like any answer.
                answer = f"{data_summary}\n{documents_unverified}"
                valid, validation = _validate_final_answer(
                    answer=answer,
                    question=input.question,
                    asked=input.context.get("asked_question", ""),
                    user_id=input.user_id,
                    data_result=data_result,
                    knowledge_evidences=[],
                    citation_validator=self._citation_validator,
                )
                if not valid:
                    answer = _validated_failure_answer(data_summary, input, data_result)
            return AgentOutput(
                success=True,
                answer=answer,
                evidence=[
                    _review_metadata(
                        report,
                        review_status="partial",
                        data_available=bool(data_result.get("evidence")),
                        knowledge_available=bool(citation_chunk_ids),
                        citation_chunk_ids=citation_chunk_ids,
                        # 提前-1: one type for limitations, the messages (the
                        # fallback used to hand over Limitation objects).
                        limitations=(
                            semantic_review.limitations
                            if semantic_review is not None
                            else [item.message for item in report.limitations]
                        ),
                        **(
                            {"answer_validation": validation}
                            if validation is not None
                            else {}
                        ),
                        **semantic_metadata,
                    )
                ],
            )
        if semantic_review is not None and semantic_review.verdict == "unsupported":
            # W0-2b: the answer says nothing is supported, so the report must
            # not still list facts or conclusions.
            report = report.model_copy(
                update={
                    "confirmed_facts": [],
                    "hypotheses": [],
                    "recommendations": [],
                    "document_findings": [],
                    "document_citations": [],
                }
            )
            report = _resummarized(report)
            return AgentOutput(
                success=True,
                answer=(
                    "现有资料不足以支持回答该问题，请补充可引用资料后重试。"
                    if _confirmed_no_records(data_result, plan)
                    else "现有数据和资料不足以支持回答该问题，请补充相关指标、筛选范围或可引用资料后重试。"
                ),
                evidence=[
                    _review_metadata(
                        report,
                        review_status="partial",
                        data_available=bool(data_result.get("evidence")),
                        knowledge_available=bool(citation_chunk_ids),
                        citation_chunk_ids=citation_chunk_ids,
                        limitations=semantic_review.limitations,
                        **semantic_metadata,
                    )
                ],
            )
        if data_summary and knowledge_answer and citation_chunk_ids:
            review_partial = (
                semantic_review is not None and semantic_review.verdict == "partial"
            )
            if not review_partial:
                report = apply_reviewed_hypothesis(
                    report,
                    semantic_review=semantic_review,
                    knowledge_answer=knowledge_answer,
                )
            else:
                report = report.model_copy(
                    update={
                        "executive_summary": summary_text(
                            report.confirmed_facts,
                            report.document_findings,
                            report.hypotheses,
                            report.limitations,
                        )
                    }
                )
            citations_text = " ".join(
                f"[引用:{chunk_id}]" for chunk_id in citation_chunk_ids
            )
            if report.hypotheses:
                answer = (
                    f"{data_summary}\n{_hypothesis_lines(report.hypotheses)}\n"
                    f"文档引用：{citations_text}"
                )
            else:
                document_prefix = (
                    "文档说明（尚未由当前经营数据验证）："
                    if review_partial
                    else "文档说明："
                )
                answer = (
                    f"{data_summary}\n"
                    f"{document_prefix}{knowledge_answer}\n"
                    f"文档引用：{citations_text}"
                )
            valid, validation = _validate_final_answer(
                answer=answer,
                question=input.question,
                asked=input.context.get("asked_question", ""),
                user_id=input.user_id,
                data_result=data_result,
                knowledge_evidences=knowledge_evidences,
                citation_validator=self._citation_validator,
            )
            if not valid:
                report = report.model_copy(
                    update={
                        **with_hypotheses(report, []),
                        "document_findings": [],
                        "document_citations": [],
                        "limitations": [
                            *report.limitations,
                            Limitation(
                                code="final_answer_validation_failed",
                                message="文档回答未通过数值、引用、覆盖率或格式校验。",
                                next_step="补充可验证资料或检查引用后重试。",
                            ),
                        ],
                    }
                )
                report = _resummarized(report)
                answer = _validated_failure_answer(data_summary, input, data_result)

            partial_status = bool(incomplete_reason) or review_partial
            return AgentOutput(
                success=True,
                answer=answer,
                evidence=[
                    _review_metadata(
                        report,
                        review_status="partial" if partial_status else "complete",
                        data_available=True,
                        knowledge_available=True,
                        citation_chunk_ids=citation_chunk_ids,
                        limitations=(
                            [limitation.message for limitation in report.limitations]
                            if partial_status
                            else []
                        ),
                        answer_validation=validation,
                        **semantic_metadata,
                    )
                ],
            )
        if data_summary and plan.get("route") == "data_only":
            valid, validation = _validate_final_answer(
                answer=data_summary,
                question=input.question,
                asked=input.context.get("asked_question", ""),
                user_id=input.user_id,
                data_result=data_result,
                knowledge_evidences=[],
                citation_validator=self._citation_validator,
            )
            if not valid:
                # A failed deterministic check must never publish as completed.
                report = report.model_copy(
                    update={
                        "limitations": [
                            *report.limitations,
                            Limitation(
                                code="final_answer_validation_failed",
                                message="数据回答未通过数值、引用或格式校验。",
                                next_step="检查查询结果后重试。",
                            ),
                        ],
                    }
                )
            return AgentOutput(
                success=True,
                answer=(
                    data_summary
                    if valid
                    else _validated_failure_answer(data_summary, input, data_result)
                ),
                evidence=[
                    _review_metadata(
                        report,
                        review_status="partial" if incomplete_reason else "completed",
                        data_available=True,
                        knowledge_available=False,
                        citation_chunk_ids=[],
                        limitations=(
                            [limitation.message for limitation in report.limitations]
                            if incomplete_reason
                            else []
                        ),
                        answer_validation=validation,
                        **semantic_metadata,
                    )
                ],
            )
        if data_summary:
            limitation = (
                "文档检索暂时不可用，未对原因作出结论。"
                if knowledge_failed
                else "未检索到足够的文档证据，未对原因作出结论。"
            )
            # 提前-1: the question may not be about a decline.
            answer = f"{data_summary}\n{searched or '无法根据现有文档说明原因。'}"
            valid, validation = _validate_final_answer(
                answer=answer,
                question=input.question,
                asked=input.context.get("asked_question", ""),
                user_id=input.user_id,
                data_result=data_result,
                knowledge_evidences=[],
                citation_validator=self._citation_validator,
                searched=searched,
            )
            return AgentOutput(
                success=True,
                answer=(
                    answer
                    if valid
                    else _validated_failure_answer(data_summary, input, data_result)
                ),
                evidence=[
                    _review_metadata(
                        report,
                        review_status="partial",
                        data_available=True,
                        knowledge_available=False,
                        citation_chunk_ids=[],
                        limitations=[limitation],
                        answer_validation=validation,
                        **semantic_metadata,
                    )
                ],
            )

        if knowledge_answer and citation_chunk_ids:
            citations_text = " ".join(
                f"[引用:{chunk_id}]" for chunk_id in citation_chunk_ids
            )
            qualifications = [
                qualification.statement
                for finding in report.document_findings
                for qualification in finding.qualifications
            ]
            document_prefix = (
                "文档说明："
                if _is_document_question(plan) and report.complete
                else "文档线索（尚未由当前经营数据验证）："
            )
            answer = f"{document_prefix}{knowledge_answer}\n文档引用：{citations_text}"
            if qualifications:
                answer = f"{answer}\n证据限定：{'；'.join(qualifications)}"
            valid, validation = _validate_final_answer(
                answer=answer,
                question=input.question,
                asked=input.context.get("asked_question", ""),
                user_id=input.user_id,
                data_result=data_result,
                knowledge_evidences=knowledge_evidences,
                citation_validator=self._citation_validator,
            )
            if not valid:
                report = report.model_copy(
                    update={
                        **with_hypotheses(report, []),
                        "document_findings": [],
                        "document_citations": [],
                        "limitations": [
                            *report.limitations,
                            Limitation(
                                code="final_answer_validation_failed",
                                message="文档回答未通过数值、引用或格式校验。",
                                next_step="核对引用资料后重试。",
                            ),
                        ],
                    }
                )
                report = _resummarized(report)
                answer = _safe_validation_failure_answer(None)
            return AgentOutput(
                success=True,
                answer=answer,
                evidence=[
                    _review_metadata(
                        report,
                        review_status="completed" if report.complete else "partial",
                        data_available=False,
                        knowledge_available=True,
                        citation_chunk_ids=citation_chunk_ids,
                        limitations=[
                            limitation.message for limitation in report.limitations
                        ],
                        answer_validation=validation,
                        **semantic_metadata,
                    )
                ],
            )

        if data_failed and not citation_chunk_ids:
            return AgentOutput(
                success=True,
                answer=report.executive_summary,
                evidence=[
                    _review_metadata(
                        report,
                        review_status="failed",
                        data_available=False,
                        knowledge_available=False,
                        citation_chunk_ids=[],
                        limitations=["经营数据与文档检索均未成功，无法形成分析结果"],
                        **semantic_metadata,
                    )
                ],
            )

        # #400: also the action loop's empty results once their documents are gone.
        if data_result.get("status") == "insufficient_evidence" or (
            _confirmed_no_records(data_result, plan)
        ):
            if (
                plan.get("route") == "hybrid"
                and knowledge_result.get("status") == "insufficient_evidence"
            ):
                report = report.model_copy(
                    update={
                        "limitations": [
                            *report.limitations,
                            Limitation(
                                code="document_evidence_insufficient",
                                message="缺少能够支持原因判断的文档证据。",
                                next_step="补充可引用的业务资料后重试原因判断。",
                            ),
                        ]
                    }
                )
            answer = (
                _no_records_answer(knowledge_result.get("status"), searched)
                if data_result.get("error_code") == "no_matching_records"
                or every_result_empty(data_result)
                else "当前契约快照或可用数据不足以回答该问题。请补充所需指标或数据源后重试。"
            )
            valid, validation = _validate_final_answer(
                answer=answer,
                question=input.question,
                asked=input.context.get("asked_question", ""),
                user_id=input.user_id,
                data_result=data_result,
                knowledge_evidences=[],
                citation_validator=self._citation_validator,
                searched=searched,
            )
            return AgentOutput(
                success=True,
                answer=answer if valid else _safe_validation_failure_answer(None),
                evidence=[
                    _review_metadata(
                        report,
                        review_status="partial",
                        data_available=False,
                        knowledge_available=False,
                        citation_chunk_ids=[],
                        limitations=[
                            limitation.message for limitation in report.limitations
                        ],
                        answer_validation=validation,
                        **semantic_metadata,
                    )
                ],
            )

        if knowledge_answer and not knowledge_failed:
            answer = searched or "未检索到可验证引用，无法根据现有文档形成原因判断。"
            valid, validation = _validate_final_answer(
                answer=answer,
                question=input.question,
                asked=input.context.get("asked_question", ""),
                user_id=input.user_id,
                data_result=data_result,
                knowledge_evidences=[],
                citation_validator=self._citation_validator,
                searched=searched,
            )
            return AgentOutput(
                success=True,
                answer=answer if valid else _safe_validation_failure_answer(None),
                evidence=[
                    _review_metadata(
                        report,
                        review_status="partial",
                        data_available=False,
                        knowledge_available=False,
                        citation_chunk_ids=[],
                        limitations=[
                            "未检索到足够的文档证据，无法形成可引用的原因判断。"
                        ],
                        answer_validation=validation,
                        **semantic_metadata,
                    )
                ],
            )
        return AgentOutput(
            success=False,
            error="ReviewerAgent 尚未支持当前证据组合",
            error_code="reviewer_evidence_combination_unsupported",
        )
