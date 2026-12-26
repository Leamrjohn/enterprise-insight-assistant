"""Decision 42 step 2a-1: a task that delivered nothing ends incomplete, not partial."""

from types import SimpleNamespace
from typing import get_args

import pytest
from app.modules.conversations.models import ConversationMessage
from app.modules.conversations.schemas import MessageStatus
from app.modules.conversations.service import _stopped_early
from app.modules.evaluation.observation import _TERMINAL_OUTCOMES
from app.modules.memory.service import PERSISTABLE_MEMORY_STATUSES
from app.modules.observability.schemas import TaskStatusFilter
from app.modules.reviews.schemas import TaskStatus as ReviewTaskStatus
from app.modules.runtime.model_governance import MONTHLY_STOP_CODES
from app.modules.workflow.lifecycle.execution_attempt import TaskExecutionAttempt
from app.modules.workflow.lifecycle.publication import (
    answer_result,
    approved_decision,
    decide_completion,
)
from app.modules.workflow.lifecycle.task_state import (
    TASK_TRANSITIONS,
    require_task_transition,
)
from app.modules.workflow.models import AnalysisTask
from app.modules.workflow.schemas import TaskStatus
from app.modules.workflow.tasks import TERMINAL_TASK_STATUSES
from app.tool_service.history import FINISHED
from tests.unit.workflow.test_publication import _report


def _decision(*, report=None, **kwargs):
    base = {
        "final_answer": "回答",
        "terminal_outcome": "completed",
        "review_status": None,
        "report": report,
        "company_id": None,
    }
    return decide_completion(**(base | kwargs))


def _decide(**kwargs):
    decision = _decision(**kwargs)
    return decision.task_status, decision.attempt_status, decision.report_location


# The three no-answer paths decided in publication (review rejection and model
# budget are covered by test_round2_race_repro and test_tasks).
NO_ANSWER = [
    ("insufficient_evidence", {"terminal_outcome": "insufficient_evidence"}),
    (
        "deterministic_validation_failed",
        {"report": _report(), "deterministic_validation": {"status": "failed"}},
    ),
    ("stopped_early_without_report", {"terminal_reason": "model_budget_exhausted"}),
]


@pytest.mark.parametrize(("name", "kwargs"), NO_ANSWER, ids=[n for n, _ in NO_ANSWER])
def test_a_task_that_delivered_nothing_is_incomplete(name, kwargs) -> None:
    assert _decide(**kwargs) == ("incomplete", "incomplete", "none")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"terminal_reason": "model_budget_exhausted"},
        {"review_status": "partial"},
    ],
    ids=["stopped_early_with_report", "review_partial_with_report"],
)
def test_a_partial_report_is_a_completed_task_with_a_partial_answer(kwargs) -> None:
    # Step 2a-2.  The report itself is complete: the stop or the review makes the
    # answer partial, so it must not read as a full answer.
    report = _report()
    decision = _decision(report=report, **kwargs)
    assert (decision.task_status, decision.attempt_status) == ("completed", "completed")
    assert (decision.publication, decision.report_location) == (
        "published_partial",
        "report",
    )
    result = answer_result(
        decision=decision, outcome="completed", report=report, data_result=None
    )
    assert result is not None and result["kind"] == "partial_answer"


_GAP = {"code": "data_empty", "message": "无数据。", "next_step": "重试。"}
_NO_ANSWER = {"confirmed_facts": [], "data_evidence": [], "limitations": [_GAP]}


@pytest.mark.parametrize(
    ("content", "facts", "kind", "publication"),
    [
        ({}, {}, "full_answer", "published"),
        (
            {},
            {"terminal_reason": "model_budget_exhausted"},
            "partial_answer",
            "published_partial",
        ),
        ({}, {"review_status": "partial"}, "partial_answer", "published_partial"),
        ({"limitations": [_GAP]}, {}, "partial_answer", "published_partial"),
        (_NO_ANSWER, {}, "cannot_answer", "published_partial"),
        (
            _NO_ANSWER,
            {"terminal_reason": "model_budget_exhausted"},
            "cannot_answer",
            "published_partial",
        ),
    ],
)
def test_approving_a_draft_gives_what_it_would_have_had_without_review(
    content, facts, kind, publication
) -> None:
    report = _report(**content)
    facts = {"review_status": "completed", "terminal_reason": None} | facts
    approved = approved_decision(report, None, None, **facts)
    assert approved == _decision(report=report, **facts)
    assert approved.publication == publication
    result = answer_result(
        decision=approved, outcome="completed", report=report, data_result=None
    )
    assert result is not None and result["kind"] == kind


def test_a_reviewed_partial_reply_without_a_report_is_a_partial_answer() -> None:
    # Codex #2202: the user saw a partial written answer, so it is not incomplete.
    decision = _decision(review_status="partial")
    assert (decision.task_status, decision.report_location) == ("completed", "none")
    assert answer_result(
        decision=decision, outcome="completed", report=None, data_result=None
    ) == {"kind": "partial_answer", "reason_code": "review_partial_without_report"}


def test_report_tools_never_read_an_incomplete_task() -> None:
    assert "incomplete" not in FINISHED


def test_incomplete_is_a_registered_terminal_status_everywhere() -> None:
    for literal in (TaskStatus, ReviewTaskStatus, MessageStatus, TaskStatusFilter):
        assert "incomplete" in get_args(literal)
    for model in (AnalysisTask, TaskExecutionAttempt, ConversationMessage):
        checks = [
            str(c.sqltext)
            for c in model.__table__.constraints
            if getattr(c, "sqltext", None) is not None and "status IN" in str(c.sqltext)
        ]
        assert any("'incomplete'" in check for check in checks), model.__name__
    assert "incomplete" in TERMINAL_TASK_STATUSES
    assert TASK_TRANSITIONS["incomplete"] == frozenset()
    require_task_transition("running", "incomplete")
    require_task_transition("awaiting_review", "incomplete")
    with pytest.raises(ValueError):
        require_task_transition("incomplete", "completed")


def test_evaluation_scores_incomplete_as_incomplete_after_53_2() -> None:
    assert _TERMINAL_OUTCOMES["incomplete"] == "incomplete"
    assert _TERMINAL_OUTCOMES["incomplete"] != _TERMINAL_OUTCOMES["partial"]


def test_an_incomplete_task_is_never_saved_to_memory() -> None:
    assert "incomplete" not in PERSISTABLE_MEMORY_STATUSES


@pytest.mark.parametrize(
    ("status", "reason", "retryable"),
    [
        ("incomplete", "model_budget_exhausted", True),
        *(("incomplete", code, True) for code in MONTHLY_STOP_CODES.values()),
        ("incomplete", "task_deadline_exceeded", True),
        ("partial", "model_budget_exhausted", True),
        ("completed", "model_budget_exhausted", True),
        ("completed", "report_partial", False),
        ("completed", "report_validated", False),
        ("incomplete", "deterministic_validation_failed", False),
        ("failed", "model_budget_exhausted", False),
    ],
)
def test_a_task_stopped_early_can_be_retried_with_or_without_a_report(
    status, reason, retryable
) -> None:
    task = SimpleNamespace(
        status=status, result_data={"publication": {"reason_code": reason}}
    )
    assert _stopped_early(task) is retryable
