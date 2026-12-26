"""C9c: after a publish, the summary job merges what left the window."""

import json
from uuid import uuid4

import pytest
from app.core.settings import get_settings
from app.db.clock import database_now
from app.db.session import set_tenant_scope
from app.modules.conversations.models import ConversationMessage
from app.modules.conversations.repository import get_recent_context_messages
from app.modules.conversations.summary import (
    complete_through,
    empty_summary,
    load_summary,
    save_summary,
)
from app.modules.runtime.context.policies.summary import SUMMARY
from app.modules.runtime.model_governance import frozen_tier_model, reserve_model_call
from app.modules.workflow import summary_tasks, tasks
from app.modules.workflow.audit.model_call import ModelCallRecord
from app.modules.workflow.delivery.outbox import MAX_FOLLOW_UP_RUNS
from app.modules.workflow.delivery.outbox_models import AnalysisTaskOutboxEvent
from app.modules.workflow.lifecycle.execution_attempt import TaskExecutionAttempt
from app.modules.workflow.models import AnalysisTask
from app.modules.workflow.summary_tasks import REWRITE_EVERY, run_summary
from tests.integration.conversations.test_conversation_state import _conversation

BUDGET = {
    "max_calls": 8,
    "max_calls_per_node": 8,
    "max_repairs": 0,
    "max_total_tokens": 100000,
    "max_cost": "1",
    "summary_max_calls": 1,
}


class FakeGateway:
    """Reserves like a real gateway, then answers with ``items``."""

    def __init__(self, items: list[dict]) -> None:
        self.items = items
        self.prompts: list[str] = []

    def chat(self, prompt, system_prompt=None, *, json_mode=False) -> str:
        reserve_model_call(
            provider="deepseek",
            model_name="summary-test-model",
            estimated_prompt_tokens=1,
            reserved_completion_tokens=1,
        )
        self.prompts.append(prompt)
        return json.dumps({"summary_items": self.items}, ensure_ascii=False)


def _task(db_session, message_count: int, budget=BUDGET) -> AnalysisTask:
    conversation = _conversation(db_session, f"summary-job-{uuid4().hex[:8]}")
    for i in range(message_count):
        db_session.add(
            ConversationMessage(
                conversation_id=conversation.id,
                role="user" if i % 2 == 0 else "assistant",
                content=f"第{i + 1}条",
                status="completed",
            )
        )
    return _task_in(db_session, conversation, budget=budget)


def _task_in(
    db_session, conversation, *, budget=BUDGET, status="completed"
) -> AnalysisTask:
    task = AnalysisTask(
        user_id=conversation.user_id,
        company_id=conversation.company_id,
        conversation_id=conversation.id,
        question="摘要",
        status=status,
        stage="completed",
        model_budget_snapshot=budget,
    )
    db_session.add(task)
    db_session.flush()
    db_session.add(
        TaskExecutionAttempt(
            task_id=task.id,
            execution_id=str(uuid4()),
            status="completed",
            lease_expires_at=database_now(db_session),
        )
    )
    db_session.flush()
    return task


def _ids(db_session, task) -> list[int]:
    messages = (
        db_session.query(ConversationMessage)
        .filter_by(conversation_id=task.conversation_id)
        .order_by(ConversationMessage.id)
    )
    return [m.id for m in messages]


def test_a_short_conversation_calls_nothing(db_session) -> None:
    task = _task(db_session, 8)
    gateway = FakeGateway([])

    assert run_summary(db_session, task.id, gateway) == "in_window"
    assert gateway.prompts == []


def test_the_messages_that_left_the_window_are_summarized_and_charged(
    db_session,
) -> None:
    task = _task(db_session, 12)
    ids = _ids(db_session, task)
    first = ids[0]
    gateway = FakeGateway(
        [
            {"text": "用户说第1条", "source_message_ids": [first]},
            {"text": "编造的出处", "source_message_ids": [first + 999]},
        ]
    )

    assert run_summary(db_session, task.id, gateway) == "saved"
    loaded = load_summary(db_session, task.conversation_id)
    assert loaded.summary["items"] == [
        {"text": "用户说第1条", "source_message_ids": [first]}
    ]
    # Messages 1-4 left the window of eight.
    assert loaded.summary["covered_through"] == ids[3]
    assert loaded.summary["incremental_count"] == 1
    call = db_session.query(ModelCallRecord).filter_by(task_id=task.id).one()
    assert (call.node_name, call.context_policy) == ("summary", "summary/1")

    # Nothing new has left the window, so the next run calls nothing.
    assert run_summary(db_session, task.id, FakeGateway([])) == "up_to_date"


