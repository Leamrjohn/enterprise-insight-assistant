"""Deterministically compose a report from already-authorized evidence."""

from __future__ import annotations

from app.modules.analysis.metrics.facts import (
    FACT_ROWS,
    build_confirmed_facts,
    build_data_evidence,
    is_unregistered,
    label_evidence_columns,
    stated_rows,
)
from app.modules.analysis.metrics.facts import (
    render_evidence_purpose as _render_evidence_purpose,
)
from app.modules.knowledge.rag.support import split_sentences
from app.modules.reporting.schemas import (
    NOTE_CODES,
    ConfirmedFact,
    DocumentCitation,
    DocumentFinding,
    FinalAnalysisReport,
    Hypothesis,
    Limitation,
)
from app.modules.reporting.semantic_review import EvidenceSemanticReview

# Issue #276: what a report says when the documents were searched and are silent.
# Never a document's name: a report that cites nothing is readable by colleagues
# who may not read that document.  The names are only in the asker's answer.
NOT_IN_DOCUMENTS = "已检索的资料中未找到能回答该问题的内容"
# Issue #253: the query ran and matched nothing.  It speaks of this query only: one
# query may serve several points, so it does not prove each of them has no records.
NO_MATCHING_RECORDS = "经营数据已查询，本次查询范围内没有找到匹配的记录。"


def every_result_empty(data_result: dict) -> bool:
    """Queries ran and every one of them matched nothing, without the error code: the
    action loop hands over such results as "ready" when documents came along."""
    evidence = data_result.get("evidence") or []
    return (
        data_result.get("status") == "ready"
        and bool(evidence)
        and all(
            (item.get("result_assessment") or {}).get("status") == "no_matching_records"
            for item in evidence
        )
    )


def render_evidence_purpose(purpose: object) -> str:
    """Compatibility export for existing Reviewer rendering."""
    return _render_evidence_purpose(purpose)


def compose_report(
    *,
    data_result: dict,
    knowledge_result: dict,
    route: str | None,
    data_fallback: dict | None = None,
) -> FinalAnalysisReport:
    data_evidence = build_data_evidence(data_result)
    facts = build_confirmed_facts(data_evidence)
    knowledge_answer = knowledge_result.get("answer")
    citations = _document_citations(knowledge_result, knowledge_answer)
    document_findings = _document_findings(
        route=route,
        citations=citations,
        knowledge_answer=knowledge_answer,
    )
    data_failed = data_result.get("status") == "failed"
    knowledge_failed = knowledge_result.get("status") == "failed"
    unverified = knowledge_result.get("error_code") == "knowledge_support_unverified"
    confirmed_none = knowledge_result.get("error_code") == "knowledge_confirmed_none"

    # P0.5: base composition never auto-wraps knowledge text into unverified
    # causal hypotheses or boilerplate recommendations. Hypotheses are attached
    # deterministically only after semantic review (apply_reviewed_hypothesis).
    hypotheses: list[Hypothesis] = []
    limitations = _limitations(
        facts=facts,
        citations=citations,
        route=route,
        data_failed=data_failed,
        knowledge_failed=knowledge_failed,
        documents_confirmed_none=confirmed_none,
        # From the raw results: one cut down to nothing is no evidence, yet was cut.
        truncated=any(
            isinstance(item, dict) and item.get("truncated")
            for item in data_result.get("evidence") or []
        ),
        rows_cut=any(item.cut for item in stated_rows(data_evidence)),
        unregistered=any(
            is_unregistered(item.evidence)
            or (
                item.evidence.metric_assessment is not None
                and item.evidence.metric_assessment.has_undeclared_figures
            )
            for item in stated_rows(data_evidence)
        ),
        unindexed=len(_unindexed(data_result, knowledge_result)),
        sentences_removed=(knowledge_result.get("attempts") or {}).get(
            "sentences_removed", 0
        ),
        not_reranked="rerank"
        in ((knowledge_result.get("attempts") or {}).get("degraded") or []),
        search_interrupted=bool(
            (knowledge_result.get("attempts") or {}).get("search_interrupted")
        ),
        data_fallback=bool(data_fallback),
    )
    if unverified and document_findings:
        # Decision 55 item 8: not a note, so the report is partial.
        limitations.append(
            Limitation(
                code="knowledge_support_unverified",
                message="文档结论未完成逐句核验，可能包含原文没有的说法。",
                next_step="请对照所列原文确认后再使用该结论。",
            )
        )
    summary = summary_text(facts, document_findings, hypotheses, limitations)
    if data_failed and not (facts or document_findings or citations):
        summary = "本次未能取得可确认的经营数据，无法形成经营结论。"
    if data_result.get("error_code") == "no_matching_records" and not (
        facts or document_findings
    ):
        summary = NO_MATCHING_RECORDS
    if confirmed_none and route == "knowledge_only":
        summary = f"{NOT_IN_DOCUMENTS}。"
    return FinalAnalysisReport(
        executive_summary=summary,
        confirmed_facts=facts,
        hypotheses=hypotheses,
        recommendations=[],
        data_evidence=label_evidence_columns(data_evidence),
        document_citations=citations,
        document_findings=document_findings,
        limitations=limitations,
    )


