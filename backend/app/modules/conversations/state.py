"""Read and write a conversation's structured state (C6).

The state replaces the regex-found standing constraints: what the user asked to
keep applying, one value per dimension, plus the subject of the last analysis.
Only code writes it, when a task is published or ends without a result; how a
Planner proposal becomes a new state is decided in ``state_update.apply_update``
(C6b).
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import cast

from app.modules.conversations.models import ConversationState
from app.modules.conversations.state_update import merge_states, with_subject_of
from sqlalchemy import Table, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

STATE_SCHEMA = "conversation-state/v1"
# The key under which a task's context snapshot freezes the state (M7).  The
# Planner never sees it: the workflow hands it the state the extractor made.
STATE_SNAPSHOT_KEY = "conversation_state_snapshot"
# Decision 57: the user turned on deep analysis for this question.  Only
# "diagnostic" is stored; code reads it, no prompt does.
DEPTH_SNAPSHOT_KEY = "requested_analysis_depth"


def empty_state() -> dict:
    return {
        "schema": STATE_SCHEMA,
        "subject": {"entities": [], "period": None},
        "constraints": {},
        "open_question": None,
    }


@dataclass(frozen=True)
class LoadedState:
    state: dict
    # 0: the conversation has no row yet, so the first save inserts one.
    version: int
    # The task that saved this version.
    last_task_id: int | None = None


def load_state(
    db: Session, conversation_id: int, *, for_update: bool = False
) -> LoadedState:
    query = (
        select(ConversationState)
        .where(ConversationState.conversation_id == conversation_id)
        .execution_options(populate_existing=True)
    )
    if for_update:
        query = query.with_for_update()
    row = db.execute(query).scalar_one_or_none()
    if row is None:
        return LoadedState(empty_state(), 0)
    return LoadedState(copy.deepcopy(row.state), row.version, row.last_task_id)


def freeze_state(db: Session, *, conversation_id: int, message_id: int) -> dict:
    """What a new task's snapshot keeps (M7): the state as of now, its version
    for the save at publish, and the id of the message the task answers."""
    loaded = load_state(db, conversation_id)
    return {"state": loaded.state, "version": loaded.version, "message_id": message_id}


def refreeze_for_retry(
    db: Session, snapshot: dict | None, *, conversation_id: int, original_task_id: int
) -> dict | None:
    """W1-4: a copy of a task's context snapshot whose state its retry can save.

    When the original saved the current version itself, the retry starts from
    that version and its constraints; the version frozen before it would make
    the retry's own save a stale one.  The subject stays the one the question
    was asked about, not what the original made of it.
    """
    frozen = (snapshot or {}).get(STATE_SNAPSHOT_KEY)
    if not snapshot or not frozen:
        return snapshot
    current = load_state(db, conversation_id)
    if current.last_task_id != original_task_id:
        return snapshot
    state = with_subject_of(current.state, frozen["state"])
    return {
        **snapshot,
        STATE_SNAPSHOT_KEY: {**frozen, "state": state, "version": current.version},
    }


def save_state(
    db: Session,
    *,
    conversation_id: int,
    company_id: int,
    state: dict,
    expected_version: int,
    task_id: int | None = None,
) -> bool:
    """Write the state if nobody changed it since ``expected_version`` was read.

    False means another writer got there first; nothing was written, and
    ``merge_into_saved`` can add what this state holds.  Runs in the caller's
    transaction, so it commits or rolls back with the publish.
    """
    if state.get("schema") != STATE_SCHEMA:
        raise ValueError(f"state must use schema {STATE_SCHEMA}")
    # Core statements on the table, so RETURNING says whether a row was written
    # (the ORM bulk path does not report it reliably).
    table = cast(Table, ConversationState.__table__)
    if expected_version == 0:
        statement = (
            insert(table)
            .values(
                conversation_id=conversation_id,
                company_id=company_id,
                version=1,
                state=state,
                last_task_id=task_id,
            )
            .on_conflict_do_nothing(index_elements=["conversation_id"])
        )
    else:
        statement = (
            update(table)
            .where(
                table.c.conversation_id == conversation_id,
                table.c.version == expected_version,
            )
            .values(
                state=state,
                version=table.c.version + 1,
                last_task_id=task_id,
                updated_at=func.now(),
            )
        )
    written = db.execute(statement.returning(table.c.version)).scalar_one_or_none()
    return written is not None


def merge_into_saved(
    db: Session,
    *,
    conversation_id: int,
    company_id: int,
    state: dict,
    task_id: int | None = None,
) -> None:
    """#265: add what ``state`` holds that is newer than the saved state.

    For a task that did not start from the saved version.  Runs in the caller's
    transaction, like ``save_state``.
    """
    # Twice: with no row there is nothing to lock, and another task may insert it.
    for _ in range(2):
        current = load_state(db, conversation_id, for_update=True)
        merged = merge_states(current.state, state)
        if merged == current.state or save_state(
            db,
            conversation_id=conversation_id,
            company_id=company_id,
            state=merged,
            expected_version=current.version,
            task_id=task_id,
        ):
            return
