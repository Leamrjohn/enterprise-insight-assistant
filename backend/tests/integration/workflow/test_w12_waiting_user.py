"""W1-2a: a task that asked the user something waits for the user."""

from datetime import timedelta

import app.modules.conversations.service as conversations_service
import pytest
from app.modules.conversations.models import ConversationMessage
from app.modules.identity.models import User
from app.modules.observability.service import list_company_tasks
from app.modules.workflow.lifecycle.execution import claim_execution
from app.modules.workflow.models import AnalysisTask
from app.modules.workflow.tasks import _save_workflow_result
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session
from tests.integration.conversations.test_conversation_state_snapshot import (
    _conversation,
    _send,
)

# Company setup goes through POST /companies, open to platform admins only.
pytestmark = pytest.mark.usefixtures("platform_admin")

QUESTION = "请问要看哪个时间段？"


def _ask_back(db: Session, task: AnalysisTask) -> None:
    execution = claim_execution(db, task_id=task.id, celery_task_id="c", worker_id="w")
    assert execution is not None
    _save_workflow_result(
        db,
        execution.task,
        execution,
        {
            "plan": {"action": "needs_clarification", "route": None},
            "terminal_result": {
                "outcome": "needs_clarification",
                "missing_fields": ["time_range"],
            },
            "final_answer": QUESTION,
        },
    )
    db.refresh(task)


def _message_status(db: Session, task: AnalysisTask) -> str:
    return (
        db.query(ConversationMessage.status)
        .filter_by(analysis_task_id=task.id)
        .scalar()
    )


def test_a_question_back_waits_for_the_user_and_reaches_the_next_turn(
    client: TestClient, db_session: Session, test_user: User, monkeypatch
) -> None:
    conversation = _conversation(client, db_session, test_user, monkeypatch)
    asked, _ = _send(client, db_session, conversation.id, "销售额是多少？")
    _ask_back(db_session, asked)

    assert (asked.status, asked.stage) == ("waiting_user", "completed")
    # The machine's part is over, so it has an end time like any finished task.
    assert asked.completed_at is not None
    assert asked.execution_attempts[0].status == "completed"
    assert asked.answer_result == {
        "kind": "needs_clarification",
        "reason_code": "needs_clarification",
    }
    message = (
        db_session.query(ConversationMessage).filter_by(analysis_task_id=asked.id).one()
    )
    assert (message.status, message.content) == ("waiting_user", QUESTION)

    url = f"/conversations/{conversation.id}"
    # The page reads both with the new status.
    assert client.get(f"{url}/messages").json()[-1]["status"] == "waiting_user"
    assert client.get(f"{url}/tasks/{asked.id}").json()["status"] == "waiting_user"
    # Nothing runs any more, and asking the same again only asks back again.
    assert client.post(f"{url}/tasks/{asked.id}/cancel").status_code == 409
    assert client.post(f"{url}/tasks/{asked.id}/retry").status_code == 409
    # #341: it waits for an answer, not for budget.
    assert client.post(f"{url}/tasks/{asked.id}/extend-budget").status_code == 409
    assert client.post(f"{url}/tasks/{asked.id}/decline-budget").status_code == 409

    answer, _ = _send(client, db_session, conversation.id, "2025年6月")
    assert QUESTION in [m["content"] for m in answer.context_snapshot["messages"]]
    assert answer.context_snapshot["clarification_missing_fields"] == ["time_range"]


def test_the_dashboard_lists_old_and_new_waiting_tasks_together(
    client: TestClient, db_session: Session, test_user: User, monkeypatch
) -> None:
    conversation = _conversation(client, db_session, test_user, monkeypatch)
    old, _ = _send(client, db_session, conversation.id, "销售额是多少？")
    old.status = "needs_clarification"
    db_session.commit()
    new, _ = _send(client, db_session, conversation.id, "回款是多少？")
    _ask_back(db_session, new)

    for status in ("waiting_user", "needs_clarification"):
        listed = list_company_tasks(
            db_session, company_id=conversation.company_id, status=status
        )
        assert [(t.id, t.status) for t in listed.items] == [
            (new.id, "waiting_user"),
            (old.id, "waiting_user"),
        ]


