"""W4-4: the task view explains an unfinished task from its saved codes only."""

import json
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from app.core.settings import get_settings
from app.modules.workflow.lifecycle import explanation
from app.modules.workflow.lifecycle.checkpoint import WorkflowCheckpoint
from app.modules.workflow.lifecycle.execution_attempt import TaskExecutionAttempt
from sqlalchemy import text
from tests.integration.conversations.test_conversation_state_snapshot import (
    _conversation,
    _send,
)

# Company setup goes through POST /companies, open to platform admins only.
pytestmark = pytest.mark.usefixtures("platform_admin")

SECRET = "SECRET-CONTENT"
STATE = {
    "plan": {"route": "hybrid", "resolved_question": SECRET},
    "data_result": {
        "status": "ready",
        "evidence": [{"sql": SECRET, "rows": [[SECRET]]}],
    },
    "knowledge_result": {
        "status": "failed",
        "error_code": "tool_document_current_authorization_denied",
        "error": SECRET,
    },
    "review_result": {"review_outcome": "partial", "report": {"text": SECRET}},
    "final_answer": SECRET,
}


@pytest.fixture
def view(client, db_session, test_user, monkeypatch):
    """Ends a task that saved STATE, then returns its explanation from the API."""
    monkeypatch.setattr(get_settings(), "unfinished_explanation_enabled", True)
    conversation = _conversation(client, db_session, test_user, monkeypatch)
    task, _ = _send(client, db_session, conversation.id, "8月销售额为什么下降？")
    attempt = TaskExecutionAttempt(
        task_id=task.id,
        execution_id=str(uuid4()),
        status="failed",
        lease_expires_at=datetime.now(UTC),
    )
    db_session.add(attempt)
    db_session.flush()
    # The last row has no graph state: a retry's own checkpoint.
    for sequence, patch in enumerate([{"workflow_state": STATE}, {"note": 1}]):
        db_session.add(
            WorkflowCheckpoint(
                execution_attempt_id=attempt.id,
                sequence=sequence,
                state_patch=patch,
                task_input_fingerprint="f",
            )
        )

    def end(status, **fields):
        task.status = status
        for name, value in fields.items():
            setattr(task, name, value)
        db_session.flush()
        response = client.get(f"/conversations/{conversation.id}/tasks/{task.id}")
        assert response.status_code == 200
        return response.json()["unfinished_explanation"]

    return end


def test_an_unfinished_task_is_explained_without_its_contents(view):
    note = view("failed", error_type="TaskDeadlineExceeded", error_message=SECRET)
    assert note == {
        "wanted": "回答你的问题：8月销售额为什么下降？",
        "done": [
            "理解问题，定下查询计划。",
            "尝试查询经营数据。",
            "尝试检索公司资料。",
            "核对查到的内容。",
        ],
        "met": [
            "经营数据查到了内容，但没有形成可以发布的结论。",
            "公司资料这次没有取到可用的结果。",
        ],
        "stopped": "本次分析超过了总时限，所以停止。",
        "advice": "把问题拆小，或缩小时间范围、指标和对象后重新提问。",
    }
    assert SECRET not in json.dumps(note)


def test_a_cancelled_task_says_so(view):
    note = view("cancelled", error_type="RetryableAnalysisTaskError")
    assert note["stopped"] == "本次分析被取消。"


def test_a_finished_task_has_none(view):
    assert view("completed") is None


def test_a_failed_query_leaves_the_rest_of_the_view(view, monkeypatch):
    monkeypatch.setattr(
        explanation, "_journal", lambda db, *, task_id: db.execute(text("SELECT 1/0"))
    )
    assert view("failed") is None  # and the view itself still answered 200


def test_nothing_when_the_switch_is_off(view, monkeypatch):
    monkeypatch.setattr(get_settings(), "unfinished_explanation_enabled", False)
    assert view("failed") is None
