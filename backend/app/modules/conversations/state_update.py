"""How a Planner proposal becomes the next conversation state (C6b).

The model only proposes; code checks every item against the user's own words
before it changes the state.  Pure functions, no database.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Iterable
from typing import Protocol

# The dimensions a standing constraint may set.  There is no "company" or
# "data source" dimension on purpose: scope and permission are never state.
DIMENSIONS = frozenset(
    {
        "region",
        "customer_tier",
        "order_status",
        "period",
        "product_category",
        "complaint_severity",
    }
)
# include: only this value; exclude: everything but this value; clear: the user
# withdrew the constraint on this dimension.
OPS = frozenset({"include", "exclude", "clear"})
MAX_QUOTE_CHARS = 200
# #265: which message withdrew each dimension, and which question the subject comes
# from, so that merge_states can tell what is newer.  A constraint names its own
# source message.  Code reads this key, no prompt does.
CLOCK_KEY = "clock"
# #266: inside the clock, the messages the extractor has read.  A message without
# an entry (its extraction failed, its task was cancelled) counts as unread.
READ_KEY = "read"
UNPLACED = -1

# Words people use when a request should keep applying to what follows.
STANDING_CONSTRAINT = re.compile(
    r"只看|只要|只分析|只统计|仅看|仅限|不要|不包括|不含|排除|除外|必须|一律|默认|以后|后面都|接下来都|都按"
)
# Those that say so by themselves; "只看" may be about one question only.
_LASTING = re.compile(r"一律|默认|以后|后面都|接下来都|都按")
# Before each such word and after punctuation: one message may hold several requests.
_REQUESTS = re.compile(rf"(?={STANDING_CONSTRAINT.pattern})|(?<=[，。；！？,;!?\n])")

# Why an item was dropped; kept with its index so shadow mode can report it.
UNKNOWN_DIMENSION = "unknown_dimension"
UNKNOWN_OP = "unknown_op"
NOT_USER_MESSAGE = "not_user_message"
QUOTE_NOT_IN_MESSAGE = "quote_not_in_message"
QUOTE_TOO_LONG = "quote_too_long"
VALUE_NOT_IN_QUOTE = "value_not_in_quote"
# W0-11: a field of the wrong type rejects only its own item.
MALFORMED = "malformed"
# W0-11: message ids grow with time, so an item quoting an older message than
# the one that last set or withdrew its dimension never overwrites it.
OLDER_THAN_CURRENT = "older_than_current"


class Message(Protocol):
    id: int
    role: str
    content: str | None


def apply_update(
    state: dict, updates: list[dict], messages: Iterable[Message]
) -> tuple[dict, list[dict]]:
    """Return (new state, rejected items); ``state`` itself is never changed.

    Each update is ``{"dimension", "op", "value", "source_message_id",
    "quote"}``.  It is applied only if all of these hold, checked in this
    order, and the first that fails is the reason it is rejected:
    1. ``dimension`` is in DIMENSIONS              else UNKNOWN_DIMENSION
    2. ``op`` is in OPS                            else UNKNOWN_OP
    3. ``source_message_id`` is a *user* message   else NOT_USER_MESSAGE
    4. ``quote`` is non-empty and appears verbatim
       in that message's content                   else QUOTE_NOT_IN_MESSAGE
    5. ``quote`` has at most MAX_QUOTE_CHARS       else QUOTE_TOO_LONG
    6. for include / exclude: ``value`` is non-empty
       and appears verbatim in ``quote``           else VALUE_NOT_IN_QUOTE
    7. no newer message set or withdrew the
       dimension                                   else OLDER_THAN_CURRENT

    An item that is not a dict, whose ``dimension`` / ``op`` / ``quote`` /
    ``value`` is not a string, or whose ``source_message_id`` is a boolean, is
    rejected as MALFORMED before any of these.

    An accepted include / exclude replaces whatever that dimension held, as
    ``{"op", "value", "source_message_id", "quote"}`` under
    ``state["constraints"][dimension]``; an accepted clear removes the
    dimension and keeps its message in the clock, also with nothing to remove: a
    task running beside this one may be about to save a value.  Updates apply in
    list order, so a later one on the same dimension wins.  A rejected item is
    reported as
    ``{"index": <its position in updates>, "reason": <code>}`` and the other
    items still apply.
    """
    new_state = copy.deepcopy(state)
    by_id = {message.id: message for message in messages}
    rejected: list[dict] = []
    for index, update in enumerate(updates):
        if (
            not isinstance(update, dict)
            or not all(
                isinstance(update.get(key), str | None)
                for key in ("dimension", "op", "quote", "value")
            )
            # True == 1: a boolean must not pass for message 1.
            or isinstance(update.get("source_message_id"), bool)
        ):
            rejected.append({"index": index, "reason": MALFORMED})
            continue
        dimension, op = update.get("dimension"), update.get("op")
        quote, value = update.get("quote") or "", update.get("value")
        source_id = update.get("source_message_id")
        source = by_id.get(source_id) if isinstance(source_id, int) else None
        if dimension not in DIMENSIONS:
            reason = UNKNOWN_DIMENSION
        elif op not in OPS:
            reason = UNKNOWN_OP
        elif source is None or source.role != "user":
            reason = NOT_USER_MESSAGE
        elif not quote or quote not in (source.content or ""):
            reason = QUOTE_NOT_IN_MESSAGE
        elif len(quote) > MAX_QUOTE_CHARS:
            reason = QUOTE_TOO_LONG
        elif op != "clear" and (not value or value not in quote):
            reason = VALUE_NOT_IN_QUOTE
        elif _said_at(new_state, dimension)[0] > source.id:
            reason = OLDER_THAN_CURRENT
        else:
            reason = None
        if reason is not None:
            rejected.append({"index": index, "reason": reason})
            continue
        if op == "clear":
            new_state["constraints"].pop(dimension, None)
            new_state.setdefault(CLOCK_KEY, {})[dimension] = source_id
        else:
            new_state.get(CLOCK_KEY, {}).pop(dimension, None)
            new_state["constraints"][dimension] = {
                "op": op,
                "value": value,
                "source_message_id": source_id,
                "quote": quote,
            }
    return new_state, rejected


def mark_read(
    state: dict,
    updates: list[dict],
    rejected: list[dict],
    current: Message,
    *,
    history: Iterable[Message] = (),
) -> dict:
    """#266: ``state`` with what the extractor took from each message it quoted.

    ``updates`` and ``rejected`` are those of the ``apply_update`` that made
    ``state``, after an extraction that did not fail.  ``taken`` holds each value a
    message gave and where it starts, or UNPLACED if its quote fits several places;
    ``done`` says the whole message was read and nothing in it was turned down.  Only messages the standing-constraint scan can
    find are kept.
    """
    # Turned down because a newer message decides the dimension: still dealt with.
    refused = {r["index"] for r in rejected if r["reason"] != OLDER_THAN_CURRENT}
    said = {m.id: m.content or "" for m in (*history, current)}
    read = {current.id: {"taken": [], "done": not refused}}
    for index, update in enumerate(updates):
        if index in refused or update["op"] == "clear":
            continue
        source_id, quote, value = (
            update[key] for key in ("source_message_id", "quote", "value")
        )
        content = said[source_id]
        start = UNPLACED
        if _once(quote, content) and _once(value, quote):
            # The scan reads the message without the blanks around it.
            blanks = len(content) - len(content.lstrip())
            start = content.index(quote) + quote.index(value) - blanks
        entry = read.setdefault(source_id, {"taken": [], "done": False})
        entry["taken"].append([start, value])
    return _with_read(
        state,
        {
            str(message_id): entry
            for message_id, entry in read.items()
            if STANDING_CONSTRAINT.search(said[message_id])
        },
    )


def _once(text: str, content: str) -> bool:
    return content.find(text) == content.rfind(text)


def _with_read(state: dict, read: dict) -> dict:
    """``state`` with ``read`` added to what it already knows of each message."""
    clock = state.get(CLOCK_KEY, {})
    merged = dict(clock.get(READ_KEY, {}))
    for message_id, entry in read.items():
        known = merged.get(message_id, {"taken": [], "done": False})
        new = [taken for taken in entry["taken"] if taken not in known["taken"]]
        merged[message_id] = {
            "taken": sorted(known["taken"] + new),
            "done": known["done"] or entry["done"],
        }
    if merged == clock.get(READ_KEY, {}):
        return state
    return {**state, CLOCK_KEY: {**clock, READ_KEY: merged}}


def still_standing(state: dict, message_id: int, content: str) -> str:
    """#266: what of a standing request ``state`` does not hold; "" if nothing.

    In the user's own words, only left out: a request the state took is dropped
    even if withdrawn since, so it cannot come back.
    shortcut: two requests after one such word ("只看华东和已交付订单") go together
    when the extractor took only one; let it report free-text requests if that
    costs answers.
    """
    entry = state.get(CLOCK_KEY, {}).get(READ_KEY, {}).get(str(message_id))
    if entry is None:
        return content
    if entry["done"] and not _LASTING.search(content):
        return ""
    if not entry["taken"]:
        return content
    kept, end = [], 0
    for part in _REQUESTS.split(content):
        start, end = end, end + len(part)
        if any(
            at != UNPLACED and at < end and start < at + len(value)
            for at, value in entry["taken"]
        ):
            continue
        # The value elsewhere, or unplaced: dropped unless another request is with it.
        rest = part
        for _, value in entry["taken"]:
            rest = rest.replace(value, "")
        if rest == part or _asks_something(rest):
            kept.append(part)
    return "".join(kept) if any(_asks_something(part) for part in kept) else ""


def _asks_something(part: str) -> bool:
    """Whether more than the word itself is there: not the "以后" of "以后只看华东"."""
    rest, words = STANDING_CONSTRAINT.subn("", part)
    return bool(words) and len(re.findall(r"\w", rest)) >= 2


def _said_at(state: dict, dimension: str) -> tuple[int, bool]:
    """The message that last set or withdrew the dimension, and whether it withdrew."""
    held = state["constraints"].get(dimension)
    if isinstance(held, dict):
        source_id = held.get("source_message_id")
        return (source_id if isinstance(source_id, int) else 0), False
    cleared_by = state.get(CLOCK_KEY, {}).get(dimension)
    return (-1, False) if cleared_by is None else (cleared_by, True)


def _subject_from(state: dict) -> int:
    return state.get(CLOCK_KEY, {}).get("subject", 0)


def set_subject(
    state: dict, entities: list[str], period: str | None, message_id: int | None = None
) -> dict:
    """The subject the next "this region" refers to: the last analysis's scope.

    ``message_id`` is the question analysed, not when its answer was ready.
    """
    new_state = {**state, "subject": {"entities": list(entities), "period": period}}
    if message_id is not None:
        new_state[CLOCK_KEY] = {**state.get(CLOCK_KEY, {}), "subject": message_id}
    return new_state


def with_subject_of(state: dict, source: dict) -> dict:
    """``state`` with the subject of ``source`` and the question it comes from."""
    clock = {k: v for k, v in state.get(CLOCK_KEY, {}).items() if k != "subject"}
    if _subject_from(source):
        clock["subject"] = _subject_from(source)
    new_state = {**state, "subject": copy.deepcopy(source["subject"])}
    new_state.pop(CLOCK_KEY, None)
    return {**new_state, CLOCK_KEY: clock} if clock else new_state


def without_clock(state: dict) -> dict:
    """What a prompt may show of the state."""
    return {k: v for k, v in state.items() if k != CLOCK_KEY}


def merge_states(current: dict, mine: dict) -> dict:
    """#265: ``current``, saved by another task, with what is newer in ``mine``.

    Each dimension, and the subject, goes to the side whose message is newer, so
    the order in which the tasks finish does not matter.  Within one message a
    withdrawal wins; two values quoted from it are equally new, and the saved one
    stays.  What either side has read counts as read (#266).
    """
    merged = copy.deepcopy(current)
    for dimension in DIMENSIONS:
        if _said_at(mine, dimension) <= _said_at(current, dimension):
            continue
        merged["constraints"].pop(dimension, None)
        merged.get(CLOCK_KEY, {}).pop(dimension, None)
        if dimension in mine["constraints"]:
            merged["constraints"][dimension] = copy.deepcopy(
                mine["constraints"][dimension]
            )
        else:
            merged.setdefault(CLOCK_KEY, {})[dimension] = mine[CLOCK_KEY][dimension]
    if _subject_from(mine) > _subject_from(current):
        merged = with_subject_of(merged, mine)
    return _with_read(merged, mine.get(CLOCK_KEY, {}).get(READ_KEY, {}))
