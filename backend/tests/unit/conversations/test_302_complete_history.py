"""#302: with the switch on, a history either misses nothing or says so."""

import random
from types import SimpleNamespace

import pytest
from app.core.settings import get_settings
from app.modules.analysis.planner.planning import (
    PlannerInputs,
    build_planning_system_prompt,
    build_planning_user_prompt,
    planner_context,
)
from app.modules.conversations.review_hold import without_held
from app.modules.conversations.service import (
    COMPLETE_WINDOW_FETCH,
    build_complete_context,
    context_window_start,
    summary_window_start,
)
from app.modules.conversations.summarizer import parse_output
from app.modules.conversations.summary import (
    SUMMARY_SNAPSHOT_KEY,
    complete_through,
    empty_summary,
)
from app.modules.conversations.summary_update import planner_summary
from app.modules.runtime.context.compressors import compress_history
from app.modules.runtime.context.engine import count_tokens
from app.modules.runtime.context.policies.planner import PLANNER
from app.modules.runtime.prompts import get_prompt_registry
from app.modules.workflow.orchestration.nodes import planning_context as nodes_context

QUESTION = "那7月呢？"
REPLY = "华东区销售额环比变化的原因包括季节性和大客户暂停采购。"


def _message(message_id: int, content: str | None, role: str | None = None):
    role = role or ("user" if message_id % 2 else "assistant")
    return SimpleNamespace(id=message_id, role=role, content=content)


def _turns(count: int, *, asked: int = 30, replied: int = 300) -> list:
    """``count`` question and reply pairs of the given lengths."""
    return [
        _message(i, ("查华东销售额" * 200)[:asked] if i % 2 else (REPLY * 40)[:replied])
        for i in range(1, 2 * count + 1)
    ]


def _summary(through: int, items: int = 0, chars: int = 60) -> dict:
    return empty_summary() | {
        "items": [
            {"text": (REPLY * 5)[:chars], "source_message_ids": [1]}
            for _ in range(items)
        ],
        "covered_through": through,
        "complete_through": through,
    }


def _ids(context: dict) -> list[int]:
    return [m["id"] for m in context["messages"]]


def test_short_messages_are_cut_by_tokens_not_by_count():
    context = build_complete_context(
        _turns(8, replied=20), question=QUESTION, summary={}
    )
    assert context is not None
    assert _ids(context) == list(range(1, 17))
    assert context["history_complete"] is True
    assert "history_truncated" not in context


def test_a_message_in_neither_place_breaks_the_promise():
    messages = _turns(20)
    whole = build_complete_context(messages, question=QUESTION, summary=_summary(40))
    assert whole is not None
    newest_outside = _ids(whole)[0] - 1
    assert newest_outside > 0
    for through, promised in ((newest_outside, True), (newest_outside - 1, False)):
        context = build_complete_context(
            messages, question=QUESTION, summary=_summary(through)
        )
        assert (context is not None) is promised


def test_whatever_the_conversation_nothing_is_missing_and_the_prompt_fits():
    rng = random.Random(302)
    promised = 0
    for _ in range(300):
        messages = [
            _message(i, "华东" * rng.choice([1, 8, 30, 150, 500]))
            for i in range(1, rng.randint(2, 40))
        ]
        summary = _summary(
            rng.randint(0, len(messages)), rng.randint(0, 8), rng.choice([20, 120])
        )
        question = "问" * rng.choice([5, 100, 1000])
        context = build_complete_context(messages, question=question, summary=summary)
        if context is None:
            continue
        promised += 1
        shown = _ids(context)
        assert all(
            m.id in shown or m.id <= summary["complete_through"] for m in messages
        )
        texts = [item["text"] for item in summary["items"]]
        sent, _ = planner_context(
            question, PlannerInputs(context, None, None, None, None, texts)
        )
        assert sent.conversation_context is not None
        assert sent.conversation_context["history_complete"] is True
        assert (sent.history_summary or []) == texts
    assert promised > 30


@pytest.mark.parametrize("asked, replied", [(30, 300), (30, 60), (100, 300), (30, 800)])
def test_a_question_asked_before_the_last_summary_is_saved_misses_nothing(
    asked, replied
):
    """The summary of turn n-1 is all there is when turn n+1 is asked."""
    for turns in range(1, 30):
        start = summary_window_start(
            _turns(max(turns - 1, 0), asked=asked, replied=replied)
        )
        summary = _summary(start - 1, items=8) if start else {}
        assert build_complete_context(
            _turns(turns, asked=asked, replied=replied),
            question=QUESTION,
            summary=summary,
        ), turns


def test_the_summary_waits_until_the_history_is_long_and_keeps_the_newest_out():
    assert summary_window_start([]) is None
    assert summary_window_start(_turns(2)) is None
    long = _turns(20)
    start = summary_window_start(long)
    assert start is not None
    assert (context_window_start(long) or 0) < start <= long[-1].id
    # Even a latest message too long to keep stays out of the summary.
    huge = [*long, _message(41, "数" * 4000)]
    assert summary_window_start(huge) == 41


@pytest.mark.parametrize("fetched, promised", [(99, True), (100, False)])
def test_older_messages_that_were_never_fetched_break_the_promise(fetched, promised):
    # Blank messages cost nothing, so even a full fetch can fit in the window.
    messages = [_message(i, " ") for i in range(1, fetched)] + [_message(fetched, "好")]
    context = build_complete_context(messages, question=QUESTION, summary={})
    assert (context is not None) is promised


