"""N-15 step 2: plan review, table seeding, repair and subject keep the conversation."""

import json
from types import SimpleNamespace

from app.modules.analysis.action_loop import _history_texts
from app.modules.analysis.planner.planning import (
    _standing_constraints_note,
    build_planning_repair_prompt,
)
from app.modules.conversations.state import empty_state
from app.modules.conversations.state_update import apply_update
from app.modules.reporting.semantic_review_service import _review_history
from app.modules.workflow.tasks import _state_with_subject
from pydantic import BaseModel, ValidationError

STANDING = {"standing_constraints": [{"id": 3, "content": "以后只看华东区。"}]}


def test_plan_review_sees_the_summary_and_the_assumed_period():
    history = _review_history(
        {"messages": [{"role": "user", "content": "那8月呢？"}]},
        summary=["用户只看已交付订单"],
        assumptions=[{"slot": "time_range", "message": "按最近一个完整季度分析。"}],
    )
    assert history["summary"] == ["用户只看已交付订单"]
    assert history["time_assumption"] == ["按最近一个完整季度分析。"]


def test_plan_review_without_them_is_unchanged():
    assert "summary" not in _review_history({"messages": []})


def test_table_seeding_reads_the_conditions_still_in_force():
    # The state as apply_update really leaves it: constraints keyed by dimension.
    state, rejected = apply_update(
        empty_state(),
        [
            {
                "dimension": "region",
                "op": "include",
                "value": "华东",
                "source_message_id": 1,
                "quote": "只看华东区",
            }
        ],
        [SimpleNamespace(id=1, role="user", content="后面都只看华东区。")],
    )
    assert not rejected
    texts = _history_texts({**STANDING, "conversation_state": state})
    assert "以后只看华东区。" in texts
    assert {"region", "华东", "只看华东区"} <= set(texts)


def test_the_repair_prompt_explains_the_standing_requests():
    class _Plan(BaseModel):
        action: str

    try:
        _Plan.model_validate({})
    except ValidationError as error:
        prompt = build_planning_repair_prompt(
            "那8月呢？", STANDING, json.dumps({"action": "analyze"}), error
        )
    assert "standing_constraints 是用户更早提出" in prompt


def test_a_request_beside_the_state_says_which_of_the_two_wins():
    # #266: the state may be older than a request it missed.
    held = {"constraints": {"region": {"value": "华东", "source_message_id": 1}}}
    rule = "id 更大的要求与某一项冲突时"
    both = _standing_constraints_note({**STANDING, "conversation_state": held})
    assert rule in both
    for state in ({}, {"conversation_state": empty_state()}):
        assert rule not in _standing_constraints_note({**STANDING, **state})


def test_the_scope_analysed_becomes_the_subject():
    saved = _state_with_subject(
        {
            "conversation_state": empty_state(),
            "plan": {"evaluation_scope": {"entities": ["华东区"], "period": "2025-08"}},
        },
        7,
    )
    assert saved["clock"] == {"subject": 7}
    assert saved["subject"] == {"entities": ["华东区"], "period": "2025-08"}


def test_no_scope_leaves_the_subject_alone():
    state = empty_state()
    assert _state_with_subject({"conversation_state": state, "plan": {}}, 7) is state
