"""W1-4 (decision 50): the five memory sources reach the models through one entry."""

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest
from app.core.settings import get_settings
from app.modules.conversations.state import STATE_SNAPSHOT_KEY, empty_state
from app.modules.conversations.summary import SUMMARY_SNAPSHOT_KEY
from app.modules.workflow.orchestration import nodes

MESSAGES = [{"id": 9, "role": "user", "content": "7月销售额？"}]
OLD_RULE = {"id": 1, "content": "以后只看华东区。"}
NEW_RULE = {"id": 5, "content": "以后只看2025年。"}
EXTRACTED = empty_state() | {"constraints": {"region": {"value": "华东"}}}
SUMMARY = ["用户要求只看华东区"]
MEMORY = [{"memory_id": 3, "content": {}}]
PLAN = {"action": "analyze", "route": "data_only", "reason": "查询"}


def _state(**changes) -> dict:
    return {
        "question": "8月销售额？",
        "user_id": 1,
        "company_id": 2,
        "plan": PLAN,
        "conversation_context": {
            "messages": MESSAGES,
            "standing_constraints": [OLD_RULE, NEW_RULE],
            STATE_SNAPSHOT_KEY: {
                "state": empty_state(),
                "version": 1,
                "message_id": 10,
                "tracked_since_message_id": 3,
            },
            SUMMARY_SNAPSHOT_KEY: {"version": 1, "items": SUMMARY},
        },
        "conversation_state": EXTRACTED,
        "planner_memory": MEMORY,
        "core_memory": "口径：含税",
        "semantic_review_enabled": True,
        **changes,
    }


class _Stop(Exception):
    """Raised by the stand-ins once they have recorded what they were given."""


def _inputs(monkeypatch, state: dict) -> dict[str, dict]:
    """What the Planner, the action loop and plan review are each called with."""
    seen: dict[str, dict] = {}

    class Planner:
        def run(self, agent_input):
            seen["planner"] = agent_input.context
            raise _Stop

    class Loop:
        def __init__(self, **_kw):
            pass

        def run(self, **kwargs):
            seen["loop"] = kwargs
            raise _Stop

    class Review:
        def review_plan(self, **kwargs):
            seen["review"] = kwargs
            raise _Stop

    monkeypatch.setattr(nodes.planner, "PlannerAgent", Planner)
    monkeypatch.setattr(nodes.planner, "SemanticReviewService", Review)
    monkeypatch.setattr(nodes.action_loop, "ActionLoopAgent", Loop)
    monkeypatch.setattr(nodes.action_loop, "build_toolset", lambda *_a: None)
    with pytest.raises(_Stop):
        nodes.planner_node(state)  # type: ignore[arg-type]
    with pytest.raises(_Stop):
        nodes.planner_semantic_review_node(state)  # type: ignore[arg-type]
    with pytest.raises(_Stop):
        nodes.action_loop_node({**state, "tool_runtime": SimpleNamespace()})  # type: ignore[arg-type]
    return seen


@pytest.mark.parametrize("mode", ["off", "shadow", "enforce"])
def test_every_caller_reads_the_same_memory(monkeypatch, mode):
    monkeypatch.setattr(get_settings(), "conversation_state_mode", mode)
    monkeypatch.setattr(get_settings(), "conversation_summary_mode", mode)
    seen = _inputs(monkeypatch, _state())

    history = (
        {
            "messages": MESSAGES,
            # Said before the state tracked the conversation, so not in it.
            "standing_constraints": [OLD_RULE],
            "conversation_state": EXTRACTED,
        }
        if mode == "enforce"
        else {"messages": MESSAGES, "standing_constraints": [OLD_RULE, NEW_RULE]}
    )
    summary = SUMMARY if mode == "enforce" else None
    assert seen["planner"] == {
        "conversation_context": history,
        **({"history_summary": summary} if summary else {}),
        "planner_memory": MEMORY,
        "core_memory": "口径：含税",
    }
    loop, review = seen["loop"], seen["review"]
    assert loop["conversation_context"] == review["conversation_context"] == history
    assert loop["history_summary"] == review["history_summary"] == summary
    assert (loop["planner_memory"], loop["core_memory"]) == (MEMORY, "口径：含税")
    # A check sees what the user said, never long-term memory (decision 50).
    assert not {"planner_memory", "core_memory"} & set(review)


def test_empty_sources_are_passed_as_before(monkeypatch):
    seen = _inputs(
        monkeypatch,
        _state(
            conversation_context=None,
            conversation_state=None,
            planner_memory=[],
            core_memory=None,
        ),
    )
    assert seen["planner"] == {"conversation_context": None}
    loop = seen["loop"]
    assert (loop["planner_memory"], loop["core_memory"]) == ([], None)
    assert (loop["conversation_context"], loop["history_summary"]) == (None, None)


@pytest.mark.parametrize("mode", ["off", "shadow", "enforce"])
@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"conversation_state": EXTRACTED}, False),  # NEW_RULE names a year
        (
            {
                "conversation_context": None,
                "conversation_state": {"constraints": {"period": {"value": "2025"}}},
            },
            False,
        ),
        ({"conversation_context": {"standing_constraints": [OLD_RULE]}}, True),
    ],
)
def test_a_remembered_period_stops_an_all_time_query_in_every_mode(
    monkeypatch, mode, changes, expected
):
    monkeypatch.setattr(get_settings(), "conversation_state_mode", mode)
    state = _state(question="历史累计销售额是多少？", **changes)
    assert nodes.data._asks_all_time(state) is expected  # type: ignore[arg-type]


MEMORY_KEYS = {
    "conversation_context",
    "conversation_state",
    "planner_memory",
    "core_memory",
}
# Besides the entry: the extractor reads the messages it extracts from, and the
# Reviewer marks which of the memories used are out of date (decision 50, call 9).
ALLOWED = {
    ("state_extract.py", "conversation_context"),
    ("reviewer.py", "planner_memory"),
}


def _state_reads(source: str) -> set[str]:
    """Keys read as ``state["key"]`` or ``state.get("key")``; an alias gets past it."""
    keys = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Subscript):
            owner, key = node.value, node.slice
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "get"
            and node.args
        ):
            owner, key = node.func.value, node.args[0]
        else:
            continue
        if getattr(owner, "id", None) == "state" and isinstance(key, ast.Constant):
            keys.add(key.value)
    return keys


def test_no_other_node_reads_memory():
    folder = Path(nodes.__file__).parent
    found = {
        (path.name, key)
        for path in folder.glob("*.py")
        if path.name != "planning_context.py"
        for key in _state_reads(path.read_text(encoding="utf-8")) & MEMORY_KEYS
    }
    assert found == ALLOWED