def test_the_summary_goes_to_the_small_tier(db_session, monkeypatch) -> None:
    task = _task(db_session, 12)
    first = _ids(db_session, task)[0]
    main = FakeGateway([])
    small = FakeGateway([{"text": "用户说第1条", "source_message_ids": [first]}])
    asked: list = []

    def gateway_for(policy, gateway):
        # Inside the task's scope, or the tier it froze could not be read.
        asked.append((policy, gateway, frozen_tier_model("small")))
        return small

    monkeypatch.setattr(summary_tasks, "gateway_for", gateway_for)
    task.model_policy_snapshot = {"tier_models": {"small": "minimax:m"}}
    db_session.flush()

    assert run_summary(db_session, task.id, main) == "saved"
    assert asked == [(SUMMARY, main, "minimax:m")]
    assert (len(main.prompts), len(small.prompts)) == (0, 1)


def test_the_summary_counts_the_same_messages_as_the_planner(db_session) -> None:
    """W3-3: notices about failed, cancelled or held answers are not history."""
    task = _task(db_session, 12)
    before = _ids(db_session, task)
    for status in ("failed", "cancelled", "incomplete", "awaiting_review"):
        db_session.add(
            ConversationMessage(
                conversation_id=task.conversation_id,
                role="assistant",
                content=f"提示：{status}",
                status=status,
            )
        )
    db_session.flush()
    newest = _ids(db_session, task)[-1]
    gateway = FakeGateway([{"text": "要点", "source_message_ids": [before[0]]}])

    assert run_summary(db_session, task.id, gateway) == "saved"
    assert "提示：" not in gateway.prompts[0]
    # What the summary covers ends right where the next question's history starts.
    planner = get_recent_context_messages(
        db_session,
        conversation_id=task.conversation_id,
        before_message_id=newest + 1,
        limit=8,
    )
    assert [m.id for m in planner] == before[4:]
    covered = load_summary(db_session, task.conversation_id).summary["covered_through"]
    assert covered == before[3]


def test_a_task_without_the_allowance_is_skipped(db_session) -> None:
    budget = {k: v for k, v in BUDGET.items() if k != "summary_max_calls"}
    task = _task(db_session, 12, budget=budget)
    assert run_summary(db_session, task.id, FakeGateway([])) == "skipped"


def test_a_spent_allowance_leaves_the_summary_as_it_was(db_session) -> None:
    task = _task(db_session, 12, budget={**BUDGET, "summary_max_calls": 0})

    assert run_summary(db_session, task.id, FakeGateway([])) == (
        "model_budget_exhausted"
    )
    assert load_summary(db_session, task.conversation_id).version == 0


def test_every_few_updates_the_summary_is_rebuilt(db_session) -> None:
    task = _task(db_session, 12)
    first = _ids(db_session, task)[0]
    set_tenant_scope(db_session, task.company_id)
    old = empty_summary()
    old["items"] = [{"text": "旧要点", "source_message_ids": [first]}]
    old["incremental_count"] = REWRITE_EVERY
    save_summary(
        db_session,
        conversation_id=task.conversation_id,
        company_id=task.company_id,
        summary=old,
        expected_version=0,
    )
    gateway = FakeGateway([{"text": "重写", "source_message_ids": [first]}])

    assert run_summary(db_session, task.id, gateway) == "saved"
    # A rebuild starts from no items and sees every message outside the window.
    assert "旧要点" not in gateway.prompts[0]
    assert gateway.prompts[0].count('"role"') == 4
    loaded = load_summary(db_session, task.conversation_id)
    assert loaded.summary["incremental_count"] == 0
    assert loaded.summary["items"] == [{"text": "重写", "source_message_ids": [first]}]


def _long_history(db_session, count: int) -> AnalysisTask:
    task = _task(db_session, count)
    for message in db_session.query(ConversationMessage).filter_by(
        conversation_id=task.conversation_id
    ):
        message.content = f"{message.content}：" + "华东区销售额" * 20
    db_session.flush()
    return task


