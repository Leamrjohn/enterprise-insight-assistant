"""#265: two questions of one conversation run at once; both keep what they said.

Both tasks freeze the state before either has saved, so the second save always
finds a version it did not read.
"""

from types import SimpleNamespace

import pytest
from app.db.session import set_tenant_scope
from app.modules.conversations.state import (
    STATE_SNAPSHOT_KEY,
    empty_state,
    load_state,
)
from app.modules.conversations.state_update import apply_update
from app.modules.workflow import tasks
from tests.integration.conversations.test_conversation_state import _conversation

EARLIER, LATER = 11, 13
SAID = {
    EARLIER: "以后只看华东，只看战略客户",
    LATER: "后面都看华南，客户不用限定了",
}


def _item(dimension: str, op: str, value: str | None, message_id: int, quote: str):
    return {
        "dimension": dimension,
        "op": op,
        "value": value,
        "source_message_id": message_id,
        "quote": quote,
    }


EAST = _item("region", "include", "华东", EARLIER, "只看华东")
KEY_CUSTOMERS = _item("customer_tier", "include", "战略", EARLIER, "只看战略客户")
SOUTH = _item("region", "include", "华南", LATER, "都看华南")
ANY_CUSTOMER = _item("customer_tier", "clear", None, LATER, "客户不用限定了")


@pytest.fixture
def publish(db_session):
    conversation = _conversation(db_session, "265")
    set_tenant_scope(db_session, conversation.company_id)

    def _publish(message_id: int, updates: list[dict], period: str) -> None:
        """What a task frozen on the empty state saves when it is published."""
        frozen = {"state": empty_state(), "version": 0, "message_id": message_id}
        messages = [
            SimpleNamespace(id=message_id, role="user", content=SAID[message_id])
        ]
        state, rejected = apply_update(frozen["state"], updates, messages)
        assert rejected == []
        record = SimpleNamespace(
            id=None,
            conversation_id=conversation.id,
            company_id=conversation.company_id,
            context_snapshot={STATE_SNAPSHOT_KEY: frozen},
        )
        result = {
            "conversation_state": state,
            "plan": {"evaluation_scope": {"entities": [], "period": period}},
        }
        tasks._save_conversation_state(
            db_session, record, tasks._state_with_subject(result, message_id)
        )

    _publish.stored = lambda: load_state(db_session, conversation.id).state
    return _publish


@pytest.mark.parametrize("first", [EARLIER, LATER])
def test_the_later_message_wins_whichever_task_saves_first(publish, first):
    saves = {
        EARLIER: lambda: publish(EARLIER, [EAST, KEY_CUSTOMERS], "2025-07"),
        LATER: lambda: publish(LATER, [SOUTH, ANY_CUSTOMER], "2025-08"),
    }
    saves.pop(first)()
    saves.popitem()[1]()

    state = publish.stored()
    # The withdrawn customer tier stays withdrawn, though it was saved later.
    assert set(state["constraints"]) == {"region"}
    assert state["constraints"]["region"]["value"] == "华南"
    assert state["subject"]["period"] == "2025-08"


@pytest.mark.parametrize("first", [EARLIER, LATER])
def test_each_task_keeps_the_dimension_only_it_set(publish, first):
    saves = {
        EARLIER: lambda: publish(EARLIER, [KEY_CUSTOMERS], "2025-07"),
        LATER: lambda: publish(LATER, [SOUTH], "2025-08"),
    }
    saves.pop(first)()
    saves.popitem()[1]()

    constraints = publish.stored()["constraints"]
    assert {d: c["value"] for d, c in constraints.items()} == {
        "region": "华南",
        "customer_tier": "战略",
    }
