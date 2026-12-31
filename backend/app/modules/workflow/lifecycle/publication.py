"""Map workflow completion facts to task status and report-publication state."""

import logging
from dataclasses import dataclass
from typing import Literal, assert_never, cast, get_args

from app.modules.reporting.composer import every_result_empty
from app.modules.reporting.schemas import FinalAnalysisReport
from app.modules.reviews.service import human_review_reason

logger = logging.getLogger(__name__)

# Decision 53 (codex #2169): every end outcome a node writes.  terminal_reason
# stays free text (the planner passes the model's own words), so only this is closed.
TerminalOutcome = Literal[
    "completed",
    "insufficient_evidence",
    "failed",
    "cancelled",
    "direct_response",
    "scope_exit",
    "refuse",
    "needs_clarification",
]
_REGISTERED: frozenset[str] = frozenset(get_args(TerminalOutcome))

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
        "repeated_failure",
        "model_budget_exhausted",
        "member_monthly_budget_exhausted",
        "company_monthly_budget_exhausted",
        "monthly_budget_exhausted",
        "task_deadline_exceeded",
        "task_attempts_exhausted",
        "step_interrupted_twice",
        "model_service_unavailable",
        # #256: a new plan could not be made after a reviewed round.
        "planning_too_long",
        "planning_failed",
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


EMPTY_REPORT_REASON = "insufficient_evidence_empty_report"


def _confirmed_none(
    report: FinalAnalysisReport,
    data_result: dict | None,
    knowledge_result: dict | None,
) -> str | None:
    """Why the answer is a confirmed "none", or None when it is not one."""
    data = data_result or {}
    if report.confirmed_facts or report.document_findings:
        return None
    # An action loop that was cut short may have failed queries too (#393).
    cut_short = any(
        item.code == "action_loop_incomplete" for item in report.limitations
    )
    if data.get("error_code") == "no_matching_records" or (
        every_result_empty(data) and not cut_short
    ):
        return "no_matching_records"
    # Silent documents answer only a question for documents alone: data that
    # failed or fell short may still hold the answer.  B3b: after a data dead end the
    # status is "not_run" (or cleared by a new plan); the report's gap still tells.
    if (
        data.get("status") in (None, "not_run")
        and not any(item.code == "data_empty" for item in report.limitations)
        and (knowledge_result or {}).get("error_code") == "knowledge_confirmed_none"
    ):
        return "knowledge_confirmed_none"
    return None