def test_ahead_of_the_window_the_summary_says_how_far_nothing_was_lost(
    db_session, monkeypatch
) -> None:
    """#302: a lost item breaks the promise until a full rewrite keeps everything."""
    monkeypatch.setattr(get_settings(), "complete_history_window_enabled", True)
    task = _long_history(db_session, 20)
    ids = _ids(db_session, task)
    good = {"text": "要点", "source_message_ids": [ids[0]]}

    def summarize_with(items: list) -> dict:
        assert run_summary(db_session, task.id, FakeGateway(items)) == "saved"
        return load_summary(db_session, task.conversation_id).summary

    # The first batch is the oldest twelve; all of its items were kept.
    summary = summarize_with([good])
    assert summary["covered_through"] == summary["complete_through"] == ids[11]

    # One call per task, so allow a second and a third.
    task.model_budget_snapshot = {**BUDGET, "summary_max_calls": 3}
    db_session.flush()
    summary = summarize_with([good, {"text": "编造", "source_message_ids": [0]}])
    assert summary["covered_through"] > ids[11]
    assert complete_through(summary) == 0

    db_session.add(
        ConversationMessage(
            conversation_id=task.conversation_id,
            role="user",
            content="数" * 900,
            status="completed",
        )
    )
    db_session.flush()
    summary = summarize_with([good])
    assert summary["incremental_count"] == 0  # rewritten from the messages
    assert complete_through(summary) == summary["covered_through"] == ids[-1]


def test_switched_off_the_summary_carries_no_promise(db_session) -> None:
    task = _long_history(db_session, 20)
    gateway = FakeGateway(
        [{"text": "要点", "source_message_ids": [_ids(db_session, task)[0]]}]
    )
    assert run_summary(db_session, task.id, gateway) == "saved"
    summary = load_summary(db_session, task.conversation_id).summary
    assert "complete_through" not in summary


@pytest.mark.parametrize(
    "mode, in_conversation, budget, queued",
    [
        ("shadow", True, BUDGET, True),
        ("off", True, BUDGET, False),
        ("shadow", False, BUDGET, False),
        ("shadow", True, {"max_calls": 8}, False),
    ],
)
def test_a_publish_requests_the_summary_only_when_it_may_run(
    db_session, monkeypatch, mode, in_conversation, budget, queued
) -> None:
    monkeypatch.setattr(get_settings(), "conversation_summary_mode", mode)
    task = _task(db_session, 0, budget=budget)
    if not in_conversation:
        task.conversation_id = None
    tasks._queue_summary(db_session, task)

    events = db_session.query(AnalysisTaskOutboxEvent).filter_by(task_id=task.id).all()
    assert [e.event_type for e in events] == (
        ["conversation.summary_requested"] if queued else []
    )


@pytest.fixture
def dead_worker(db_session, monkeypatch):
    """A task whose summary worker died after it reserved the model call."""
    monkeypatch.setattr(get_settings(), "conversation_summary_mode", "shadow")
    monkeypatch.setattr(summary_tasks, "SessionLocal", lambda: db_session)
    monkeypatch.setattr(db_session, "close", db_session.rollback)
    task = _task(db_session, 12)
    tasks._queue_summary(db_session, task)
    db_session.commit()

    class DyingGateway(FakeGateway):
        def chat(self, prompt, system_prompt=None, *, json_mode=False) -> str:
            super().chat(prompt, system_prompt, json_mode=json_mode)
            raise RuntimeError("worker died")

    monkeypatch.setattr(summary_tasks, "get_model_gateway", lambda: DyingGateway([]))
    with pytest.raises(RuntimeError):
        summary_tasks.summarize_conversation.run(task_id=task.id)
    event = db_session.query(AnalysisTaskOutboxEvent).filter_by(task_id=task.id).one()
    call = db_session.query(ModelCallRecord).filter_by(task_id=task.id).one()
    assert call.billing_status == "reserved"
    return task, event, call


def test_a_crash_after_the_model_call_is_reserved_does_not_pay_twice(
    db_session, monkeypatch, dead_worker
) -> None:
    task, event, _call = dead_worker
    assert event.status == "broker_accepted"  # still open, so it is redelivered
    event.publish_lease_expires_at = database_now(db_session)
    db_session.commit()

    retry = FakeGateway([])
    monkeypatch.setattr(summary_tasks, "get_model_gateway", lambda: retry)
    assert summary_tasks.summarize_conversation.run(task_id=task.id) == (
        "model_budget_exhausted"
    )
    assert retry.prompts == []
    assert db_session.query(ModelCallRecord).filter_by(task_id=task.id).count() == 1
    # Progress did not move, so the next publish summarizes the same messages.
    assert load_summary(db_session, task.conversation_id).version == 0
    db_session.refresh(event)
    assert event.status == "worker_claimed"


