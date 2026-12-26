"""#242: a step the publication can do without must not hide a lost connection."""

from types import SimpleNamespace

import pytest
from app.modules.workflow import tasks
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

RECORD = SimpleNamespace(
    id=1,
    company_id=1,
    conversation_id=1,
    question="q",
    context_snapshot={tasks.STATE_SNAPSHOT_KEY: {"version": 1}},
)
MEMORY = (
    "persist_report_memory",
    lambda db: tasks._remember_report(db, RECORD, None),
)
STATE = ("save_state", lambda db: tasks._save_conversation_state(db, RECORD, {}))
PLAN_RULES = (
    "append_workflow_event",
    lambda db: tasks._record_plan_rules(db, RECORD, SimpleNamespace(attempt=None), {}),
)


@pytest.fixture
def lossy_db():
    """A real Session whose failing statements lose the connection."""
    engine = create_engine("sqlite://")

    @event.listens_for(engine, "handle_error")
    def _disconnect(context) -> None:
        context.is_disconnect = True

    with Session(engine) as db:
        db.execute(text("select 1"))
        yield db
    engine.dispose()


@pytest.mark.parametrize(("write", "step"), [MEMORY, STATE, PLAN_RULES])
def test_a_lost_connection_is_left_to_the_task_retry(
    monkeypatch, lossy_db, write, step
):
    monkeypatch.setattr(
        tasks, write, lambda db, **_k: db.execute(text("select * from gone"))
    )
    with pytest.raises(Exception) as lost:
        step(lossy_db)
        lossy_db.execute(text("select 1"))  # the publish goes on
    assert tasks._is_retryable_exception(lost.value)


@pytest.mark.parametrize(("write", "step"), [MEMORY, STATE])
def test_a_failed_write_of_the_publication_is_not_taken_for_the_steps_own(
    monkeypatch, write, step
):
    def flush():
        raise IntegrityError("UPDATE", {}, Exception("publication"))

    monkeypatch.setattr(tasks, write, lambda *_a, **_k: None)
    # begin_nested() flushes what is pending before it opens the savepoint.
    db = SimpleNamespace(flush=flush, begin_nested=flush)
    with pytest.raises(IntegrityError):
        step(db)
