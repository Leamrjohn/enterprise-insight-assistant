"""W0-3: a step after publication that fails does not undo the publication."""

from types import SimpleNamespace

from app.modules.workflow import tasks


def test_a_failed_state_save_does_not_raise_out_of_the_publish(db_session, monkeypatch):
    def broken(*_a, **_k):
        raise RuntimeError("state store broken")

    monkeypatch.setattr(tasks, "save_state", broken)
    record = SimpleNamespace(
        id=1,
        conversation_id=2,
        company_id=3,
        context_snapshot={tasks.STATE_SNAPSHOT_KEY: {"version": 1}},
    )
    tasks._save_conversation_state(db_session, record, {"slots": {}})
    # The session is still usable for the commit that publishes the result.
    from sqlalchemy import text

    assert db_session.execute(text("select 1")).scalar() == 1
