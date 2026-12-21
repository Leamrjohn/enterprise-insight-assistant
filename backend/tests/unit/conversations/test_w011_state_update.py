"""W0-11: a malformed item is rejected alone; an older message never
overwrites a constraint set from a newer one."""

from types import SimpleNamespace

from app.modules.conversations.state import empty_state
from app.modules.conversations.state_update import (
    MALFORMED,
    OLDER_THAN_CURRENT,
    apply_update,
)

MESSAGES = [
    SimpleNamespace(id=1, role="user", content="只看华东区"),
    SimpleNamespace(id=5, role="user", content="改成只看华南区"),
]


def _good(message_id, value, quote):
    return {
        "dimension": "region",
        "op": "include",
        "value": value,
        "source_message_id": message_id,
        "quote": quote,
    }


def test_a_malformed_item_is_rejected_and_the_rest_still_apply():
    updates = [
        "not a dict",
        {**_good(5, "华南区", "只看华南区"), "value": 7},
        {**_good(5, "华南区", "只看华南区"), "quote": ["只看华南区"]},
        _good(5, "华南区", "只看华南区"),
    ]
    state, rejected = apply_update(empty_state(), updates, MESSAGES)
    assert state["constraints"]["region"]["value"] == "华南区"
    assert rejected == [
        {"index": 0, "reason": MALFORMED},
        {"index": 1, "reason": MALFORMED},
        {"index": 2, "reason": MALFORMED},
    ]


def test_an_older_message_does_not_overwrite_a_newer_constraint():
    state, _ = apply_update(empty_state(), [_good(5, "华南区", "只看华南区")], MESSAGES)
    state, rejected = apply_update(state, [_good(1, "华东区", "只看华东区")], MESSAGES)
    assert state["constraints"]["region"]["value"] == "华南区"
    assert rejected == [{"index": 0, "reason": OLDER_THAN_CURRENT}]


def test_an_older_clear_does_not_remove_a_newer_constraint():
    state, _ = apply_update(empty_state(), [_good(5, "华南区", "只看华南区")], MESSAGES)
    clear = {
        "dimension": "region",
        "op": "clear",
        "source_message_id": 1,
        "quote": "只看华东区",
    }
    state, rejected = apply_update(state, [clear], MESSAGES)
    assert state["constraints"]["region"]["value"] == "华南区"
    assert rejected == [{"index": 0, "reason": OLDER_THAN_CURRENT}]


def test_the_same_or_a_newer_message_still_replaces():
    state, _ = apply_update(empty_state(), [_good(1, "华东区", "只看华东区")], MESSAGES)
    state, rejected = apply_update(state, [_good(5, "华南区", "只看华南区")], MESSAGES)
    assert state["constraints"]["region"]["value"] == "华南区" and rejected == []


def test_unhashable_fields_and_a_boolean_message_id_are_malformed():
    # antigravity #2004
    updates = [
        {**_good(5, "华南区", "只看华南区"), "dimension": ["region"]},
        {**_good(5, "华南区", "只看华南区"), "op": {"include": 1}},
        _good(True, "华东区", "只看华东区"),
        _good(5, "华南区", "只看华南区"),
    ]
    state, rejected = apply_update(empty_state(), updates, MESSAGES)
    assert state["constraints"]["region"]["value"] == "华南区"
    assert [item["reason"] for item in rejected] == [MALFORMED] * 3
