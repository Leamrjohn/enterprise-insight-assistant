"""W0-2a reproduction: where an unreviewed report's text reaches its asker.

Each test states the agreed behaviour, so it fails while the leak exists.
"""

import pytest
from app.core.settings import get_settings
from app.db.session import set_tenant_scope
from app.modules.conversations.models import ConversationMessage
from app.modules.conversations.summary import (
    SUMMARY_SNAPSHOT_KEY,
    empty_summary,
    save_summary,
)
from app.modules.reviews.models import ReviewRequest
from app.modules.workflow.models import AnalysisTask
from app.modules.workflow.summary_tasks import run_summary
from tests.integration.conversations.test_conversation_state_snapshot import (
    _conversation,
    _send,
)
from tests.integration.conversations.test_conversation_summary_snapshot import _history
from tests.integration.workflow.test_summary_task import FakeGateway, _ids, _task
from tests.unit.workflow.test_worker_terminal_result import _save_company_report

# Company setup goes through POST /companies, open to platform admins only.
pytestmark = pytest.mark.usefixtures("platform_admin")

SECRET = "UNREVIEWED-CONCLUSION"


def _hold(db, task, message, review_status="pending", task_status="awaiting_review"):
    """The rows today's worker leaves for a report held for review."""
    task.status = task_status
    task.result_summary = SECRET
    task.result_data = {
        "answer": SECRET,
        "report_draft": {"executive_summary": SECRET},
    }
    message.status = "awaiting_review"
    message.content = SECRET
    db.add(
        ReviewRequest(
            task_id=task.id,
            company_id=task.company_id,
            status=review_status,
            reason_code="review_policy_strict",
        )
    )
    db.flush()


def _assistant(db, task):
    return (
        db.query(ConversationMessage)
        .filter_by(analysis_task_id=task.id, role="assistant")
        .one()
    )


@pytest.fixture
def held(client, db_session, test_user, monkeypatch):
    conversation = _conversation(client, db_session, test_user, monkeypatch)
    task, _ = _send(client, db_session, conversation.id, "8月销售额为什么下降？")
    _hold(db_session, task, _assistant(db_session, task))
    return conversation, task


def test_worker_writes_no_draft_text_where_the_asker_reads(monkeypatch):
    written = {}
    from app.modules.workflow import tasks

    monkeypatch.setattr(
        tasks, "_sync_assistant_message", lambda *a, **k: written.update(k)
    )
    record, _ = _save_company_report(
        monkeypatch, limitations=[], output_settings=("answer", "strict")
    )
    assert record.status == "awaiting_review"
    assert record.result_data["answer"] == "待审核结论。"  # kept for publishing
    assert record.result_summary != "待审核结论。"
    assert written["content"] != "待审核结论。"


@pytest.mark.parametrize(
    "field", ["result_summary", "assistant_content", "report_draft"]
)
def test_task_detail_hides_the_draft(client, held, field):
    conversation, task = held
    body = client.get(f"/conversations/{conversation.id}/tasks/{task.id}").json()
    assert SECRET not in str(body[field])


def test_message_list_hides_the_draft(client, held):
    conversation, _ = held
    assert SECRET not in client.get(f"/conversations/{conversation.id}/messages").text


def test_cancel_response_hides_the_draft(client, db_session, held):
    # State built by hand: what F6's cancel/finish race can leave behind.
    conversation, task = held
    task.status = "running"
    db_session.flush()
    response = client.post(f"/conversations/{conversation.id}/tasks/{task.id}/cancel")
    assert response.status_code == 200
    assert SECRET not in response.text


def _summary_conversation(client, db, user, monkeypatch, review_status, sources):
    """Ten messages; the second is a report's; returns (conversation, held task)."""
    monkeypatch.setattr(get_settings(), "conversation_summary_mode", "enforce")
    conversation = _conversation(client, db, user, monkeypatch)
    ids = _history(db, conversation.id, 10)
    held = AnalysisTask(
        user_id=user.id,
        company_id=conversation.company_id,
        conversation_id=conversation.id,
        question="原因？",
        status="completed",
        stage="completed",
    )
    db.add(held)
    db.flush()
    message = db.get(ConversationMessage, ids[1])
    message.analysis_task_id = held.id
    _hold(db, held, message, review_status, "partial")
    message.status = "completed"  # keeps the history window the same in every case
    summary = empty_summary()
    summary["items"] = [
        {"text": SECRET, "source_message_ids": [ids[i] for i in sources]},
    ]
    set_tenant_scope(db, conversation.company_id)
    assert save_summary(
        db,
        conversation_id=conversation.id,
        company_id=conversation.company_id,
        summary=summary,
        expected_version=0,
    )
    return conversation


@pytest.mark.parametrize(
    "review_status, sources, shown",
    [
        ("pending", [1], False),
        ("rejected", [1], False),
        ("pending", [0], False),  # the old summary cited the wrong message
        ("approved", [1], True),  # control
    ],
)
def test_planner_summary_follows_the_review(
    client, db_session, test_user, monkeypatch, review_status, sources, shown
):
    conversation = _summary_conversation(
        client, db_session, test_user, monkeypatch, review_status, sources
    )
    task, _ = _send(client, db_session, conversation.id, "9月呢？")
    frozen = task.context_snapshot[SUMMARY_SNAPSHOT_KEY]["items"]
    assert (SECRET in frozen) is shown


def test_a_retry_does_not_bring_a_rejected_item_back(
    client, db_session, test_user, monkeypatch
):
    conversation = _summary_conversation(
        client, db_session, test_user, monkeypatch, "rejected", [1]
    )
    task, _ = _send(client, db_session, conversation.id, "9月呢？")
    # A snapshot frozen before the rejection.
    snapshot = dict(task.context_snapshot)
    snapshot[SUMMARY_SNAPSHOT_KEY] = {"version": 1, "items": [SECRET]}
    task.context_snapshot = snapshot
    task.status = "failed"
    db_session.flush()
    response = client.post(f"/conversations/{conversation.id}/tasks/{task.id}/retry")
    assert response.status_code == 202
    retry = db_session.get(AnalysisTask, response.json()["task_id"])
    assert SECRET not in str(retry.context_snapshot)


def test_the_summary_model_never_sees_the_draft(db_session):
    task = _task(db_session, 12)
    message = db_session.get(ConversationMessage, _ids(db_session, task)[1])
    message.analysis_task_id = task.id
    _hold(db_session, task, message)
    gateway = FakeGateway([])
    run_summary(db_session, task.id, gateway)
    assert gateway.prompts  # the job did call the (fake) model
    assert SECRET not in gateway.prompts[0]