@pytest.mark.parametrize("last_run", [False, True])
def test_the_call_a_dead_summary_worker_left_is_settled_as_unknown(
    db_session, monkeypatch, dead_worker, last_run
) -> None:
    task, event, call = dead_worker
    other = ModelCallRecord(
        task_id=task.id,
        execution_attempt_id=call.execution_attempt_id,
        node_name="planner",
        provider="test",
        model_name="test-model",
        billing_status="reserved",
        result_category="reserved",
    )
    db_session.add(other)
    if last_run:
        event.payload = {**event.payload, "runs": MAX_FOLLOW_UP_RUNS}
    db_session.commit()
    monkeypatch.setattr(summary_tasks, "get_model_gateway", lambda: FakeGateway([]))
    redeliver = summary_tasks.summarize_conversation.run

    # While its lease runs, the worker may still be waiting for the answer.
    assert redeliver(task_id=task.id) == "no_event"
    db_session.refresh(call)
    assert call.billing_status == "reserved"

    event.publish_lease_expires_at = database_now(db_session)
    db_session.commit()
    before = dict(task.model_budget_usage)
    assert redeliver(task_id=task.id) == (
        "no_event" if last_run else "model_budget_exhausted"
    )
    for row in (call, other, task, event):
        db_session.refresh(row)
    assert (call.billing_status, call.result_category, call.error_code) == (
        "unknown",
        "unknown",
        "execution_lease_expired_before_settlement",
    )
    assert call.settled_at is not None
    # Nothing is given back: the call may have been billed.
    assert task.model_budget_usage == {**before, "unknown_cost_calls": 1}
    assert other.billing_status == "reserved"  # not the summary's call
    assert event.status == ("cancelled" if last_run else "worker_claimed")


def test_an_empty_answer_keeps_the_old_summary_and_its_progress(db_session) -> None:
    # N-15: an empty list would wipe what earlier rounds kept.
    task = _task(db_session, 12)
    first = _ids(db_session, task)[0]
    set_tenant_scope(db_session, task.company_id)
    old = {
        **empty_summary(),
        "items": [{"text": "旧要点", "source_message_ids": [first]}],
        "covered_through": first,
    }
    save_summary(
        db_session,
        conversation_id=task.conversation_id,
        company_id=task.company_id,
        summary=old,
        expected_version=0,
    )

    assert run_summary(db_session, task.id, FakeGateway([])) == "empty_kept_old"
    loaded = load_summary(db_session, task.conversation_id)
    assert loaded.summary["items"] == old["items"]
    assert loaded.summary["covered_through"] == first


def _reply_of(db_session, task, message_id: int, *, status: str) -> AnalysisTask:
    """Make the message the reply of another task of the conversation."""
    message = db_session.get(ConversationMessage, message_id)
    other = _task_in(db_session, message.conversation, status=status)
    message.analysis_task_id = other.id
    message.status = status
    message.content = None if status == "running" else "报告正在等待审核。"
    db_session.flush()
    return other


def _publish(db_session, other: AnalysisTask, message_id: int) -> None:
    message = db_session.get(ConversationMessage, message_id)
    other.status = message.status = "completed"
    message.content = "迟到的报告"
    db_session.flush()


def _save(db_session, task, **changes) -> None:
    set_tenant_scope(db_session, task.company_id)
    assert save_summary(
        db_session,
        conversation_id=task.conversation_id,
        company_id=task.company_id,
        summary={**empty_summary(), **changes},
        expected_version=0,
    )


@pytest.mark.parametrize("status", ["running", "awaiting_review"])
def test_the_summary_waits_for_a_reply_that_has_no_text_yet(db_session, status) -> None:
    """#302: a report published after later messages still reaches the summary."""
    task = _task(db_session, 12)
    ids = _ids(db_session, task)
    late = _reply_of(db_session, task, ids[1], status=status)
    items = [{"text": "要点", "source_message_ids": [ids[0]]}]

    assert run_summary(db_session, task.id, FakeGateway(items)) == "saved"
    summary = load_summary(db_session, task.conversation_id).summary
    assert summary["covered_through"] == ids[0]

    _publish(db_session, late, ids[1])
    gateway = FakeGateway(items)
    assert run_summary(db_session, late.id, gateway) == "saved"
    assert "迟到的报告" in gateway.prompts[0]
    summary = load_summary(db_session, task.conversation_id).summary
    assert summary["covered_through"] == ids[3]


