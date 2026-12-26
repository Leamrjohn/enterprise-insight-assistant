"""工作流节点共用的阶段、检查点和开关。"""

from typing import Any, Literal

from app.modules.workflow.orchestration.node_outcome import NodeOutcome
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


def _no_records_update(
    data_result: dict[str, Any], checkpoint_patch: dict[str, Any]
) -> dict[str, Any]:
    """The query ran and matched nothing: one shape for both routes (#272)."""
    data_result = {
        "status": "insufficient_evidence",
        "error_code": "no_matching_records",
        **data_result,
    }
    return {
        "data_result": data_result,
        "data_outcome": NodeOutcome(
            status="no_matching_records",
            output=data_result,
            error_code="no_matching_records",
            checkpoint_patch=checkpoint_patch,
        ).model_dump(),
    }


def _effective_question(state: WorkflowState) -> str:
    """Use the Planner's standalone question without overwriting user input."""
    return (state.get("plan") or {}).get("resolved_question") or state["question"]
