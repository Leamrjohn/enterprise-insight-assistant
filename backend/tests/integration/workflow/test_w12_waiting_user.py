"""W1-2a: a task that asked the user something waits for the user."""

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
