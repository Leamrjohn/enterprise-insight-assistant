"""#266: a standing request the conversation state does not hold stays beside it."""

import json
from types import SimpleNamespace

import pytest
from app.core.exceptions import RetryableModelError
from app.core.settings import get_settings
from app.modules.conversations.service import find_standing_constraints
from app.modules.conversations.state import STATE_SNAPSHOT_KEY, empty_state
from app.modules.conversations.state_update import (
    apply_update,
    mark_read,
    merge_states,
    still_standing,
)
from app.modules.workflow.orchestration import nodes


def _item(value: str | None, message_id: int = 1, *, quote: str, **changes) -> dict:
    return {
        "dimension": "region",
        "op": "include" if value else "clear",
        "value": value,
        "source_message_id": message_id,
        "quote": quote,
        **changes,
    }


def _read(content: str, *updates: dict, state: dict | None = None, message_id: int = 1):
    """The state after a successful extraction of one message."""
    message = SimpleNamespace(id=message_id, role="user", content=content)
    new, rejected = apply_update(state or empty_state(), list(updates), [message])
    return mark_read(new, list(updates), rejected, message)


@pytest.mark.parametrize(
    ("content", "value", "left"),
    [
        ("以后只看华东", "华东", ""),
        # The rest is the question of that turn, not a standing request.
        ("以后只看华东。8月销售额是多少？", "华东", ""),
        ("以后只看华东，都按含税金额", "华东", "以后都按含税金额"),
        ("以后只看华东并且都按含税金额", "华东", "以后都按含税金额"),
        ("以后只看华东，同时排除取消订单", "华东", "以后同时排除取消订单"),
        # The value again: with another request it stays, by itself it does not.
        ("以后只看华东；只分析华东客户投诉", "华东", "以后只分析华东客户投诉"),
        ("以后只看华东，记住都只看华东区。华东8月销售额？", "华东", ""),
        ("  以后只看华东，都按含税金额", "华东", "以后都按含税金额"),
        # Nothing taken: no dimension of the state holds it.
        ("以后都按含税金额", None, "以后都按含税金额"),
        # The extractor judged the scope to be about this question only.
        ("8月只看华东是多少？", None, ""),
    ],
)
def test_only_what_the_state_took_is_left_out(content, value, left):
    updates = [_item(value, quote=value)] if value else []
    assert still_standing(_read(content, *updates), 1, content.strip()) == left


@pytest.mark.parametrize(
    ("content", "quote"),
    [
        # The quote, or the value in it, fits two places: which one is unknown.
        ("只看华东的投诉；以后只看华东", "只看华东"),
        ("以后只看华东；只看华东的投诉", "只看华东"),
        ("以后只看华东；只看华东的投诉", "以后只看华东；只看华东的投诉"),
        ("以后只看华东；只看华东的投诉", "华东"),
    ],
)
def test_a_request_is_not_dropped_for_a_quote_that_fits_two_places(content, quote):
    left = still_standing(_read(content, _item("华东", quote=quote)), 1, content)
    assert "只看华东的投诉" in left
    assert left.count("华东") == 1


def test_a_message_without_a_successful_extraction_stays_whole():
    content = "8月只看华东是多少？"
    assert still_standing(empty_state(), 1, content) == content


def test_a_proposal_the_code_turned_down_leaves_the_request():
    content = "只看华东，只看含税金额"
    tax = _item("含税", quote="只看含税金额", dimension="tax")
    state = _read(content, _item("华东", quote="只看华东"), tax)
    assert still_standing(state, 1, content) == "只看含税金额"


@pytest.mark.parametrize(
    "later", [_item("华南", 3, quote="改看华南"), _item(None, 3, quote="区域不限了")]
)
def test_a_replaced_or_withdrawn_request_does_not_come_back(later):
    state = _read("以后只看华东", _item("华东", quote="只看华东"))
    state = _read("区域不限了，改看华南", later, state=state, message_id=3)
    assert still_standing(state, 1, "以后只看华东") == ""


def test_an_update_older_than_the_state_counts_as_dealt_with():
    state = _read("改看华南", _item("华南", 3, quote="改看华南"), message_id=3)
    state = _read("以后只看华东", _item("华东", quote="只看华东"), state=state)
    assert state["constraints"]["region"]["value"] == "华南"
    assert still_standing(state, 1, "以后只看华东") == ""


def test_a_value_taken_from_an_earlier_message_is_not_a_full_reading_of_it():
    earlier = SimpleNamespace(id=1, role="user", content="只看华东，只看含税金额")
    current = SimpleNamespace(id=3, role="user", content="那8月呢？")
    updates = [_item("华东", quote="只看华东")]
    state, rejected = apply_update(empty_state(), updates, [earlier, current])
    state = mark_read(state, updates, rejected, current, history=[earlier])
    assert state["clock"]["read"] == {"1": {"taken": [[2, "华东"]], "done": False}}
    assert still_standing(state, 1, earlier.content) == "只看含税金额"


