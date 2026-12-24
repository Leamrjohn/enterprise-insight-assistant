"""W1-3: what a new task freezes from the request and from the last question."""

import pytest
from app.modules.conversations.state import DEPTH_SNAPSHOT_KEY
from app.modules.identity.models import User
from app.modules.workflow.models import AnalysisTask
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session
from tests.integration.conversations.test_conversation_state_snapshot import (
    _conversation,
    _send,
)

# Company setup goes through POST /companies, open to platform admins only.
pytestmark = pytest.mark.usefixtures("platform_admin")

MISSING = "clarification_missing_fields"


def _finish(db: Session, task: AnalysisTask, status: str, missing=None) -> None:
    task.status = status
    task.clarification_missing_fields = missing
    db.commit()


def test_the_switch_is_frozen_and_a_retry_keeps_it(
    client: TestClient, db_session: Session, test_user: User, monkeypatch
) -> None:
    conversation = _conversation(client, db_session, test_user, monkeypatch)
    plain, _ = _send(client, db_session, conversation.id, "6月销售额")
    assert DEPTH_SNAPSHOT_KEY not in plain.context_snapshot

    url = f"/conversations/{conversation.id}"
    body = {"content": "分析6月销售额", "analysis_depth": "diagnostic"}
    sent = client.post(f"{url}/messages", json=body)
    assert sent.status_code == 202
    task = db_session.get(AnalysisTask, sent.json()["task_id"])
    assert task is not None
    assert task.context_snapshot[DEPTH_SNAPSHOT_KEY] == "diagnostic"

    _finish(db_session, task, "failed")
    retried = client.post(f"{url}/tasks/{task.id}/retry")
    assert retried.status_code == 202
    retry = db_session.get(AnalysisTask, retried.json()["task_id"])
    assert retry is not None
    assert retry.context_snapshot[DEPTH_SNAPSHOT_KEY] == "diagnostic"


def test_the_answer_to_a_question_carries_what_was_missing(
    client: TestClient, db_session: Session, test_user: User, monkeypatch
) -> None:
    conversation = _conversation(client, db_session, test_user, monkeypatch)
    asked, _ = _send(client, db_session, conversation.id, "销售额是多少？")
    assert MISSING not in asked.context_snapshot
    _finish(db_session, asked, "needs_clarification", ["time_range"])

    # The first reply's task failed: the question is still unanswered.
    failed, _ = _send(client, db_session, conversation.id, "6月")
    assert failed.context_snapshot[MISSING] == ["time_range"]
    _finish(db_session, failed, "failed")
    answered, _ = _send(client, db_session, conversation.id, "2025年6月")
    assert answered.context_snapshot[MISSING] == ["time_range"]

    # While it runs, and once it ended, nothing is pending any more.
    running, _ = _send(client, db_session, conversation.id, "华东呢？")
    assert MISSING not in running.context_snapshot
    _finish(db_session, answered, "completed")
    _finish(db_session, running, "incomplete")
    later, _ = _send(client, db_session, conversation.id, "7月呢？")
    assert MISSING not in later.context_snapshot


def test_another_conversations_question_is_not_read(
    client: TestClient, db_session: Session, test_user: User, monkeypatch
) -> None:
    first = _conversation(client, db_session, test_user, monkeypatch)
    asked, _ = _send(client, db_session, first.id, "销售额是多少？")
    _finish(db_session, asked, "needs_clarification", ["time_range"])

    other = client.post(
        "/conversations",
        json={"title": "另一个", "data_source_id": first.data_source_id},
    ).json()["id"]
    task, _ = _send(client, db_session, other, "6月")
    assert MISSING not in task.context_snapshot
