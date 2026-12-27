"""W3-2: a retry round is sized by what this task's own calls really took."""

from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from app.core.settings import get_settings
from app.modules.runtime.model_governance import extra_calls_fit, model_call_scope
from app.modules.workflow.audit.model_call import ModelCallRecord
from app.modules.workflow.orchestration.nodes.smart_router import smart_router_node
from app.modules.workflow.repository import create_task

OUTPUT = 1024
# The table's data_only replan: planner 2800, data 2 x 2900, reviewer 3200, and
# 3 x 3000 for reviews, two of which the data and reviewer calls already include.
TABLE_REPLAN = 20800
# The same round without counting those two twice, plus one output reservation.
UNMEASURED_REPLAN = 2800 + 2 * 2900 + 3200 + 3000 + OUTPUT


def _call(db, task, node: str, tokens: int, *, unused: int = 0, **values) -> None:
    db.add(
        ModelCallRecord(
            task_id=task.id,
            node_name=node,
            provider="deepseek",
            model_name="m",
            prompt_tokens=tokens - 100 if tokens else 0,
            completion_tokens=100 if tokens else 0,
            reserved_prompt_tokens=tokens + unused,
            reserved_completion_tokens=0,
            **{
                "result_category": "success",
                "billing_status": "settled",
                **values,
            },
        )
    )
    db.flush()


@pytest.fixture
def replan_needs(db_session, test_user, monkeypatch):
    """The fewest tokens left with which the router still starts another round."""
    monkeypatch.setattr(get_settings(), "retry_estimate_from_usage_enabled", True)
    task = create_task(db_session, user_id=test_user.id, question="估算")
    task.model_policy_snapshot = {
        **task.model_policy_snapshot,
        "max_output_tokens": OUTPUT,
    }

    @contextmanager
    def left_with(left: int):
        task.model_budget_snapshot = {
            "max_calls": 50,
            "max_calls_per_node": 50,
            "max_total_tokens": left,
        }
        db_session.flush()
        with model_call_scope(
            db_session,
            task=task,
            attempt=SimpleNamespace(id=1),  # type: ignore[arg-type]
            node_name="workflow",
        ):
            yield

    def retries(left: int, **state) -> bool:
        with left_with(left):
            result = smart_router_node(
                {  # type: ignore[typeddict-item]
                    "plan": {"route": "data_only"},
                    "semantic_review_enabled": True,
                    "external_retry_count": 0,
                    "loop_history": [],
                    "review_result": {"answer_validation": {"numbers_valid": False}},
                    **state,
                }
            )
        return result["routing_action"] != "stop"

    def exactly(tokens: int, **state) -> bool:
        return retries(tokens, **state) and not retries(tokens - 1, **state)

    return SimpleNamespace(task=task, exactly=exactly, left_with=left_with)


def test_off_keeps_the_table(db_session, replan_needs, monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "retry_estimate_from_usage_enabled", False)
    _call(db_session, replan_needs.task, "data", 9000)
    assert replan_needs.exactly(TABLE_REPLAN)


def test_without_calls_the_table_counts_each_review_once(replan_needs) -> None:
    assert replan_needs.exactly(UNMEASURED_REPLAN)
    assert replan_needs.exactly(UNMEASURED_REPLAN - 3000, semantic_review_enabled=False)


def test_a_small_task_may_retry_where_the_table_would_stop_it(
    db_session, replan_needs
) -> None:
    task = replan_needs.task
    _call(db_session, task, "planner", 1000)
    _call(db_session, task, "semantic_review", 1100)
    _call(db_session, task, "data", 1200)
    _call(db_session, task, "data", 1500)
    # The Reviewer may read more next time, and the action loop's SQL reviews
    # share the plan review's node: neither goes below the table.
    _call(db_session, task, "reviewer", 900)
    assert replan_needs.exactly(1000 + 3000 + 2 * 1500 + 3200 + OUTPUT)


def test_a_large_task_stops_where_the_table_would_let_it_run_dry(
    db_session, replan_needs
) -> None:
    for node in ("planner", "semantic_review", "data", "data", "reviewer"):
        _call(db_session, replan_needs.task, node, 5000)
    assert replan_needs.exactly(5 * 5000 + OUTPUT)


def test_only_answered_model_calls_count(db_session, replan_needs) -> None:
    task = replan_needs.task
    _call(db_session, task, "data", 9000, result_category="retryable_error")
    _call(db_session, task, "data", 0, charge_kind="local_resource")
    assert replan_needs.exactly(UNMEASURED_REPLAN)
    # Half a data round (no SQL review yet) may raise the estimate, not lower it.
    _call(db_session, task, "data", 1000)
    assert replan_needs.exactly(UNMEASURED_REPLAN)
    _call(db_session, task, "knowledge", 9000)  # not in a data_only round
    assert replan_needs.exactly(UNMEASURED_REPLAN)
    _call(db_session, create_task(db_session, task.user_id, "别的任务"), "data", 9000)
    assert replan_needs.exactly(UNMEASURED_REPLAN)


def test_half_a_round_may_still_raise_the_estimate(db_session, replan_needs) -> None:
    _call(db_session, replan_needs.task, "data", 4000)
    assert replan_needs.exactly(UNMEASURED_REPLAN + 2 * (4000 - 2900))


def test_a_call_without_a_price_counts_as_it_was_reserved(
    db_session, replan_needs
) -> None:
    # The budget keeps the whole reservation of a call it cannot settle.
    for _ in range(2):
        _call(
            db_session,
            replan_needs.task,
            "data",
            1000,
            unused=3000,
            billing_status="unknown",
        )
    assert replan_needs.exactly(UNMEASURED_REPLAN + 2 * (4000 - 2900))


def test_a_knowledge_retry_plans_nothing_again(replan_needs) -> None:
    assert replan_needs.exactly(
        2 * 2400 + 3200 + OUTPUT,
        plan={"route": "hybrid"},
        review_result={},
        knowledge_outcome={
            "status": "retryable_error",
            "output": {},
            "error_code": "knowledge_retrieval_failed",
            "retry_hint": "retry",
        },
    )


def test_the_last_call_must_fit_as_reserved(db_session, replan_needs) -> None:
    _call(db_session, replan_needs.task, "planner", 2800, unused=2000)
    assert replan_needs.exactly(UNMEASURED_REPLAN - OUTPUT + 2000)


@pytest.mark.parametrize("on, needs", [(False, 8000), (True, 2 * 6000 + 3200 + OUTPUT)])
def test_an_extra_call_in_a_large_task_leaves_room_for_the_review(
    db_session, replan_needs, monkeypatch, on, needs
) -> None:
    monkeypatch.setattr(get_settings(), "retry_estimate_from_usage_enabled", on)
    _call(db_session, replan_needs.task, "data", 6000)

    def fits(left: int) -> bool:
        with replan_needs.left_with(left):
            return extra_calls_fit({"data": 2, "reviewer": 1}, 8000)

    assert fits(needs) and not fits(needs - 1)
