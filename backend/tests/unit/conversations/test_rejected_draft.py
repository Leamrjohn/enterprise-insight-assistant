from types import SimpleNamespace

import pytest
from app.modules.conversations import api


@pytest.mark.parametrize(
    # W0-2a: a pending draft is hidden from the asker too; approved is the control.
    ("review_status", "shown"),
    [("pending", False), ("rejected", False), ("approved", True)],
)
def test_the_asker_sees_the_reason_but_not_an_unreviewed_draft(
    monkeypatch, review_status, shown
):
    monkeypatch.setattr(api, "get_assistant_message_by_task_id", lambda *a, **k: None)
    monkeypatch.setattr(api, "_task_observability", lambda *a: {})
    monkeypatch.setattr(api, "ConversationTaskOut", SimpleNamespace)
    review = SimpleNamespace(
        id=1,
        status=review_status,
        reason_code="review_policy_strict",
        decision_note="证据不足。",
        reviewed_at=None,
    )
    fields = [
        "id",
        "conversation_id",
        "status",
        "stage",
        "attempt_count",
        "duration_ms",
        "error_type",
        "error_message",
        "result_summary",
        "report",
        "unfinished_explanation",
        "budget_wait",
        "created_at",
        "updated_at",
    ]
    task = SimpleNamespace(
        **dict.fromkeys(fields),
        result_data={"report_draft": {"executive_summary": "草稿"}},
        review_request=review,
    )

    out = api._conversation_task_out(None, task)

    assert (out.report_draft is not None) is shown
    assert out.review.decision_note == "证据不足。"
