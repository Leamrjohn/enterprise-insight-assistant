"""Coverage: what each source had for each point of the question (decision 42)."""

import re
from collections import Counter
from typing import Any

from app.db.base import Base
from app.modules.reporting.schemas import FinalAnalysisReport, Limitation
from app.modules.workflow.orchestration.failure_kinds import failure_kind
from sqlalchemy import CheckConstraint, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

# Which sources the plan's route has to answer from.
ROUTE_SOURCES = {
    "data_only": ("data",),
    "knowledge_only": ("knowledge",),
    "hybrid": ("data", "knowledge"),
}


class TaskCoveragePoint(Base):
    """One point of a task's question in one source, as the evidence stood when the
    result was saved.

    Not what the user received: read the task status and answer_result first.  A
    draft rejected later keeps its rows.  "evidence" means the source's content is
    in a report that passed validation; insufficient/not_in_report means it was
    found but did not make it there.  No rows means coverage was not computed,
    never that everything was covered.

    A source is looked up once for the whole question.  When it serves several
    points, "point_not_checked" says that nobody knows which of them it answered:
    with "evidence", only that the source gave some.  Documents looked up point by
    point (#299) say so instead; "point_not_answered" means that nothing the report
    keeps from them answers this one.
    """

    __tablename__ = "task_coverage_points"
    __table_args__ = (
        CheckConstraint("position >= 0", name="position_non_negative"),
        CheckConstraint("source IN ('data', 'knowledge')", name="source_values"),
        CheckConstraint(
            "status IN ('evidence', 'confirmed_none', 'insufficient', 'unavailable')",
            name="status_values",
        ),
    )

    task_id: Mapped[int] = mapped_column(
        ForeignKey("analysis_tasks.id", ondelete="CASCADE"), primary_key=True
    )
    # The point's number in the question, from 1; 0 is the question as a whole,
    # when the Planner did not split it (W3-1).
    position: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=False
    )
    source: Mapped[str] = mapped_column(String(20), primary_key=True)
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # Conversation content: the resolved question carries earlier constraints.
    point: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    reason_code: Mapped[str | None] = mapped_column(String(80), nullable=True)


def _source_coverage(result: dict, *, in_report: bool) -> tuple[str, str | None]:
    code, state = result.get("error_code"), result.get("status")
    if in_report:
        return "evidence", code  # e.g. knowledge_support_unverified
    if state in (None, "not_run"):
        return "unavailable", "not_run"
    if code in ("no_matching_records", "knowledge_confirmed_none"):
        return "confirmed_none", code
    if state == "ready":
        return "insufficient", "not_in_report"
    # A code nobody registered falls back to what the node itself said.
    kind = failure_kind(code) or state
    status = "insufficient" if kind == "insufficient_evidence" else "unavailable"
    return status, code or state


def coverage_points(
    *,
    question: str,
    workflow_result: dict[str, Any],
    report: FinalAnalysisReport | None,
) -> list[dict[str, Any]]:
    """The rows of a finished analysis; none for a reply that analysed nothing.

    ``report`` is the one that may publish or waits for review, else None.
    """
    plan = workflow_result.get("plan") or {}
    data = workflow_result.get("data_result") or {}
    knowledge = workflow_result.get("knowledge_result") or {}
    # shortcut: the action loop derives its route from what it found, which hides
    # the gaps; write its rows when it reports what it answered (decision 51).
    if any("action_loop" in (r.get("attempts") or {}) for r in (data, knowledge)):
        return []
    # An unverified cause carries its documents in its own citations (W2-3).
    documents = report and (
        report.document_findings or any(h.citation_chunk_ids for h in report.hypotheses)
    )
    found = {
        "data": (data, bool(report and report.confirmed_facts)),
        "knowledge": (knowledge, bool(documents)),
    }
    points = []
    for source in ROUTE_SOURCES.get(plan.get("route") or "", ()):
        result, in_report = found[source]
        status, reason_code = _source_coverage(result, in_report=in_report)
        points.append(
            {
                "position": 0,
                "source": source,
                "point": plan.get("resolved_question") or question,
                "status": status,
                "reason_code": reason_code,
            }
        )
    return points


def _points_in_report(
    knowledge: dict, report: FinalAnalysisReport | None
) -> dict[int, bool] | None:
    """#299: whether each point's sentences are still in the report with a citation;
    None when the documents were not looked up point by point, or nobody could tell."""
    by_point = (knowledge.get("attempts") or {}).get("points")
    if by_point is None or report is None:
        return None
    stated = [
        (item.statement, set(item.citation_chunk_ids))
        for item in [*report.document_findings, *report.hypotheses]
    ]
    return {
        point["position"]: any(
            sentence["text"] in text and cited & set(sentence["chunk_ids"])
            for sentence in point["sentences"]
            for text, cited in stated
        )
        for point in by_point
    }


