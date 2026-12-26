"""#265: two states of one conversation are merged by which message is newer."""

from types import SimpleNamespace

import pytest
from app.modules.conversations.state import empty_state
from app.modules.conversations.state_update import (
    OLDER_THAN_CURRENT,
    apply_update,
    merge_states,
    set_subject,
)

MESSAGES = [
    SimpleNamespace(id=1, role="user", content="只看华东"),
    SimpleNamespace(id=3, role="user", content="区域不限了，改看华南"),
]


def _set(value: str, message_id: int) -> dict:
    return {
        "dimension": "region",
        "op": "include",
        "value": value,
        "source_message_id": message_id,
        "quote": value,
    }


def _clear(message_id: int, quote: str) -> dict:
    return {
        "dimension": "region",
        "op": "clear",
        "source_message_id": message_id,
        "quote": quote,
    }


def _state(*updates: dict, base: dict | None = None) -> dict:
    state, rejected = apply_update(base or empty_state(), list(updates), MESSAGES)
    assert rejected == []
    return state


EAST = _state(_set("华东", 1))
SOUTH = _state(_set("华南", 3))
ANYWHERE = _state(_clear(3, "区域不限了"))


@pytest.mark.parametrize(
    ("one", "other", "expected"),
    [
        (EAST, SOUTH, SOUTH),
        # Withdrawn in a newer message: the older value does not come back.
        (EAST, ANYWHERE, ANYWHERE),
        # Within one message the withdrawal wins.
        (EAST, _state(_clear(1, "只看华东")), _state(_clear(1, "只看华东"))),
        (empty_state(), EAST, EAST),
        (
            set_subject(empty_state(), ["华东"], None, 1),
            set_subject(empty_state(), ["华南"], None, 3),
            set_subject(empty_state(), ["华南"], None, 3),
        ),
    ],
)
def test_the_newer_message_wins_in_either_order(one, other, expected):
    assert merge_states(one, other) == expected
    assert merge_states(other, one) == expected


def test_a_value_set_after_a_withdrawal_replaces_it():
    withdrawn = _state(_clear(1, "只看华东"))
    merged = merge_states(withdrawn, SOUTH)
    assert merged["constraints"] == SOUTH["constraints"]
    assert not merged["clock"]


def test_two_values_from_one_message_keep_the_saved_one():
    assert merge_states(SOUTH, _state(_set("改看华南", 3))) == SOUTH


def test_the_given_states_are_never_changed():
    current, mine = _state(_set("华东", 1)), _state(_clear(3, "区域不限了"))
    merge_states(current, mine)
    assert (current, mine) == (EAST, ANYWHERE)


def test_an_older_message_does_not_bring_back_what_was_withdrawn():
    state, rejected = apply_update(ANYWHERE, [_set("华东", 1)], MESSAGES)
    assert state == ANYWHERE
    assert rejected == [{"index": 0, "reason": OLDER_THAN_CURRENT}]


def test_a_new_value_after_a_withdrawal_in_the_same_message_is_kept():
    state = _state(_clear(3, "区域不限了"), _set("华南", 3), base=EAST)
    assert merge_states(EAST, state)["constraints"] == SOUTH["constraints"]
