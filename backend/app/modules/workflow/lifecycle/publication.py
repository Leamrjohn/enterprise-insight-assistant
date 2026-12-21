"""Map workflow completion facts to task status and report-publication state."""

from dataclasses import dataclass
from typing import Literal

from app.modules.reporting.schemas import FinalAnalysisReport
from app.modules.reviews.service import human_review_reason

PublicationDecision = Literal[
    "published",
    "published_partial",
    "awaiting_human_review",
    "not_published",
    "not_applicable",
]
ReportLocation = Literal["report", "report_draft", "none"]
STOPPED_EARLY_REASONS = frozenset(
    {
        "retry_budget_insufficient",
        "external_retry_budget_exhausted",
        "model_budget_exhausted",
        "task_deadline_exceeded",
    }
)


@dataclass(frozen=True)
class CompletionDecision:
    task_status: str
    attempt_status: str
    publication: PublicationDecision
    report_location: ReportLocation
    reason_code: str

    def publication_record(self) -> dict[str, str]:
        return {
            "decision": self.publication,
            "report_location": self.report_location,
            "reason_code": self.reason_code,
        }


def decide_completion(
    *,
    final_answer: object,
    terminal_outcome: object,
    review_status: object,
    report: FinalAnalysisReport | None,
    company_id: int | None,
    deterministic_validation: dict | None = None,
    review_policy: str = "auto",
    render_mode: str = "answer",
    suspected_data_present: bool = False,
    terminal_reason: object = None,
) -> CompletionDecision:
    """Keep worker completion separate from publication of a validated report."""
    if terminal_outcome == "needs_clarification":
        return CompletionDecision(
            "needs_clarification",
            "completed",
            "not_applicable",
            "none",
            "needs_clarification",
        )
    if (
        terminal_outcome == "failed"
        or not isinstance(final_answer, str)
        or not final_answer
    ):
        return CompletionDecision(
            "failed", "failed", "not_published", "none", "workflow_failed"
        )
    # The deterministic gate, not the reviewer, decides whether a report publishes.
    # W0-2b: a report that failed it is never published nor kept, whatever the
    # review policy.
    if (deterministic_validation or {}).get("status") == "failed":
        return CompletionDecision(
            "partial",
            "partial",
            "not_published",
            "none",
            "deterministic_validation_failed",
        )
    review_reason = (
        human_review_reason(
            report,
            review_policy=review_policy,
            render_mode=render_mode,
            suspected_data_present=suspected_data_present,
        )
        if report is not None and company_id is not None
        else None
    )
    if review_reason is not None:
        # W0-2b: a partial report waits for review like a completed one.
        return CompletionDecision(
            "awaiting_review",
            "completed",
            "awaiting_human_review",
            "report_draft",
            review_reason,
        )
    # The router stopped a rejected round it could not retry (P1), or the task
    # ran out of model budget or time with a reviewed result (W0-4).  Never
    # completed; checked after the deterministic gate and the review hold so a
    # stop never publishes what they would not (W0-4).
    if terminal_reason in STOPPED_EARLY_REASONS:
        return CompletionDecision(
            "partial",
            "partial",
            "published_partial" if report is not None else "not_published",
            "report" if report is not None else "none",
            str(terminal_reason),
        )
    if review_status == "partial" or (
        report is not None and report.status == "partial"
    ):
        return CompletionDecision(
            "partial",
            "partial",
            "published_partial" if report is not None else "not_published",
            "report" if report is not None else "none",
            "report_partial" if report is not None else "review_partial_without_report",
        )
    if report is not None:
        return CompletionDecision(
            "completed", "completed", "published", "report", "report_validated"
        )
    return CompletionDecision(
        "completed", "completed", "not_applicable", "none", "direct_response"
    )
