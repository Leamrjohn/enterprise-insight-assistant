"""#266: what a cancelled or failed question asked to keep still reaches the Planner."""

import pytest
from app.core.settings import get_settings
from app.db.session import set_tenant_scope
from app.modules.conversations.models import ConversationMessage
from app.modules.conversations.state import (
    STATE_SNAPSHOT_KEY,
    empty_state,
    save_state,
)
from app.modules.conversations.state_update import apply_update, mark_read
from app.modules.workflow import tasks
from app.modules.workflow.orchestration import nodes
from app.modules.workflow.orchestration.nodes.state_extract import _Message
from sqlalchemy.orm.attributes import flag_modified
from tests.integration.conversations.test_conversation_state_snapshot import (
    _conversation,
    _send,
)

# Company setup goes through POST /companies, open to platform admins only.
pytestmark = pytest.mark.usefixtures("platform_admin")
EAST = {
    "dimension": "region",
    "op": "include",
    "value": "华东",
    "quote": "只看华东",
}


@pytest.fixture
def chat(client, db_session, test_user, monkeypatch):
    monkeypatch.setattr(get_settings(), "conversation_state_mode", "enforce")
    conversation = _conversation(client, db_session, test_user, monkeypatch)

    def ask(text):
        return _send(client, db_session, conversation.id, text)

    def publish(task, message_id, *updates):
        """What a task whose extraction worked saves when it is published."""
        frozen = task.context_snapshot[STATE_SNAPSHOT_KEY]
        asked = _Message(id=message_id, role="user", content=task.question)
        items = [{**item, "source_message_id": message_id} for item in updates]
        state, rejected = apply_update(frozen["state"], items, [asked])
        state = mark_read(state, items, rejected, asked)
        set_tenant_scope(db_session, conversation.company_id)
        tasks._save_conversation_state(db_session, task, state)
        task.status = "completed"  # no longer counts towards the inflight limit
        db_session.commit()

    def leave_the_window():
        # Messages only: nine more tasks would exceed the inflight limit.
        db_session.add_all(
            ConversationMessage(
                conversation_id=conversation.id,
                role="user",
                content=f"第{i}个月销售额？",
                status="completed",
            )
            for i in range(9)
        )
        db_session.commit()

    def planned(task):
        """What the Planner reads, the extraction of the question itself aside."""
        context = task.context_snapshot
        return nodes.planning_context._conversation(
            {
                "conversation_context": context,
                "conversation_state": context[STATE_SNAPSHOT_KEY]["state"],
            }  # type: ignore[typeddict-item]
        )

    chat = type("Chat", (), {})()
    chat.id, chat.company_id = conversation.id, conversation.company_id
    chat.ask, chat.publish, chat.planned = ask, publish, planned
    chat.leave_the_window = leave_the_window
    return chat


def test_a_cancelled_question_keeps_its_standing_request(client, chat):
    task, message_id = chat.ask("以后只看华东。")
    cancelled = client.post(f"/conversations/{chat.id}/tasks/{task.id}/cancel")
    assert cancelled.status_code == 200
    chat.leave_the_window()

    planned = chat.planned(chat.ask("8月销售额是多少？")[0])
    assert planned["standing_constraints"] == [
        {"id": message_id, "content": "以后只看华东。"}
    ]


def test_only_what_the_state_does_not_hold_is_shown_beside_it(chat):
    chat.publish(*chat.ask("以后只看华东。"), EAST)
    tax, tax_id = chat.ask("以后都按含税金额。")
    chat.publish(tax, tax_id)
    chat.leave_the_window()

    planned = chat.planned(chat.ask("8月销售额是多少？")[0])
    assert planned["conversation_state"]["constraints"]["region"]["value"] == "华东"
    assert [c["id"] for c in planned["standing_constraints"]] == [tax_id]


def test_requests_the_state_holds_do_not_push_out_an_unread_one(chat):
    _, unread_id = chat.ask("以后都按含税金额。")
    for _ in range(6):
        chat.publish(*chat.ask("以后只看华东。"), EAST)
    chat.leave_the_window()

    planned = chat.planned(chat.ask("8月销售额是多少？")[0])
    assert [c["id"] for c in planned["standing_constraints"]] == [unread_id]


def test_a_conversation_from_before_reads_were_recorded_stays_as_it_was(
    db_session, chat
):
    old, _ = chat.ask("以后只看华东。")
    for key in ("reads_since_message_id", "standing_constraints"):
        del old.context_snapshot[STATE_SNAPSHOT_KEY][key]
    flag_modified(old, "context_snapshot")
    db_session.commit()
    # Saved by the old code, and withdrawn since: no record of either.
    set_tenant_scope(db_session, chat.company_id)
    assert save_state(
        db_session,
        conversation_id=chat.id,
        company_id=chat.company_id,
        state=empty_state(),
        expected_version=0,
    )
    chat.leave_the_window()

    planned = chat.planned(chat.ask("8月销售额是多少？")[0])
    assert "standing_constraints" not in planned
