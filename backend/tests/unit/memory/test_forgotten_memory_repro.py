"""Audit M-1 reproduction: does a forgotten fact come back when the question is asked again?"""

from app.modules.memory.service import forget_memory, persist_report_memory
from tests.unit.memory.test_memory_lifecycle import (  # noqa: F401
    _report,
    _selected,
    _task,
    world,
)


def test_a_forgotten_fact_is_not_remembered_again(world):  # noqa: F811
    question = "CUST-0280的未收余额是多少？"
    report = _report("CUST-0280未收余额100元")
    first = persist_report_memory(world.db, task=_task(world, question), report=report)
    world.db.flush()
    forget_memory(world.db, first, actor_user_id=world.owner.id, reason="不要再记")
    world.db.flush()
    assert _selected(world, question) == []  # control: forgetting works at first

    persist_report_memory(world.db, task=_task(world, question), report=report)
    world.db.flush()

    assert _selected(world, question) == []
