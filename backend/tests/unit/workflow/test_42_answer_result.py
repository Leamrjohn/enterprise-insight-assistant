"""Decision 42 step 1 (codex #2181/#2183): what answer the user got, written
beside the task status; empty while nothing final reached the user."""

import pytest
from app.modules.workflow.lifecycle import publication
from app.modules.workflow.lifecycle.publication import (
    CompletionDecision,
    answer_result,
    decide_completion,
)
from tests.unit.workflow.test_publication import _report


def _kind(outcome, *, report=None, data_result=None, **kwargs):
    decision = decide_completion(
        final_answer="回答",
        terminal_outcome=outcome,
        review_status=None,
        report=report,
        company_id=None,
        **kwargs,
    )
    return answer_result(
        decision=decision, outcome=outcome, report=report, data_result=data_result
    )


def test_failed_and_cancelled_give_no_answer() -> None:
    assert _kind("failed") is None
    assert _kind("cancelled") is None


def test_a_draft_waiting_for_review_has_no_answer_yet() -> None:
    draft = CompletionDecision(
        "awaiting_review",
        "completed",
        "awaiting_human_review",
        "report_draft",
        "human_review_required",
    )
    assert (
        answer_result(decision=draft, outcome=None, report=_report(), data_result=None)
        is None
    )


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        (
            "needs_clarification",
            {"kind": "needs_clarification", "reason_code": "needs_clarification"},
        ),
        ("scope_exit", {"kind": "cannot_answer", "reason_code": "out_of_scope"}),
        ("refuse", {"kind": "cannot_answer", "reason_code": "refused"}),
        (
            "direct_response",
            {"kind": "direct_response", "reason_code": "direct_response"},
        ),
        (None, {"kind": "direct_response", "reason_code": "direct_response"}),
        ("completed", {"kind": "direct_response", "reason_code": "direct_response"}),
        (
            "insufficient_evidence",
            {
                "kind": "cannot_answer",
                "reason_code": "insufficient_evidence_without_report",
            },
        ),
    ],
)
def test_each_outcome_without_a_report(outcome, expected) -> None:
    assert _kind(outcome) == expected


def test_a_report_the_final_gate_rejected_is_no_answer() -> None:
    # The report object exists, but report_location is none: the user got nothing.
    assert _kind(
        None, report=_report(), deterministic_validation={"status": "failed"}
    ) == {"kind": "cannot_answer", "reason_code": "deterministic_validation_failed"}


def test_a_validated_report_is_a_full_answer() -> None:
    assert _kind(None, report=_report()) == {
        "kind": "full_answer",
        "reason_code": "report_validated",
    }


def test_a_partial_report_is_a_partial_answer() -> None:
    report = _report(
        status="partial",
        limitations=[
            {"code": "data_empty", "message": "无数据。", "next_step": "重试。"}
        ],
    )
    assert _kind(None, report=report) == {
        "kind": "partial_answer",
        "reason_code": "report_partial",
    }
    stopped = _kind(None, report=_report(), terminal_reason="model_budget_exhausted")
    assert stopped == {
        "kind": "partial_answer",
        "reason_code": "model_budget_exhausted",
    }


EMPTY = {"error_code": "no_matching_records", "status": "insufficient_evidence"}


def _empty_report(**fields):
    return _report(
        status="partial",
        confirmed_facts=[],
        data_evidence=[],
        limitations=[
            {"code": "data_empty", "message": "无记录。", "next_step": "放宽。"}
        ],
        **fields,
    )


def test_zero_confirmed_rows_is_a_confirmed_none() -> None:
    assert _kind(None, report=_empty_report(), data_result=EMPTY) == {
        "kind": "confirmed_none",
        "reason_code": "no_matching_records",
    }


@pytest.mark.parametrize(
    ("terminal_reason", "data_result", "status", "decision_reason", "answer"),
    [
        (
            None,
            None,
            "incomplete",
            "insufficient_evidence_empty_report",
            ("cannot_answer", "insufficient_evidence_empty_report"),
        ),
        # The retry button reads the stop reason, so the decision keeps it.
        (
            "model_budget_exhausted",
            None,
            "incomplete",
            "model_budget_exhausted",
            ("cannot_answer", "insufficient_evidence_empty_report"),
        ),
        # Confirming that no record matches is an answer.
        (
            None,
            EMPTY,
            "completed",
            "report_partial",
            ("confirmed_none", "no_matching_records"),
        ),
    ],
)
def test_a_report_with_only_limitations_is_no_answer(
    terminal_reason, data_result, status, decision_reason, answer
) -> None:
    """Codex #2241: it was called a partial answer, but answers nothing."""
    report = _empty_report()
    decision = decide_completion(
        final_answer="回答",
        terminal_outcome="insufficient_evidence",
        terminal_reason=terminal_reason,
        review_status="partial",
        report=report,
        company_id=None,
        data_result=data_result,
    )
    assert (decision.task_status, decision.attempt_status) == (status, status)
    assert decision.reason_code == decision_reason
    assert decision.report_location == "report"  # still readable
    assert answer_result(
        decision=decision,
        outcome="insufficient_evidence",
        report=report,
        data_result=data_result,
    ) == dict(zip(("kind", "reason_code"), answer, strict=True))


def test_zero_rows_beside_facts_is_not_a_confirmed_none() -> None:
    assert _kind(None, report=_report(), data_result=EMPTY)["kind"] == "full_answer"


@pytest.mark.parametrize("outcome", ["analyze", "complted", 3])
def test_an_unregistered_outcome_with_a_valid_report_fails_closed(
    monkeypatch, outcome
) -> None:
    warned = []
    monkeypatch.setattr(publication.logger, "warning", lambda *a, **k: warned.append(a))
    approved = CompletionDecision(
        "completed", "completed", "published", "report", "report_validated"
    )
    assert (
        answer_result(
            decision=approved, outcome=outcome, report=_report(), data_result=None
        )
        is None
    )
    assert warned


def test_zero_rows_beside_a_document_finding_is_a_partial_answer() -> None:
    report = _empty_report(
        document_citations=[{"chunk_id": 7, "excerpt": "客户减少采购。"}],
        document_findings=[
            {
                "finding_id": "d1",
                "statement": "客户减少采购。",
                "citation_chunk_ids": [7],
            }
        ],
    )
    assert _kind(None, report=report, data_result=EMPTY) == {
        "kind": "partial_answer",
        "reason_code": "report_partial",
    }