# The window starts at index 4; a switch may have let the summary reach into it.
@pytest.mark.parametrize("covered", [3, 7])
def test_a_reply_already_passed_over_is_merged_when_it_is_published(
    db_session, covered
) -> None:
    """#302: progress saved before the stop above existed, or read while paused."""
    task = _task(db_session, 12)
    ids = _ids(db_session, task)
    items = [{"text": "要点", "source_message_ids": [ids[covered]]}]
    _save(db_session, task, items=items, covered_through=ids[covered])
    late = _reply_of(db_session, task, ids[1], status="awaiting_review")
    _publish(db_session, late, ids[1])
    gateway = FakeGateway(items)

    assert run_summary(db_session, late.id, gateway) == "saved"
    assert gateway.prompts[0].count('"role"') == 1
    assert "迟到的报告" in gateway.prompts[0]
    summary = load_summary(db_session, task.conversation_id).summary
    assert summary["covered_through"] == ids[covered]
    assert summary["items"] == items


def test_an_item_lost_while_merging_a_late_reply_ends_the_promise(
    db_session, monkeypatch
) -> None:
    """#302: covered_through does not move then, so it cannot tell on its own."""
    monkeypatch.setattr(get_settings(), "complete_history_window_enabled", True)
    task = _long_history(db_session, 20)
    ids = _ids(db_session, task)
    good = {"text": "要点", "source_message_ids": [ids[0]]}
    task.model_budget_snapshot = {**BUDGET, "summary_max_calls": 2}
    for _ in range(2):
        assert run_summary(db_session, task.id, FakeGateway([good])) == "saved"
    before = load_summary(db_session, task.conversation_id).summary
    assert complete_through(before) == before["covered_through"]
    late = _reply_of(db_session, task, ids[1], status="awaiting_review")
    _publish(db_session, late, ids[1])

    bad = {"text": "编造", "source_message_ids": [0]}
    assert run_summary(db_session, late.id, FakeGateway([good, bad])) == "saved"
    after = load_summary(db_session, task.conversation_id).summary
    assert after["covered_through"] == before["covered_through"]
    assert complete_through(after) == 0


class RepeatingGateway(FakeGateway):
    """Answers with the items it was given, as the prompt asks when nothing changed."""

    def chat(self, prompt, system_prompt=None, *, json_mode=False) -> str:
        given = prompt.split("<current_summary>")[1].split("</current_summary>")[0]
        self.items = json.loads(given)
        return super().chat(prompt, system_prompt, json_mode=json_mode)


@pytest.mark.parametrize("shared", [True, False])
def test_an_item_citing_a_failure_notice_no_longer_stops_the_summary(
    db_session, shared
) -> None:
    """#302: before W3-3 failure notices counted as history and could be cited."""
    task = _task(db_session, 12)
    ids = _ids(db_session, task)
    notice = db_session.get(ConversationMessage, ids[1])
    notice.status = "failed"
    sources = [ids[0], ids[1]] if shared else [ids[1]]
    _save(
        db_session,
        task,
        items=[{"text": "旧要点", "source_message_ids": sources}],
        covered_through=ids[1],
    )

    assert run_summary(db_session, task.id, RepeatingGateway([])) == "saved"
    summary = load_summary(db_session, task.conversation_id).summary
    assert summary["items"] == (
        [{"text": "旧要点", "source_message_ids": [ids[0]]}] if shared else []
    )
    assert summary["covered_through"] == ids[3]


def test_an_item_that_lost_a_source_is_rebuilt_before_anything_is_promised(
    db_session, monkeypatch
) -> None:
    monkeypatch.setattr(get_settings(), "complete_history_window_enabled", True)
    task = _long_history(db_session, 20)
    ids = _ids(db_session, task)
    db_session.get(ConversationMessage, ids[1]).status = "failed"
    _save(
        db_session,
        task,
        items=[{"text": "旧要点", "source_message_ids": [ids[0], ids[1]]}],
        covered_through=ids[3],
        complete_through=ids[3],
    )
    gateway = FakeGateway([{"text": "重写", "source_message_ids": [ids[0]]}])

    assert run_summary(db_session, task.id, gateway) == "saved"
    assert "旧要点" not in gateway.prompts[0]
    summary = load_summary(db_session, task.conversation_id).summary
    assert summary["incremental_count"] == 0
    assert complete_through(summary) == summary["covered_through"]
