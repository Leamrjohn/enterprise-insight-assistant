"""Knowledge 节点：检索文档证据。"""

from app.core.config.snapshot import runtime_settings
from app.modules.analysis.agent_protocol import AgentInput
from app.modules.analysis.planner.period import plan_validity_window
from app.modules.knowledge.agent import KnowledgeAgent
from app.modules.knowledge.rag.validity import business_today
from app.modules.knowledge.tool_agent import ToolCallingKnowledgeAgent
from app.modules.reporting.placeholders import fact_figures
from app.modules.runtime.model_governance import model_node_scope
from app.modules.workflow.orchestration.dispatch import (
    DispatchContext,
    dispatch_mode,
    select_dispatch,
)
from app.modules.workflow.orchestration.node_outcome import NodeOutcome, stop_status
from app.modules.workflow.orchestration.node_runner import NodeStep, run_node
from app.modules.workflow.orchestration.nodes._common import _effective_question
from app.modules.workflow.orchestration.router import MAX_EXTERNAL_RETRIES
from app.modules.workflow.orchestration.state import WorkflowState
from app.modules.workflow.orchestration.toolsets import build_toolset
from app.modules.workflow.orchestration.watermark import CALLS_KEPT

# The task's two retry rounds, one search of the whole question each.
_SEARCHES_KEPT = MAX_EXTERNAL_RETRIES


def _points_to_search(state: WorkflowState) -> dict[int, str]:
    """#299: the points to look up one by one, by number; {} to search the whole
    question: for a single point, or when that would cost a retry its searches."""
    if (
        not runtime_settings().knowledge_by_point_enabled
        or state.get("document_ids") == []
    ):
        return {}
    points = {
        number: point["point"]
        for number, point in enumerate(state.get("points") or [], start=1)
        if "knowledge" in point["sources"]
    }
    if len(points) < 2:
        return {}
    runtime = state.get("tool_runtime")
    if runtime is not None and (
        runtime.calls_left("rag_search") - len(points) < _SEARCHES_KEPT
        or runtime.calls_left() - len(points) < CALLS_KEPT
    ):
        return {}
    return points


def _knowledge_node(state: WorkflowState) -> NodeStep:
    """
    Knowledge 节点：检索文档证据。

    “使用 resolved_question，否则回退原始问题”和 state["user_id"]，
    写 state["knowledge_result"]。
    """
    support_check = runtime_settings().knowledge_support_check_enabled
    tools = build_toolset("knowledge", state)
    question = _effective_question(state)
    mode = (
        dispatch_mode(state.get("company_id"))
        if state.get("tool_runtime") is not None
        else "off"
    )
    # Repair rounds stay on the fixed path; the first pass is always dispatched.
    decision = (
        select_dispatch(
            DispatchContext.build(
                "knowledge", question=question, plan=state.get("plan")
            )
        )
        if state.get("routing_feedback") is None
        else None
    )
    executed = (
        "model_chosen"
        if mode == "enforce"
        and decision is not None
        and decision.layer == "model_chosen"
        else "fixed"
    )
    if executed == "model_chosen":
        agent = ToolCallingKnowledgeAgent(tools=tools, support_check=support_check)
    else:
        agent = KnowledgeAgent(tools=tools, support_check=support_check)
    points = _points_to_search(state) if executed == "fixed" else {}
    with model_node_scope("knowledge"):
        result = agent.run(
            AgentInput(
                question=question,
                user_id=state["user_id"],
                context={
                    "company_id": state.get("company_id"),
                    "confirmed_facts": state.get("confirmed_facts") or [],
                    # W2-4: with these the answer points at figures by number.
                    "figures": (
                        fact_figures(state.get("data_result") or {})
                        if runtime_settings().number_placeholders_enabled
                        else None
                    ),
                    **(
                        {
                            "validity_window": plan_validity_window(
                                question, state.get("plan"), business_today()
                            ).to_parameter()
                        }
                        if runtime_settings().plan_period_enabled
                        else {}
                    ),
                    **({"points": points} if points else {}),
                    **(
                        {"retry_context": state["retry_context"]}
                        if state.get("retry_context") is not None
                        else {}
                    ),
                    **(
                        {"document_ids": state["document_ids"]}
                        if state.get("document_ids") is not None
                        else {}
                    ),
                    **(
                        {"feedback": state["routing_feedback"]}
                        if state.get("routing_feedback") is not None
                        else {}
                    ),
                },
            )
        )
    if decision is not None and decision.rule != "default_fixed":
        result.attempts = {
            **(result.attempts or {}),
            "dispatch": decision.to_record(mode, executed),
        }
    if result.success:
        knowledge_result = {
            "status": ("ready" if result.evidence else "insufficient_evidence"),
            "answer": result.answer,
            "evidences": result.evidence,
        }
        if result.error_code is not None:
            knowledge_result["error_code"] = result.error_code
        if result.attempts:
            knowledge_result["attempts"] = result.attempts
        update = {
            "knowledge_result": knowledge_result,
            "knowledge_outcome": NodeOutcome(
                status=("succeeded" if result.evidence else "insufficient_evidence"),
                output=knowledge_result,
                error_code=result.error_code,
                checkpoint_patch={"stage": "retrieving_knowledge"},
            ).model_dump(),
        }
        return NodeStep(
            next_node="reviewer_node",
            update=update,
        )
    error_code = result.error_code or "knowledge_retrieval_failed"
    outcome_status = (
        "retryable_error"
        if error_code == "knowledge_retrieval_failed"
        else stop_status(error_code)
    )
    update = {
        "knowledge_result": {
            "status": "failed",
            "error": result.error or "文档检索失败",
            "error_code": error_code,
        },
        "knowledge_outcome": NodeOutcome(
            status=outcome_status,
            output={},
            error_code=error_code,
            retry_hint="retry" if outcome_status == "retryable_error" else "stop",
            checkpoint_patch={"stage": "retrieving_knowledge"},
        ).model_dump(),
    }
    return NodeStep(
        next_node="reviewer_node",
        update=update,
    )


knowledge_node = run_node("knowledge_node", "retrieving_knowledge", _knowledge_node)
