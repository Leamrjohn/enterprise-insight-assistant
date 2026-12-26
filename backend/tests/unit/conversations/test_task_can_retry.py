"""Unit tests for Issue #257 / #252 task retryability flag."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from app.modules.analysis.planner.planning import CONTEXT_TOO_LONG_TEXT
from app.modules.conversations import api, service


def _fake_task(
    *,
    status: str,
    result_data: dict | None = None,
    result_summary: str | None = None,
):
    return SimpleNamespace(
        id=11,
        conversation_id=1,
        status=status,
        stage="planning",
        attempt_count=1,
        duration_ms=100,
        error_type=None,
        error_message=None,
        result_summary=result_summary,
        result_data=result_data,
        report=None,
        unfinished_explanation=None,
        budget_wait=None,
        review_request=None,
        created_at=None,
        updated_at=None,
    )


@pytest.mark.parametrize(
    ("task", "expected"),
    [
        pytest.param(
            _fake_task(
                status="failed",
                result_data={
                    "terminal_result": {
                        "outcome": "failed",
                        "stage": "planning",
                        "error_code": "planner_context_budget_exceeded",
                        "retryable": False,
                    },
                    "answer": CONTEXT_TOO_LONG_TEXT,
                },
                result_summary=CONTEXT_TOO_LONG_TEXT,
            ),
            False,
            id="planner_context_too_long",
        ),
        pytest.param(
            _fake_task(
                status="failed",
                result_data={
                    "terminal_result": {
                        "outcome": "failed",
                        "stage": "planning",
                        "error_code": "semantic_review_failed",
                        "retryable": False,
                    },
                    "answer": CONTEXT_TOO_LONG_TEXT,
                },
                result_summary=CONTEXT_TOO_LONG_TEXT,
            ),
            False,
            id="semantic_review_context_too_long",
        ),
        pytest.param(
            _fake_task(
                status="failed",
                result_data={
                    "terminal_result": {
                        "outcome": "failed",
                        "stage": "planning",
                        "error_code": "semantic_review_failed",
                        "retryable": False,
                    },
                    "answer": "本次分析暂未完成，请稍后重试。",
                },
                result_summary="本次分析暂未完成，请稍后重试。",
            ),
            True,
            id="semantic_review_other_failure",
        ),
        pytest.param(
            _fake_task(status="failed", result_data=None),
            True,
            id="generic_failed",
        ),
        pytest.param(
            _fake_task(status="cancelled", result_data=None),
            True,
            id="cancelled",
        ),
        pytest.param(
            _fake_task(
                status="partial",
                result_data={"publication": {"reason_code": "model_budget_exhausted"}},
            ),
            True,
            id="stopped_early_partial",
        ),
        pytest.param(
            _fake_task(
                status="incomplete",
                result_data={"publication": {"reason_code": "task_deadline_exceeded"}},
            ),
            True,
            id="stopped_early_incomplete",
        ),
        pytest.param(
            _fake_task(
                status="completed",
                result_data={
                    "publication": {"reason_code": "human_review_approved"},
                    "terminal_result": {
                        "outcome": "completed",
                        "reason": "model_budget_exhausted",
                    },
                },
            ),
            True,
            id="approved_after_early_stop",
        ),
        pytest.param(
            _fake_task(
                status="completed",
                result_data={
                    "publication": {"reason_code": "human_review_approved"},
                    "terminal_result": {"outcome": "completed", "reason": None},
                },
            ),
            False,
            id="approved_full_answer",
        ),
        pytest.param(
            _fake_task(
                status="completed",
                result_data={
                    "publication": {"reason_code": "human_review_approved"},
                    "terminal_result": {
                        "outcome": "completed",
                        "reason": "planning_too_long",
                    },
                },
            ),
            False,
            id="approved_after_planning_too_long",
        ),
        pytest.param(
            _fake_task(status="completed", result_data={}),
            False,
            id="normal_completed",
        ),
        pytest.param(
            _fake_task(status="running", result_data={}),
            False,
            id="running",
        ),
    ],
)
def test_task_can_retry(task, expected: bool) -> None:
    assert service.task_can_retry(task) is expected


def test_conversation_task_out_exposes_can_retry(monkeypatch) -> None:
    monkeypatch.setattr(api, "get_assistant_message_by_task_id", lambda *a, **k: None)
    monkeypatch.setattr(api, "_task_observability", lambda *a: {})
    monkeypatch.setattr(api, "ConversationTaskOut", SimpleNamespace)

    too_long = _fake_task(
        status="failed",
        result_data={
            "terminal_result": {
                "outcome": "failed",
                "error_code": "planner_context_budget_exceeded",
                "retryable": False,
            },
            "answer": CONTEXT_TOO_LONG_TEXT,
        },
        result_summary=CONTEXT_TOO_LONG_TEXT,
    )
    normal_failed = _fake_task(status="failed", result_data={})

    assert api._conversation_task_out(None, too_long).can_retry is False
    assert api._conversation_task_out(None, normal_failed).can_retry is True


def test_retry_service_rejects_context_too_long_task(monkeypatch) -> None:
    too_long = _fake_task(
        status="failed",
        result_data={
            "terminal_result": {
                "outcome": "failed",
                "error_code": "planner_context_budget_exceeded",
                "retryable": False,
            },
            "answer": CONTEXT_TOO_LONG_TEXT,
        },
        result_summary=CONTEXT_TOO_LONG_TEXT,
    )
    monkeypatch.setattr(
        service, "get_conversation_task_service", lambda *a, **k: too_long
    )
    db = MagicMock()
    db.query.return_value.scalar.return_value = False

    with pytest.raises(ValueError, match="context is too long"):
        service.retry_conversation_task_service(
            db,
            conversation_id=1,
            task_id=11,
            context=SimpleNamespace(),
        )
