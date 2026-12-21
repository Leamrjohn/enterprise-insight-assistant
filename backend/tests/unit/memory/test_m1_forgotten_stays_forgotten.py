"""M-1 (user approved #2047, option A): a forgotten subject is not written back."""

from datetime import date

from app.modules.knowledge.rag.validity import business_today
from app.modules.memory.service import (
    forget_memory,
    memory_subject,
    persist_report_memory,
    restore_forgotten_memory,
    structured_subject_key,
)
from tests.unit.memory.test_memory_lifecycle import (  # noqa: F401
    _report,
    _task,
    world,
)
from tests.unit.memory.test_memory_write_rules import _metric_report, _sql

QUESTION = "CUST-0280的未收余额是多少？"


def _forgotten(world):  # noqa: F811
    memory = persist_report_memory(
        world.db, task=_task(world, QUESTION), report=_report("CUST-0280未收余额100元")
    )
    world.db.flush()
    previous = forget_memory(
        world.db, memory, actor_user_id=world.owner.id, reason="不要再记"
    )
    world.db.flush()
    return memory, previous


def test_a_new_value_on_a_forgotten_subject_is_not_written(world):  # noqa: F811
    _forgotten(world)
    again = persist_report_memory(
        world.db, task=_task(world, QUESTION), report=_report("CUST-0280未收余额120元")
    )
    assert again is None


def test_asking_politely_does_not_bring_the_same_fact_back(world):  # noqa: F811
    _forgotten(world)
    again = persist_report_memory(
        world.db,
        task=_task(world, "请问" + QUESTION),
        report=_report("CUST-0280未收余额100元"),
    )
    assert again is None


def test_undoing_the_forget_lets_the_subject_be_remembered(world):  # noqa: F811
    memory, previous = _forgotten(world)
    restore_forgotten_memory(
        world.db, memory, previous_status=previous, actor_user_id=world.owner.id
    )
    world.db.flush()
    again = persist_report_memory(
        world.db, task=_task(world, QUESTION), report=_report("CUST-0280未收余额120元")
    )
    assert again is not None and again.status == "active"


def test_a_follow_up_expires_by_its_completed_question(world):  # noqa: F811
    task = _task(world, "华南呢？")
    task.result_data = {"plan": {"resolved_question": "本月华南区的未收余额是多少？"}}
    memory = persist_report_memory(
        world.db, task=task, report=_report("华南区未收余额300元")
    )
    assert memory is not None
    assert memory.business_valid_until == business_today()


def test_a_total_and_a_per_customer_result_are_different_subjects():
    today = date(2026, 12, 21)
    total = _metric_report("revenue/v1", sqls=[_sql("o.status = 'delivered'")])
    per_customer = _metric_report(
        "revenue/v1",
        sqls=[
            (
                "SELECT c.customer_code, SUM(o.total_amount) FROM sales_orders AS o "
                "JOIN customers AS c ON c.id = o.customer_id "
                "WHERE o.status = 'delivered' GROUP BY c.customer_code"
            )
        ],
    )
    first = memory_subject("2025年8月销售总额", {}, total, today)
    second = memory_subject("2025年8月各客户销售额", {}, per_customer, today)
    assert first is not None and second is not None
    assert structured_subject_key(1, first) != structured_subject_key(1, second)
    assert first.grouping == ()


def test_group_by_an_output_position_is_still_grouped():
    # Review #2058 5B: GROUP BY 1 read as no grouping made it the plain total.
    from app.modules.analysis.metrics.metric_validation import grouping_columns

    by_position = grouping_columns(
        "SELECT c.customer_code, SUM(o.total_amount) FROM sales_orders AS o "
        "JOIN customers AS c ON c.id = o.customer_id GROUP BY 1"
    )
    by_name = grouping_columns(
        "SELECT c.customer_code, SUM(o.total_amount) FROM sales_orders AS o "
        "JOIN customers AS c ON c.id = o.customer_id GROUP BY c.customer_code"
    )
    assert by_position == by_name != set()


def test_scoreboard_isolation_does_not_count_as_forgetting(world):  # noqa: F811
    """Review #2058 5A: run_scoreboard clears earlier cases with undo_memory_write,
    so a later case on the same subject can still be remembered."""
    from app.modules.memory.service import undo_memory_write

    report = _report("CUST-0280未收余额100元")
    first = persist_report_memory(world.db, task=_task(world, QUESTION), report=report)
    world.db.flush()
    undo_memory_write(world.db, first, superseded_ids=[], actor_user_id=world.owner.id)
    world.db.flush()

    again = persist_report_memory(world.db, task=_task(world, QUESTION), report=report)

    assert again is not None and again.status == "active"