def coverage_by_point(
    *,
    question: str,
    workflow_result: dict[str, Any],
    report: FinalAnalysisReport | None,
) -> list[dict[str, Any]]:
    """W3-1: the rows to store, one per point and source; as coverage_points when
    the question was not split."""
    whole = coverage_points(
        question=question, workflow_result=workflow_result, report=report
    )
    points = workflow_result.get("points")
    if not whole or not points:
        return whole
    found = {row["source"]: (row["status"], row["reason_code"]) for row in whole}
    claims = Counter(source for point in points for source in set(point["sources"]))
    answered = _points_in_report(workflow_result.get("knowledge_result") or {}, report)
    # Looked up for the question though no point named it: it may serve any of them.
    unclaimed = [source for source in found if source not in claims]
    rows = []
    for position, point in enumerate(points, start=1):
        for source in dict.fromkeys([*point["sources"], *unclaimed]):
            # A plan review may have taken the source out of the route.
            status, reason_code = found.get(source, ("unavailable", "not_run"))
            if len(points) > 1 and claims[source] != 1:
                if status == "confirmed_none":
                    status, reason_code = "insufficient", "point_not_checked"
                elif status == "evidence":
                    if source != "knowledge" or answered is None:
                        reason_code = reason_code or "point_not_checked"
                    elif not answered.get(position):
                        status, reason_code = "insufficient", "point_not_answered"
            rows.append(
                {
                    "position": position,
                    "source": source,
                    "point": point["point"],
                    "status": status,
                    "reason_code": reason_code,
                }
            )
    return rows


_SOURCE_NAMES = {"data": "经营数据", "knowledge": "公司资料"}
_COVERED = ("evidence", "confirmed_none")
# Limitations that already say a source is missing.
_SOURCE_LIMITATIONS = {
    "data": {"data_unavailable", "data_empty"},
    "knowledge": {
        "knowledge_unavailable",
        "insufficient_documents",
        "citation_relevance_unverified",
    },
}
_OPENING_PREFIX = "本次用到的来源："
_SOURCE_PATTERN = "|".join(re.escape(name) for name in _SOURCE_NAMES.values())
_OPENING = re.compile(
    rf"\A{_OPENING_PREFIX}(?:{_SOURCE_PATTERN})(?:、(?:{_SOURCE_PATTERN}))*。\n"
)


def with_coverage_limitations(
    report: FinalAnalysisReport, points: list[dict[str, Any]]
) -> FinalAnalysisReport:
    """Decision 43: a source that fell short is named in the report, which is then
    not complete."""
    stated = {item.code for item in report.limitations}
    missing = [
        Limitation(
            code="coverage_gap",
            message=f"{_SOURCE_NAMES[point['source']]}没有为本次问题提供可用的依据。",
            next_step="补充相关数据或资料，或换一种问法后重新提问。",
        )
        for point in points
        if point["status"] not in _COVERED
        and not stated & _SOURCE_LIMITATIONS[point["source"]]
    ]
    return report.model_copy(update={"limitations": [*report.limitations, *missing]})


def with_unanswered_points(
    report: FinalAnalysisReport, workflow_result: dict[str, Any]
) -> FinalAnalysisReport:
    """#299: documents that answer only some of the points are not a full answer.
    Never the point's own words, for the reason with_coverage_opening gives."""
    knowledge = workflow_result.get("knowledge_result") or {}
    if _points_in_report(knowledge, report) is None:
        return report
    rows = coverage_by_point(
        question="", workflow_result=workflow_result, report=report
    )
    count = sum(row["reason_code"] == "point_not_answered" for row in rows)
    if not count:
        return report
    gap = Limitation(
        code="point_not_answered",
        message=f"问题里有 {count} 个要点没有在公司资料里找到依据，这次没有回答。",
        next_step="补充相关资料，或把没有答到的部分单独再问一次。",
    )
    return report.model_copy(update={"limitations": [*report.limitations, gap]})


def with_coverage_opening(
    report: FinalAnalysisReport, points: list[dict[str, Any]]
) -> FinalAnalysisReport:
    """Issue #294: the report opens with which sources contributed evidence to it.

    Code knows which sources are in the report, not whether the answer is right or
    complete.  Never the point's own words: they carry conversation content that a
    colleague reading the report may not see.
    """
    used = list(
        dict.fromkeys(
            _SOURCE_NAMES[p["source"]] for p in points if p["status"] == "evidence"
        )
    )
    if not used:
        return report
    body = without_coverage_opening(report.executive_summary)
    summary = f"{_OPENING_PREFIX}{'、'.join(used)}。\n{body}"
    return report.model_copy(update={"executive_summary": summary})


def without_coverage_opening(summary: str) -> str:
    """The same words open every report, so they say nothing about this one."""
    return _OPENING.sub("", summary)
