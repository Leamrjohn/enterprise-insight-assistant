"""Decision 53 step 1 (user #2165/#2167, codex #2169): the end outcome is a
closed set; an unregistered one fails closed instead of reading as completed."""

import pytest
from app.modules.workflow.lifecycle import publication
from app.modules.workflow.lifecycle.publication import decide_completion
from tests.unit.workflow.test_publication import _report


def _decide(outcome, *, report=None, **kwargs):
    decision = decide_completion(
        final_answer="回答",
        terminal_outcome=outcome,
        review_status=None,
        report=report,
        company_id=None,
        **kwargs,
    )
    return (
        decision.task_status,
        decision.attempt_status,
        decision.publication,
        decision.report_location,
        decision.reason_code,
    )


DIRECT = ("completed", "completed", "not_applicable", "none", "direct_response")
PUBLISHED = ("completed", "completed", "published", "report", "report_validated")


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        # Unchanged.
        (None, DIRECT),
        ("completed", DIRECT),
        ("direct_response", DIRECT),
        ("scope_exit", DIRECT),
        ("refuse", DIRECT),
        (
            "needs_clarification",
            (
                "needs_clarification",
                "completed",
                "not_applicable",
                "none",
                "needs_clarification",
            ),
        ),
        ("failed", ("failed", "failed", "not_published", "none", "workflow_failed")),
        # Changed: no evidence and no report is not a completed direct reply;
        # decision 42 step 2a-1 makes it incomplete (was partial in 53-1).
        (
            "insufficient_evidence",
            (
                "incomplete",
                "incomplete",
                "not_published",
                "none",
                "insufficient_evidence_without_report",
            ),
        ),
        ("cancelled", ("cancelled", "cancelled", "not_published", "none", "cancelled")),
    ],
)
def test_each_registered_outcome_without_a_report(outcome, expected) -> None:
    assert _decide(outcome) == expected


@pytest.mark.parametrize(
    "outcome", [None, "completed", "insufficient_evidence", "direct_response"]
)
def test_a_validated_report_still_publishes(outcome) -> None:
    assert _decide(outcome, report=_report()) == PUBLISHED


@pytest.mark.parametrize("outcome", ["analyze", "complted", 3, ["failed"], ""])
def test_an_unregistered_outcome_fails_closed_and_warns(monkeypatch, outcome) -> None:
    warned = []
    monkeypatch.setattr(
        publication.logger, "warning", lambda *a, **k: warned.append((a, k))
    )
    assert _decide(outcome) == (
        "failed",
        "failed",
        "not_published",
        "none",
        "unregistered_terminal_outcome",
    )
    assert _decide(outcome, report=_report())[4] == "unregistered_terminal_outcome"
    assert warned


def test_earlier_gates_keep_their_priority() -> None:
    report = _report()
    stopped = _decide(
        "insufficient_evidence", report=report, terminal_reason="model_budget_exhausted"
    )
    assert stopped[:3] == ("completed", "completed", "published_partial")
    gated = _decide(
        "insufficient_evidence",
        report=report,
        deterministic_validation={"status": "failed"},
    )
    assert gated[4] == "deterministic_validation_failed"
