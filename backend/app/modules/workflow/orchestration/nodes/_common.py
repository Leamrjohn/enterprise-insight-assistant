"""工作流节点共用的阶段、检查点和开关。"""

from typing import Literal

from app.modules.workflow.orchestration.state import WorkflowState
from app.modules.workflow.orchestration.toolsets import (  # noqa: F401 - re-exported for nodes
    action_loop_enabled,
    model_tools_enabled,
)


def _route_after_state_extract(
    state: WorkflowState,
) -> Literal["action_loop_node", "planner_node"]:
    """P2a rollout gate: uses ONLY the server-authenticated company_id."""
    if (
        action_loop_enabled(state.get("company_id"))
        and state.get("routing_feedback") is None
    ):
        return "action_loop_node"
    return "planner_node"


def _next_after_plan(plan: dict | None) -> str:
    if not isinstance(plan, dict):
        return "planning_failure_node"
    if plan.get("action") == "analyze":
        return (
            "data_node"
            if plan.get("route") in {"data_only", "hybrid"}
            else "knowledge_node"
        )
    return "planner_terminal_node"


def _effective_question(state: WorkflowState) -> str:
    """Use the Planner's standalone question without overwriting user input."""
    return (state.get("plan") or {}).get("resolved_question") or state["question"]
