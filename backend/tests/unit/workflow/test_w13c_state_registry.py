"""W1-3c (decision 57): every workflow state field has a real writer and a real
reader in the running code, or is listed here as waiting to be deleted.

Counted as a write: a node's update, and an input run_analysis was given.
Counted as a read: ``state.get("x")`` / ``state["x"]`` in the graph's code, and the
same on the final ``workflow_result`` the worker saves.  Not counted: the type in
state.py, empty initial values, the resume list, checkpoint copies and tests.
"""

import ast
from pathlib import Path

import pytest
from app.modules.workflow.lifecycle.recovery import _DECISIONS
from app.modules.workflow.orchestration import router
from app.modules.workflow.orchestration.nodes import smart_router
from app.modules.workflow.orchestration.state import WorkflowState

WORKFLOW = Path(__file__).resolve().parents[3] / "app" / "modules" / "workflow"
SOURCES = [
    *(
        path
        for path in sorted((WORKFLOW / "orchestration").rglob("*.py"))
        if path.name != "state.py"
    ),
    WORKFLOW / "tasks.py",
]

# Nobody reads these.  The list may only get shorter: W1-3d deletes them.
PENDING_DELETION = {
    # planner_failure, planner_result and terminal_result already say it.
    "semantic_review_outcome",
    # Each *_outcome, planner_failure and terminal_result carry the error code.
    "error",
    # execution._retry_resume_state looks at it, but every node's decision resumes at
    # that node, so it only ever picks the decision it already had.
    "recovery_decision",
}

# Read under a computed key, which the scan cannot see; tested below.
DYNAMIC_READS = {
    "data_outcome": "router._outcome_from_state",
    "knowledge_outcome": "router._outcome_from_state",
    "reviewer_outcome": "router._outcome_from_state",
    "planner_outcome": "smart_router_node (replan)",
}


def _key(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _is_empty(node: ast.AST) -> bool:
    """None, 0, False, [] and {}: an initial value, not information."""
    if isinstance(node, ast.Constant):
        return not node.value
    return isinstance(node, ast.List | ast.Dict) and not ast.unparse(node).strip("[]{}")


def reads_in(tree: ast.AST) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "get"
            and node.args
        ):
            owner, key = node.func.value, _key(node.args[0])
        elif isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load):
            owner, key = node.value, _key(node.slice)
        else:
            continue
        if (
            key
            and isinstance(owner, ast.Name)
            and owner.id in {"state", "workflow_result"}
        ):
            found.add(key)
    return found


def _dict_keys(node: ast.AST | None, *, skip_empty: bool) -> set[str]:
    if not isinstance(node, ast.Dict):
        return set()
    found: set[str] = set()
    for key, value in zip(node.keys, node.values, strict=True):
        if key is None:  # **{...} or **({...} if condition else {})
            for branch in (
                (value.body, value.orelse) if isinstance(value, ast.IfExp) else (value,)
            ):
                found |= _dict_keys(branch, skip_empty=skip_empty)
        elif (name := _key(key)) and not (skip_empty and _is_empty(value)):
            found.add(name)
    return found


def writes_in(tree: ast.AST) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.keyword) and node.arg == "update":
            found |= _dict_keys(node.value, skip_empty=False)
        elif isinstance(node, ast.Assign | ast.AnnAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name):
                    if target.id in {"update", "updates"}:
                        found |= _dict_keys(node.value, skip_empty=False)
                    elif target.id == "initial_state":
                        found |= _dict_keys(node.value, skip_empty=True)
                elif (
                    isinstance(target, ast.Subscript)
                    and isinstance(target.value, ast.Name)
                    and target.value.id in {"update", "updates", "initial_state"}
                    and (name := _key(target.slice))
                ):
                    found.add(name)
        elif (
            isinstance(node, ast.FunctionDef)
            and node.name.endswith("_node")
            and node.name.startswith("_")
        ):
            for inner in ast.walk(node):  # a node may return its update as is
                if isinstance(inner, ast.Return):
                    found |= _dict_keys(inner.value, skip_empty=False)
    return found


def test_the_scan_tells_reads_and_writes_from_mentions() -> None:
    tree = ast.parse(
        """
initial_state = {"empty": None, "none_left": [], "given": question}
initial_state["late"] = core
def _a_node(state):
    context = {"mentioned": 1}
    state.get("read"), state["indexed"], other.get("not_state")
    update = {"written": 1, **({"maybe": 2} if x else {})}
    update["added"] = 3
    return {"returned": None}
def helper():
    return {"not_an_update": 1}
NodeStep(next_node=None, update={"stepped": 1})
"""
    )
    assert reads_in(tree) == {"read", "indexed"}
    assert writes_in(tree) == {
        *("given", "late", "written", "maybe", "added", "returned", "stepped")
    }


def test_a_stored_recovery_decision_never_changes_the_choice() -> None:
    # If this fails, recovery_decision has a real reader: take it off the list.
    assert all(node == each.resume_node for node, each in _DECISIONS.items())


def test_every_state_field_is_written_and_read() -> None:
    trees = [ast.parse(path.read_text(encoding="utf-8")) for path in SOURCES]
    fields = set(WorkflowState.__annotations__)
    written = set().union(*map(writes_in, trees)) & fields
    read = (set().union(*map(reads_in, trees)) | set(DYNAMIC_READS)) & fields

    assert set(DYNAMIC_READS) <= fields
    assert fields - written == set(), "nothing writes these"
    # Fails for a new field nobody reads, and for a listed one that is now read or
    # gone: take it off the list.
    assert fields - read == PENDING_DELETION


@pytest.mark.parametrize("name", ["data", "knowledge", "reviewer"])
def test_the_router_reads_each_node_outcome(name) -> None:
    raw = {"status": "succeeded", "output": {}, "error_code": f"{name}_code"}
    outcome = router._outcome_from_state({f"{name}_outcome": raw}, name)
    assert outcome is not None and outcome.error_code == f"{name}_code"


def test_a_replan_reads_the_planner_outcome(monkeypatch) -> None:
    monkeypatch.setattr(
        smart_router, "choose_next_action", lambda state: ("replan", "why")
    )
    monkeypatch.setattr(smart_router, "retry_round_fits", lambda calls, tokens: True)
    monkeypatch.setattr(smart_router, "build_feedback", lambda *args: None)
    step = smart_router._smart_router_node(
        {
            "question": "销售额",
            "plan": {"action": "analyze", "route": "data_only"},
            "planner_outcome": {"error_code": "from_planner_outcome"},
        }
    )
    assert step.update["retry_context"]["error_code"] == "from_planner_outcome"