def test_no_window_can_hold_what_is_fetched():
    smallest = {"id": 1, "role": "user", "content": "x", "content_truncated": False}
    assert COMPLETE_WINDOW_FETCH * count_tokens(smallest) > PLANNER.available_tokens


def test_a_summary_that_lost_an_item_promises_nothing():
    assert complete_through(_summary(9)) == 9
    assert complete_through(_summary(9) | {"covered_through": 12}) == 0
    assert complete_through(empty_summary() | {"covered_through": 9}) == 0
    assert parse_output('{"summary_items": [{"text": "a"}, "b"]}').malformed == 1


def test_an_item_only_partly_outside_the_window_is_kept_for_a_complete_history():
    summary = {"items": [{"text": "跨窗口", "source_message_ids": [4, 5]}]}
    assert planner_summary(summary, window_start_id=5) == []
    assert planner_summary(summary, window_start_id=5, keep_partly_outside=True) == [
        "跨窗口"
    ]
    assert planner_summary(summary, window_start_id=4, keep_partly_outside=True) == []


COMPLETE = {"messages": [], "history_complete": True}
STATE = {"constraints": {}, "subject": {}}


def test_the_complete_prompt_never_mentions_truncated_history():
    context = {
        **COMPLETE,
        "conversation_state": STATE,
        "standing_constraints": [{"id": 1, "content": "以后只看华东区"}],
        "clarification_missing_fields": ["time_range"],
        "business_today": "2026-12-25",
    }
    prompt = build_planning_system_prompt(True) + build_planning_user_prompt(
        QUESTION, context, history_summary=["问过华东"]
    )
    assert "history_truncated" not in prompt
    assert "conversation_state.constraints 和 standing_constraints" in prompt


def test_the_two_system_prompts_differ_only_in_the_two_history_rules():
    registry = get_prompt_registry()
    old = registry.text("planner.system").split("\n")
    new = registry.text("planner.system_complete_history").split("\n")
    assert len(old) == len(new)
    changed = [a for a, b in zip(old, new, strict=True) if a != b]
    assert [line[:24] for line in changed] == [
        "若 conversation_context.history_truncated"[:24],
        "字段 evaluation_scope：仅 action"[:24],
    ]
    assert "历史记录或模型猜测补全" not in "\n".join(new)


def test_compressing_a_complete_history_marks_only_the_replies():
    messages = [
        {"id": 1, "role": "assistant", "content": REPLY * 9},
        {"id": 2, "role": "user", "content": "好"},
        {"id": 3, "role": "assistant", "content": "好"},
    ]
    shrunk = compress_history({"messages": messages, "history_complete": True})
    assert shrunk["messages"][0]["content_truncated"] is True
    assert "history_truncated" not in shrunk


def test_a_summary_dropped_for_the_budget_takes_the_promise_with_it():
    sent, manifest = planner_context(
        QUESTION,
        PlannerInputs(
            {**COMPLETE, "messages": [{"id": 9, "role": "user", "content": "好"}]},
            {"code": "长反馈" * 250},
            None,
            None,
            None,
            [(REPLY * 5)[:120]] * 8,
        ),
    )
    assert sent.history_summary is None
    assert sent.conversation_context is not None
    assert sent.conversation_context["history_truncated"] is True
    assert "history_complete" not in sent.conversation_context
    assert manifest is not None and manifest.over_budget is False


@pytest.mark.parametrize("items, truncated", [(["草稿要点"], True), ([], None)])
def test_a_held_report_takes_the_summary_and_the_promise(items, truncated):
    snapshot = {
        "messages": [{"id": 9, "role": "assistant", "content": "草稿正文"}],
        "history_complete": True,
        SUMMARY_SNAPSHOT_KEY: {"version": 1, "items": items},
    }
    kept = without_held(snapshot, {9: "报告正在等待审核。"})
    assert kept is not None
    assert "草稿" not in str(kept)
    assert kept.get("history_truncated") is truncated
    assert ("history_complete" in kept) is (truncated is None)


@pytest.mark.parametrize(
    "enabled, mode, items, expected",
    [
        (True, "enforce", ["要点"], {"history_complete": True}),
        (True, "off", [], {"history_complete": True}),
        (True, "off", ["要点"], {"history_truncated": True}),
        (False, "enforce", ["要点"], {"history_truncated": True}),
        (False, "enforce", [], {"history_truncated": False}),
    ],
)
def test_a_retry_after_a_switch_changed_goes_back_to_the_old_rules(
    monkeypatch, enabled, mode, items, expected
):
    monkeypatch.setattr(get_settings(), "complete_history_window_enabled", enabled)
    monkeypatch.setattr(get_settings(), "conversation_summary_mode", mode)
    state = {
        "conversation_context": {
            **COMPLETE,
            SUMMARY_SNAPSHOT_KEY: {"version": 1, "items": items},
        }
    }
    context = nodes_context.planning_context(state).conversation_context  # type: ignore[arg-type]
    assert context == {"messages": [], **expected}


def test_a_period_said_beyond_the_old_window_still_stops_an_all_time_query():
    said = {"id": 1, "role": "user", "content": "以后只看2025年"}
    later = [{"id": i, "role": "user", "content": "好"} for i in range(2, 10)]
    context = {"messages": [said, *later], "history_complete": True}
    assert nodes_context.remembers_a_period({"conversation_context": context})  # type: ignore[arg-type]