def report_has_answer(
    report: FinalAnalysisReport,
    data_result: dict | None,
    knowledge_result: dict | None = None,
) -> bool:
    """False for a report that only lists limitations (codex #2241).  Confirming
    that nothing matches is an answer."""
    return bool(
        report.confirmed_facts
        or report.document_findings
        or report.hypotheses
        or _confirmed_none(report, data_result, knowledge_result)
    )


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
    data_result: dict | None = None,
    knowledge_result: dict | None = None,
) -> CompletionDecision:
    """Keep worker completion separate from publication of a validated report."""
    outcome = _registered(terminal_outcome)
    if outcome == "unregistered":
        # Never published as completed: nobody decided what this outcome means.
        logger.warning(
            "Unregistered terminal outcome",
            extra={"terminal_outcome": repr(terminal_outcome)[:80]},
        )
        return CompletionDecision(
            "failed", "failed", "not_published", "none", "unregistered_terminal_outcome"
        )
    if outcome == "cancelled":
        return CompletionDecision(
            "cancelled", "cancelled", "not_published", "none", "cancelled"
        )
    if outcome == "needs_clarification":
        return CompletionDecision(
            "waiting_user",
            "completed",
            "not_applicable",
            "none",
            "needs_clarification",
        )
    if outcome == "failed" or not isinstance(final_answer, str) or not final_answer:
        return CompletionDecision(
            "failed", "failed", "not_published", "none", "workflow_failed"
        )
    # The deterministic gate, not the reviewer, decides whether a report publishes.
    # W0-2b: a report that failed it is never published nor kept, whatever the
    # review policy.
    if (deterministic_validation or {}).get("status") == "failed":
        # Decision 42 step 2a-1: nothing was delivered, so incomplete.
        return CompletionDecision(
            "incomplete",
            "incomplete",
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
        if report is not None
        and company_id is not None
        # Neither source gave anything: there is nothing to approve.
        and not (
            review_status == "failed"
            and not report_has_answer(report, data_result, knowledge_result)
        )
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
    # ran out of model budget or time with a reviewed result (W0-4).  Never a
    # full answer; checked after the deterministic gate and the review hold so a
    # stop never publishes what they would not (W0-4).
    empty_report = report is not None and not report_has_answer(
        report, data_result, knowledge_result
    )
    if terminal_reason in STOPPED_EARLY_REASONS:
        # Decision 42 step 2a: incomplete without an answer; with one the task is
        # completed and answer_result says the answer is partial.  The stop reason
        # stays here: the retry button reads it.
        stopped = (
            "completed" if report is not None and not empty_report else "incomplete"
        )
        return CompletionDecision(
            stopped,
            stopped,
            "published_partial" if report is not None else "not_published",
            "report" if report is not None else "none",
            str(terminal_reason),
        )
    if empty_report:
        # Nothing was answered; the report stays readable for its limitations.
        return CompletionDecision(
            "incomplete",
            "incomplete",
            "published_partial",
            "report",
            EMPTY_REPORT_REASON,
        )
    if review_status == "partial" or (report is not None and not report.complete):
        # Codex #2202: a reviewed partial reply delivered an answer even without
        # a report.  Decision 42 step 2a-2: completed, with a partial answer.
        return CompletionDecision(
            "completed",
            "completed",
            "published_partial" if report is not None else "not_published",
            "report" if report is not None else "none",
            "report_partial" if report is not None else "review_partial_without_report",
        )
    if report is not None:
        return CompletionDecision(
            "completed", "completed", "published", "report", "report_validated"
        )
    if outcome == "insufficient_evidence":
        # Decision 53 B (user #2167): no evidence and no report is not a completed
        # reply; decision 42 step 2a-1 gives it the incomplete status.
        return CompletionDecision(
            "incomplete",
            "incomplete",
            "not_published",
            "none",
            "insufficient_evidence_without_report",
        )
    if outcome in (None, "completed", "direct_response", "scope_exit", "refuse"):
        return CompletionDecision(
            "completed", "completed", "not_applicable", "none", "direct_response"
        )
    assert_never(outcome)  # failed, cancelled, needs_clarification returned above


def approved_decision(
    report: FinalAnalysisReport,
    data_result: dict | None,
    knowledge_result: dict | None,
    *,
    review_status: object,
    terminal_reason: object,
) -> CompletionDecision:
    """What approving a held draft publishes (codex #2181): what the same report gets
    without a review hold.  Approving neither completes a report that was cut short
    (#293) nor gives an answer to one without any.
    """
    return decide_completion(
        final_answer=report.executive_summary,
        terminal_outcome=None,
        review_status=review_status,
        report=report,
        company_id=None,
        review_policy="off",  # already reviewed: never held again
        terminal_reason=terminal_reason,
        data_result=data_result,
        knowledge_result=knowledge_result,
    )


def _registered(
    terminal_outcome: object,
) -> TerminalOutcome | Literal["unregistered"] | None:
    """The outcome as one of the registered values, before anything branches on it."""
    if terminal_outcome is None:
        return None
    if isinstance(terminal_outcome, str) and terminal_outcome in _REGISTERED:
        return cast(TerminalOutcome, terminal_outcome)
    return "unregistered"


# Decision 42 step 1: what answer the user got, beside the task status.
AnswerKind = Literal[
    "full_answer",
    "partial_answer",
    "confirmed_none",
    "cannot_answer",
    "needs_clarification",
    "direct_response",
]


def answer_result(
    *,
    decision: CompletionDecision,
    outcome: object,
    report: FinalAnalysisReport | None,
    data_result: dict | None,
    knowledge_result: dict | None = None,
) -> dict | None:
    """The answer the user received, or None while nothing final reached them.

    Normalises outcome itself: the approval path reads it from stored result data
    (codex #2183).  Reviewer rejection writes its own value (reviews.service).
    """
    registered = _registered(outcome)
    if registered == "unregistered":
        logger.warning(
            "Unregistered terminal outcome for the answer result",
            extra={"terminal_outcome": repr(outcome)[:80]},
        )
        return None
    if decision.task_status in ("failed", "cancelled"):
        return None
    if decision.report_location == "report_draft":
        return None  # waiting for review: approval or rejection writes the result
    kind: AnswerKind
    if registered == "needs_clarification":
        kind, reason = "needs_clarification", "needs_clarification"
    elif registered == "scope_exit":
        kind, reason = "cannot_answer", "out_of_scope"
    elif registered == "refuse":
        kind, reason = "cannot_answer", "refused"
    elif decision.reason_code == "direct_response":
        kind, reason = "direct_response", "direct_response"
    elif decision.reason_code == "review_partial_without_report":
        # The reviewer accepted a partial written answer; no report came with it.
        kind, reason = "partial_answer", decision.reason_code
    elif decision.report_location == "none":
        kind, reason = "cannot_answer", decision.reason_code
    elif report is not None and decision.report_location == "report":
        none_reason = _confirmed_none(report, data_result, knowledge_result)
        if none_reason is not None:
            kind, reason = "confirmed_none", none_reason
        elif not report_has_answer(report, data_result, knowledge_result):
            kind, reason = "cannot_answer", EMPTY_REPORT_REASON
        elif decision.publication == "published_partial":
            kind, reason = "partial_answer", decision.reason_code
        else:
            kind, reason = "full_answer", "report_validated"
    else:
        logger.warning(
            "Answer result could not be classified",
            extra={"reason_code": decision.reason_code},
        )
        return None
    return {"kind": kind, "reason_code": reason}