CAUSE_PREFIX = "可能原因（待核验）："
UNVERIFIED_PREFIX = "可能原因（未核验）："
UNVERIFIED_LIMITATION = Limitation(
    code="hypothesis_unverified",
    message="标为“未核验”的可能原因没有经过证据复核，只核对了它所列的事实和引用确实存在。",
    next_step="稍后重新提问，或对照所列原文和数据自行确认。",
)


def with_hypotheses(
    report: FinalAnalysisReport, hypotheses: list[Hypothesis]
) -> dict[str, list]:
    """The update that leaves only these hypotheses, and what still rests on them."""
    kept = {hypothesis.hypothesis_id for hypothesis in hypotheses}
    return {
        "hypotheses": hypotheses,
        "recommendations": [
            item
            for item in report.recommendations
            if set(item.basis_hypothesis_ids) <= kept
        ],
    }


def keep_unverified_hypothesis(
    report: FinalAnalysisReport, knowledge_answer: str
) -> FinalAnalysisReport:
    """Decision 41: no evidence review took place, so the cause stays, marked so.

    The same words must not also stand as a document finding, which reads as
    confirmed.
    """
    hypothesis = Hypothesis(
        hypothesis_id="hypothesis-1",
        statement=f"{UNVERIFIED_PREFIX}{knowledge_answer.strip()}",
        related_fact_ids=[fact.fact_id for fact in report.confirmed_facts],
        citation_chunk_ids=[
            citation.chunk_id for citation in report.document_citations
        ],
        support_level="low",
        unverified=True,
    )
    limitations = [*report.limitations, UNVERIFIED_LIMITATION]
    return report.model_copy(
        update={
            "executive_summary": summary_text(
                report.confirmed_facts, [], [hypothesis], limitations
            ),
            "document_findings": [],
            "limitations": limitations,
            **with_hypotheses(report, [hypothesis]),
        }
    )


def apply_reviewed_hypothesis(
    report: FinalAnalysisReport,
    *,
    semantic_review: EvidenceSemanticReview | None,
    knowledge_answer: object,
) -> FinalAnalysisReport:
    """Attach or drop a causal hypothesis deterministically from semantic review.

    When semantic review is absent (disabled or failed), no hypothesis is added
    here; keep_unverified_hypothesis covers the questions that ask for a cause.
    Fact and citation IDs always come from the verified report, never model text.
    """
    if semantic_review is None:
        return report
    verdict = semantic_review.hypothesis_verdict
    if verdict == "contradicted":
        limitations = [
            *report.limitations,
            Limitation(
                code="causal_hypothesis_contradicted",
                message="文档原因说明与已确认经营数据存在冲突，未发布为因果假设。",
                next_step="核验指标口径与文档时间/对象范围后重新分析。",
            ),
        ]
        findings = _uncontradicted_findings(report, semantic_review, knowledge_answer)
        summary = summary_text(
            report.confirmed_facts,
            findings,
            [],
            limitations,
        )
        return report.model_copy(
            update={
                "executive_summary": summary,
                **with_hypotheses(report, []),
                "document_findings": findings,
                "document_citations": report.document_citations if findings else [],
                "limitations": limitations,
            }
        )
    if (
        (verdict != "supported" and verdict != "weak")
        or not report.confirmed_facts
        or not report.document_citations
        or not isinstance(knowledge_answer, str)
        or not knowledge_answer.strip()
    ):
        return report
    hypothesis = Hypothesis(
        hypothesis_id="hypothesis-1",
        statement=f"{CAUSE_PREFIX}{knowledge_answer.strip()}",
        related_fact_ids=[fact.fact_id for fact in report.confirmed_facts],
        citation_chunk_ids=[
            citation.chunk_id for citation in report.document_citations
        ],
        support_level=semantic_review.hypothesis_support_level,
        verdict=verdict,
    )
    hypotheses = [hypothesis]
    summary = summary_text(
        report.confirmed_facts,
        report.document_findings,
        hypotheses,
        report.limitations,
    )
    return report.model_copy(
        update={
            "executive_summary": summary,
            "hypotheses": hypotheses,
        }
    )


