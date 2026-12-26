import pytest

"""C9c: a new task freezes the summary items that sit before its history."""

from app.core.settings import get_settings
from app.db.session import set_tenant_scope
from app.modules.conversations.models import ConversationMessage
from app.modules.conversations.summary import (
    SUMMARY_SNAPSHOT_KEY,
    empty_summary,
    save_summary,
)
from app.modules.identity.models import User
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session
from tests.integration.conversations.test_conversation_state_snapshot import (
    _conversation,
    _send,
)

# Company setup goes through POST /companies, open to platform admins only.
pytestmark = pytest.mark.usefixtures("platform_admin")


def _history(db_session: Session, conversation_id: int, count: int) -> list[int]:
    messages = [
        ConversationMessage(
            conversation_id=conversation_id,
            role="user" if i % 2 == 0 else "assistant",
            content=f"第{i + 1}条",
            status="completed",
        )
        for i in range(count)
    ]
    db_session.add_all(messages)
    db_session.flush()
    return [m.id for m in messages]


def test_off_freezes_no_summary(
    client: TestClient, db_session: Session, test_user: User, monkeypatch
) -> None:
    monkeypatch.setattr(get_settings(), "conversation_summary_mode", "off")
    conversation = _conversation(client, db_session, test_user, monkeypatch)
    _history(db_session, conversation.id, 10)
    task, _ = _send(client, db_session, conversation.id, "8月销售额是多少？")

    assert SUMMARY_SNAPSHOT_KEY not in task.context_snapshot


def test_shadow_freezes_only_items_older_than_the_history(
    client: TestClient, db_session: Session, test_user: User, monkeypatch
) -> None:
    monkeypatch.setattr(get_settings(), "conversation_summary_mode", "shadow")
    conversation = _conversation(client, db_session, test_user, monkeypatch)
    ids = _history(db_session, conversation.id, 10)
    summary = empty_summary()
    summary["items"] = [
        {"text": "用户只看华东区", "source_message_ids": [ids[0]]},
        # ids[2] is the oldest of the last eight, still in the history.
        {"text": "重复的要点", "source_message_ids": [ids[1], ids[2]]},
    ]
    set_tenant_scope(db_session, conversation.company_id)
    assert save_summary(
        db_session,
        conversation_id=conversation.id,
        company_id=conversation.company_id,
        summary=summary,
        expected_version=0,
    )

    task, _ = _send(client, db_session, conversation.id, "8月销售额是多少？")

    assert task.context_snapshot[SUMMARY_SNAPSHOT_KEY] == {
        "version": 1,
        "items": ["用户只看华东区"],
    }


def test_a_request_the_length_budget_pushed_out_still_applies(
    client: TestClient, db_session: Session, test_user: User, monkeypatch
) -> None:
    # N-15: by count all three messages fit, but the long ones push the first
    # out by length; its "只看华东区" must still reach the task.
    conversation = _conversation(client, db_session, test_user, monkeypatch)
    db_session.add_all(
        [
            ConversationMessage(
                conversation_id=conversation.id,
                role="user",
                content="以后只看华东区。",
                status="completed",
            ),
            *(
                ConversationMessage(
                    conversation_id=conversation.id,
                    role="user",
                    content=f"第{i}段材料：" + "数" * 1990,
                    status="completed",
                )
                for i in range(3)
            ),
        ]
    )
    db_session.flush()

    task, _ = _send(client, db_session, conversation.id, "8月销售额是多少？")

    shown = [m["content"] for m in task.context_snapshot["messages"]]
    assert "以后只看华东区。" not in shown
    assert [c["content"] for c in task.context_snapshot["standing_constraints"]] == [
        "以后只看华东区。"
    ]


def test_the_systems_own_question_is_in_the_history(
    client: TestClient, db_session: Session, test_user: User, monkeypatch
) -> None:
    # N-15: "华东" only makes sense next to the question it answers.
    conversation = _conversation(client, db_session, test_user, monkeypatch)
    db_session.add_all(
        [
            ConversationMessage(
                conversation_id=conversation.id,
                role="user",
                content="销售额是多少？",
                status="completed",
            ),
            ConversationMessage(
                conversation_id=conversation.id,
                role="assistant",
                content="请问要看哪个地区？",
                status="needs_clarification",
            ),
        ]
    )
    db_session.flush()

    task, _ = _send(client, db_session, conversation.id, "华东")

    shown = [m["content"] for m in task.context_snapshot["messages"]]
    assert "请问要看哪个地区？" in shown


@pytest.mark.parametrize(
    "covered, mode, promised",
    [(20, "enforce", True), (3, "enforce", False), (20, "shadow", False)],
)
def test_a_complete_history_is_promised_only_with_a_summary_that_reaches_it(
    client: TestClient,
    db_session: Session,
    test_user: User,
    monkeypatch,
    covered: int,
    mode: str,
    promised: bool,
) -> None:
    """#302: otherwise the task gets exactly what it gets with the switch off."""
    monkeypatch.setattr(get_settings(), "conversation_summary_mode", mode)
    conversation = _conversation(client, db_session, test_user, monkeypatch)
    ids = _history(db_session, conversation.id, 24)
    for message in db_session.query(ConversationMessage).filter(
        ConversationMessage.id.in_(ids)
    ):
        message.content = f"{message.content}：" + "华东区销售额" * 15
    summary = empty_summary()
    summary["items"] = [{"text": "最早问过华东", "source_message_ids": [ids[0]]}]
    summary["covered_through"] = summary["complete_through"] = ids[covered - 1]
    set_tenant_scope(db_session, conversation.company_id)
    assert save_summary(
        db_session,
        conversation_id=conversation.id,
        company_id=conversation.company_id,
        summary=summary,
        expected_version=0,
    )
    monkeypatch.setattr(get_settings(), "complete_history_window_enabled", True)
    task, _ = _send(client, db_session, conversation.id, "8月销售额是多少？")
    context = task.context_snapshot

    assert context[SUMMARY_SNAPSHOT_KEY]["items"] == ["最早问过华东"]
    assert context.get("history_complete", False) is promised
    assert ("history_truncated" in context) is not promised
    shown = [m["id"] for m in context["messages"]]
    if promised:
        assert all(i in shown or i <= ids[covered - 1] for i in ids)
    else:
        assert context["version"] == "2.0"
        assert set(shown) <= set(ids[-8:])


def test_a_new_conversation_starts_with_a_complete_history(
    client: TestClient, db_session: Session, test_user: User, monkeypatch
) -> None:
    monkeypatch.setattr(get_settings(), "complete_history_window_enabled", True)
    conversation = _conversation(client, db_session, test_user, monkeypatch)
    task, _ = _send(client, db_session, conversation.id, "8月销售额是多少？")
    assert task.context_snapshot["history_complete"] is True
    assert task.context_snapshot["messages"] == []
