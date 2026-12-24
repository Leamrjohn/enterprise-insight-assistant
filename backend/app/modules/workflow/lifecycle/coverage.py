"""Coverage: what each source had for each point of the question (decision 42)."""

from typing import Any

from app.db.base import Base
from app.modules.reporting.schemas import FinalAnalysisReport
from app.modules.workflow.orchestration.failure_kinds import failure_kind
from sqlalchemy import CheckConstraint, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

# Which sources the plan's route has to answer from.
_ROUTE_SOURCES = {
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
    # The point's number in the question; 0 until the Planner splits it (W3-1).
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
    for source in _ROUTE_SOURCES.get(plan.get("route") or "", ()):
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