def _document_citations(
    knowledge_result: dict,
    knowledge_answer: object,
) -> list[DocumentCitation]:
    citations: list[DocumentCitation] = []
    for evidence in knowledge_result.get("evidences") or []:
        chunk_id = evidence.get("chunk_id")
        content = evidence.get("content")
        if not isinstance(content, str) or not content:
            content = knowledge_answer
        if not isinstance(chunk_id, int) or not isinstance(content, str) or not content:
            continue
        citations.append(
            DocumentCitation(
                chunk_id=chunk_id,
                document_id=evidence.get("document_id"),
                excerpt=content,
                score=evidence.get("rerank_score", evidence.get("score")),
                source=evidence.get("source"),
            )
        )
    return citations


def _uncontradicted_findings(
    report: FinalAnalysisReport,
    semantic_review: EvidenceSemanticReview,
    knowledge_answer: object,
) -> list[DocumentFinding]:
    """A1 (#1987): drop only the answer sentences the review says the data
    contradicts.  Nothing marked, an unknown mark, or nothing left: drop all."""
    refs = set(semantic_review.contradicted_answer_refs)
    if (
        not refs
        or not report.document_findings
        or not isinstance(knowledge_answer, str)
    ):
        return []
    sentences = split_sentences(knowledge_answer)
    known = {f"A{index}" for index in range(1, len(sentences) + 1)}
    if not refs <= known:
        return []
    kept = [
        text for index, text in enumerate(sentences, start=1) if f"A{index}" not in refs
    ]
    if not kept:
        return []
    finding = report.document_findings[0]
    # shortcut: citations stay whole, so a chunk that backed only a dropped
    # sentence is still cited; pass check_support's per-sentence chunk ids into
    # knowledge_result when answers start mixing several chunks per sentence.
    return [finding.model_copy(update={"statement": "".join(kept).strip()})]


def _document_findings(
    *,
    route: str | None,
    citations: list[DocumentCitation],
    knowledge_answer: object,
) -> list[DocumentFinding]:
    """Prepare a candidate finding; Reviewer grants publication after semantic review."""
    if (
        route not in {"knowledge_only", "hybrid"}
        or not citations
        or not isinstance(knowledge_answer, str)
        or not knowledge_answer.strip()
    ):
        return []
    return [
        DocumentFinding(
            finding_id="document-finding-1",
            statement=knowledge_answer,
            citation_chunk_ids=[citation.chunk_id for citation in citations],
        )
    ]


def _unindexed(data_result: dict, knowledge_result: dict) -> set[int]:
    """W0-12: chosen documents left out of the search for want of an index,
    from the knowledge agents and from the action loop's telemetry."""
    found: set[int] = set()
    for attempts in (
        knowledge_result.get("attempts") or {},
        (knowledge_result.get("attempts") or {}).get("action_loop") or {},
        (data_result.get("attempts") or {}).get("action_loop") or {},
    ):
        found.update(attempts.get("unindexed_document_ids") or [])
    return found