@pytest.mark.parametrize("status", ["waiting_user", "needs_clarification"])
def test_the_answer_completes_the_task_that_asked(
    client: TestClient, db_session: Session, test_user: User, monkeypatch, status: str
) -> None:
    """#262: it used to stay on the dashboard as waiting for ever."""
    conversation = _conversation(client, db_session, test_user, monkeypatch)
    asked, _ = _send(client, db_session, conversation.id, "销售额是多少？")
    _ask_back(db_session, asked)
    asked.status = status  # needs_clarification: asked before waiting_user existed
    db_session.commit()
    ended_at = asked.completed_at

    answer, _ = _send(client, db_session, conversation.id, "2025年6月")
    db_session.refresh(asked)

    assert (asked.status, asked.clarification_status) == ("completed", "answered")
    assert _message_status(db_session, asked) == "completed"
    # Still recorded as a question back, which ended when it was asked.
    assert asked.answer_result["kind"] == "needs_clarification"
    assert asked.completed_at == ended_at
    waiting = list_company_tasks(
        db_session, company_id=conversation.company_id, status="waiting_user"
    )
    assert waiting.items == []

    # That answer's task failed without using it: the next one still knows what
    # was missing, and the question is in its history.
    answer.status = "failed"
    db_session.commit()
    again, _ = _send(client, db_session, conversation.id, "2025年6月的")
    assert again.context_snapshot["clarification_missing_fields"] == ["time_range"]
    assert QUESTION in [m["content"] for m in again.context_snapshot["messages"]]


def test_one_answer_completes_every_question_asked_since_the_last_message(
    client: TestClient, db_session: Session, test_user: User, monkeypatch
) -> None:
    """Two messages sent before either task ran: both then ask back."""
    conversation = _conversation(client, db_session, test_user, monkeypatch)
    first, _ = _send(client, db_session, conversation.id, "销售额是多少？")
    second, _ = _send(client, db_session, conversation.id, "回款是多少？")
    for task in (first, second):
        _ask_back(db_session, task)

    _send(client, db_session, conversation.id, "2025年6月")

    for task in (first, second):
        db_session.refresh(task)
        assert (task.status, task.clarification_status) == ("completed", "answered")
        assert _message_status(db_session, task) == "completed"


def test_an_answer_leaves_other_waiting_tasks_alone(
    client: TestClient, db_session: Session, test_user: User, monkeypatch
) -> None:
    conversation = _conversation(client, db_session, test_user, monkeypatch)
    old, _ = _send(client, db_session, conversation.id, "销售额是多少？")
    _ask_back(db_session, old)
    # Asked before the user's latest message: answered before #262.
    old.completed_at = conversation.created_at - timedelta(days=1)
    other = client.post(
        "/conversations",
        json={"title": "另一个会话", "data_source_id": conversation.data_source_id},
    ).json()
    elsewhere, _ = _send(client, db_session, other["id"], "回款是多少？")
    _ask_back(db_session, elsewhere)
    db_session.commit()

    _send(client, db_session, conversation.id, "2025年6月")

    for task in (old, elsewhere):
        db_session.refresh(task)
        assert (task.status, task.clarification_status) == ("waiting_user", "waiting")
        assert _message_status(db_session, task) == "waiting_user"


def test_a_question_keeps_waiting_when_its_answer_is_not_saved(
    client: TestClient, db_session: Session, test_user: User, monkeypatch
) -> None:
    conversation = _conversation(client, db_session, test_user, monkeypatch)
    asked, _ = _send(client, db_session, conversation.id, "销售额是多少？")
    _ask_back(db_session, asked)

    def fail(*_args, **_kwargs):
        raise RuntimeError("outbox")

    monkeypatch.setattr(conversations_service, "create_analysis_task_event", fail)
    with pytest.raises(RuntimeError, match="outbox"):
        _send(client, db_session, conversation.id, "2025年6月")

    db_session.refresh(asked)
    assert (asked.status, asked.clarification_status) == ("waiting_user", "waiting")
    assert _message_status(db_session, asked) == "waiting_user"