def test_a_merge_keeps_what_either_task_has_read():
    east = _read("以后只看华东", _item("华东", quote="只看华东"))
    tax = _read("以后都按含税金额", message_id=3)
    for merged in (merge_states(east, tax), merge_states(tax, east)):
        assert set(merged["clock"]["read"]) == {"1", "3"}
        assert merged["constraints"] == east["constraints"]
    assert merge_states(east, east) == east


def test_requests_already_held_do_not_use_up_the_limit():
    messages = [
        SimpleNamespace(id=i, role="user", content=f"以后只看第{i}区")
        for i in range(1, 9)
    ]
    found = find_standing_constraints(messages, keep=lambda item: item["id"] < 3)
    assert [item["id"] for item in found] == [1, 2]


def _planned(monkeypatch, frozen: dict, extracted: dict, mode: str = "enforce"):
    monkeypatch.setattr(get_settings(), "conversation_state_mode", mode)
    context = {
        "messages": [],
        "standing_constraints": [{"id": 5, "content": "以后只看华东"}],
        STATE_SNAPSHOT_KEY: {
            "state": empty_state(),
            "version": 0,
            "message_id": 9,
            **frozen,
        },
    }
    return nodes.planning_context._conversation(
        {"conversation_context": context, "conversation_state": extracted}  # type: ignore[typeddict-item]
    )


UNREAD = {"id": 5, "content": "以后只看华东"}
FROZEN = {
    "tracked_since_message_id": 1,
    "reads_since_message_id": 3,
    "standing_constraints": [UNREAD],
}


def test_enforce_shows_a_request_no_extraction_read(monkeypatch):
    planned = _planned(monkeypatch, FROZEN, empty_state())
    assert planned == {
        "messages": [],
        "standing_constraints": [UNREAD],
        "conversation_state": empty_state(),
    }


def test_enforce_shows_the_request_once_when_the_state_holds_it(monkeypatch):
    held = _read("以后只看华东", _item("华东", 5, quote="只看华东"), message_id=5)
    planned = _planned(monkeypatch, FROZEN, held)
    assert planned is not None
    assert "standing_constraints" not in planned
    assert "clock" not in planned["conversation_state"]


def test_before_reads_were_recorded_nothing_is_brought_back(monkeypatch):
    frozen = {**FROZEN, "reads_since_message_id": 7}
    planned = _planned(monkeypatch, frozen, empty_state())
    assert planned is not None
    assert "standing_constraints" not in planned


def test_a_long_request_is_filtered_before_it_is_cut(monkeypatch):
    content = "说明" * 120 + "，以后只看华东，都按含税金额"
    held = _read(content, _item("华东", 5, quote="只看华东"), message_id=5)
    whole = {**FROZEN, "standing_constraints": [{"id": 5, "content": content}]}
    planned = _planned(monkeypatch, whole, held)
    assert planned is not None
    (shown,) = planned["standing_constraints"]
    assert len(shown["content"]) == 200


@pytest.mark.parametrize("mode", ["off", "shadow"])
def test_off_and_shadow_still_read_the_plain_list(monkeypatch, mode):
    planned = _planned(monkeypatch, {**FROZEN, "standing_constraints": []}, {}, mode)
    assert planned == {"messages": [], "standing_constraints": [UNREAD]}


@pytest.mark.parametrize("error", [RetryableModelError("timeout"), None])
def test_the_node_records_a_reading_only_when_the_extraction_worked(monkeypatch, error):
    class Gateway:
        def chat(self, *_a, **_k):
            if error:
                raise error
            return json.dumps({"state_update": []})

    monkeypatch.setattr(nodes.state_extract, "get_model_gateway", Gateway)
    frozen = {"state": empty_state(), "version": 0, "message_id": 1}
    update = nodes.state_extract_node(
        {
            "question": "以后都按含税金额",
            "conversation_context": {"messages": [], STATE_SNAPSHOT_KEY: frozen},
            "checkpoint_callback": lambda *_a: None,
        }  # type: ignore[typeddict-item]
    )
    read = update["conversation_state"].get("clock", {}).get("read")
    assert read == (None if error else {"1": {"taken": [], "done": True}})


def test_a_period_only_the_unread_list_names_still_limits_the_time():
    frozen = {"standing_constraints": [{"id": 1, "content": "以后只看2025年"}]}
    state = {"conversation_context": {"messages": [], STATE_SNAPSHOT_KEY: frozen}}
    assert nodes.planning_context.remembers_a_period(state)  # type: ignore[arg-type]