def _limitations(
    *,
    facts: list[ConfirmedFact],
    citations: list[DocumentCitation],
    route: str | None,
    data_failed: bool,
    knowledge_failed: bool,
    documents_confirmed_none: bool = False,
    truncated: bool = False,
    rows_cut: bool = False,
    unregistered: bool = False,
    unindexed: int = 0,
    sentences_removed: int = 0,
    not_reranked: bool = False,
    search_interrupted: bool = False,
    data_fallback: bool = False,
) -> list[Limitation]:
    limitations: list[Limitation] = []
    if data_fallback and not facts and route != "data_only":
        # B3b: a note, not a gap; data_only hit a dead end and fell back to documents.
        limitations.append(
            Limitation(
                code="answered_from_documents",
                message="经营库没有查到，以下来自公司资料",
                next_step="如需经营库数字，请核对数据源或调整指标与范围后重试。",
            )
        )
    if sentences_removed and citations:
        # W2-4: a gap, so the report is partial.
        limitations.append(
            Limitation(
                code="document_sentences_removed",
                message=f"文档回答中有 {sentences_removed} 句话的数字与所引原文对不上，已删去。",
                next_step="请对照所列原文，或换一种问法重新提问。",
            )
        )
    if not_reranked and citations:
        # Decision 55 item 7: a note, not a gap; the excerpts are still sound.
        limitations.append(
            Limitation(
                code="documents_not_reranked",
                message="文档片段按检索相似度排序，未经重排，最相关的内容不一定排在最前。",
                next_step="如需更精确的引用，可稍后重新提问。",
            )
        )
    if search_interrupted and citations:
        # #251: a gap, so the report is partial.
        limitations.append(
            Limitation(
                code="document_search_interrupted",
                message="补充查找资料时服务中断，文档结论只依据中断前找到的资料，可能不完整。",
                next_step="请稍后重新提问。",
            )
        )
    if unindexed:
        # W0-12: a document without its index was left out of the search.
        limitations.append(
            Limitation(
                code="documents_not_indexed",
                message=f"有 {unindexed} 份所选资料尚未建好检索索引，本次没有查阅。",
                next_step="等资料处理完成后重新提问。",
            )
        )
    if rows_cut:
        # N-3: a note, not a gap: the facts list only the first rows.
        limitations.append(
            Limitation(
                code="facts_first_rows",
                message=(
                    "确认事实和回答只列出了查询结果的前面一部分"
                    f"（每项查询最多 {FACT_ROWS} 行），其余见数据证据。"
                ),
                next_step="需要逐行结论时请缩小范围。",
            )
        )
    if unregistered:
        # W2-0, decision 5: a note, not a gap; the figures still answer the question.
        limitations.append(
            Limitation(
                code="metric_unregistered",
                message=("部分数据的口径未登记：统计方法由模型按问题推断，未经确认。"),
                next_step="引用前请核对数据证据里的查询；常用的数字可请管理员登记口径。",
            )
        )
    if truncated:
        # N-3: only when a system cap really dropped rows.
        limitations.append(
            Limitation(
                code="data_rows_truncated",
                message="查询结果超过系统上限，只保留了前面一部分行，结论只基于这些行。",
                next_step="缩小时间范围或增加筛选条件后重试。",
            )
        )
    if not facts and route != "knowledge_only":
        limitations.append(
            Limitation(
                code="data_unavailable" if data_failed else "data_empty",
                message="经营数据未返回可确认的数字或记录。",
                next_step="检查数据源、查询范围和所需业务字段后重试。",
            )
        )
    if route != "data_only" and not citations:
        limitations.append(
            Limitation(
                code="knowledge_unavailable"
                if knowledge_failed
                else "insufficient_documents",
                message="文档侧分析未能完成，因此未确认原因。"
                if knowledge_failed
                else f"{NOT_IN_DOCUMENTS}，没有可引用的文档证据。"
                if documents_confirmed_none
                else "未检索到可引用的文档证据，因此未确认原因。",
                next_step="请稍后重试。"
                if knowledge_failed
                else "上传或选择与问题时间范围、客户、产品相关的业务资料。",
            )
        )
    return limitations


def summary_text(
    facts: list[ConfirmedFact],
    document_findings: list[DocumentFinding],
    hypotheses: list[Hypothesis],
    limitations: list[Limitation],
    *,
    directions: bool = False,
) -> str:
    if not (facts or document_findings or hypotheses):
        return "未获得可确认的证据，无法形成答案。"
    if any(item.code not in NOTE_CODES for item in limitations):
        return "已保留可确认的证据，但资料不足或执行受限，未作确定性归因。"
    if hypotheses and all(hypothesis.basis == "data" for hypothesis in hypotheses):
        return "已确认经营数据事实；可能原因仅依据数据推断，待进一步核验。"
    if hypotheses:
        return "已确认经营数据事实；文档提供了待进一步核验的可能原因。"
    if document_findings:
        return "已确认可引用的文档事实；未将其扩大为未经证实的因果结论。"
    if directions:
        return "已确认经营数据事实；原因还没有资料依据，已列出待验证方向。"
    return "已确认经营数据事实；本次未进入原因归因范围。"
