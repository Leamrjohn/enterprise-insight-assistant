"""Data 节点：生成并执行查询。"""

from typing import Any

from app.modules.analysis.agent_protocol import AgentInput, AgentOutput
from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
from app.modules.analysis.data.data_agent import DataAgent
from app.modules.analysis.data.tool_agent import ToolCallingDataAgent
from app.modules.analysis.metrics.facts import (
    build_confirmed_facts,
    build_data_evidence,
)
from app.modules.runtime.model_governance import model_node_scope
from app.modules.workflow.orchestration.dispatch import (
    DispatchContext,
    dispatch_mode,
    select_dispatch,
    should_escalate_to_model_tools,
)
from app.modules.workflow.orchestration.node_outcome import NodeOutcome
from app.modules.workflow.orchestration.node_runner import NodeStep, run_node
from app.modules.workflow.orchestration.nodes._common import _effective_question
from app.modules.workflow.orchestration.state import WorkflowState
from app.modules.workflow.orchestration.toolsets import build_toolset


def _data_node(state: WorkflowState) -> NodeStep:
    """
    Data 节点：执行 SQL 查询。

    “使用 resolved_question，否则回退原始问题”。和 state["user_id"]，
    DataAgent 根据 question 生成候选 SQL，随后自行校验并执行。
    写 state["data_result"]。
    """

    data_source = state.get("business_data_source")
    snapshot_data = state.get("schema_catalog")
    tools = build_toolset("data", state)
    catalog = (
        SnapshotCatalog.from_snapshot(snapshot_data)
        if data_source is not None and snapshot_data is not None
        else None
    )
    data_context = {}
    if state.get("routing_feedback") is not None:
        data_context["feedback"] = state["routing_feedback"]
    if state.get("retry_context") is not None:
        data_context["retry_context"] = state["retry_context"]
    if state.get("suspected_data"):
        data_context["suspected_data"] = state["suspected_data"]
    if state.get("semantic_review_enabled"):
        data_context.update(
            {
                "plan": state.get("plan") or {},
                "semantic_review_enabled": True,
            }
        )
    question = _effective_question(state)
    is_repair = bool((state.get("routing_feedback") or {}).get("mode"))
    runtime = state.get("tool_runtime")
    mode = (
        dispatch_mode(state.get("company_id"))
        if runtime is not None and catalog is not None and not is_repair
        else "off"
    )
    decision = (
        select_dispatch(
            DispatchContext.build(
                "data",
                question=question,
                plan=state.get("plan"),
                catalog=catalog,
            )
        )
        if mode != "off"
        else None
    )
    # T6: an open circuit fails the node now, before the model writes any SQL.
    blocked = runtime.circuit_open("sql_query") if runtime is not None else None
    if blocked is not None:
        result = AgentOutput(
            success=False, error=blocked.error, error_code=blocked.error_code
        )
    else:
        agent_input = AgentInput(
            question=question,
            user_id=state["user_id"],
            context=data_context,
        )
        with model_node_scope("data", is_repair=is_repair):
            if (
                mode == "enforce"
                and decision is not None
                and decision.layer == "model_chosen"
                and data_source is not None
                and catalog is not None
            ):
                result = ToolCallingDataAgent(
                    tools=tools, data_source=data_source, snapshot_catalog=catalog
                ).run(agent_input)
            else:
                fixed_agent = (
                    DataAgent(
                        tools=tools, data_source=data_source, snapshot_catalog=catalog
                    )
                    if data_source is not None and catalog is not None
                    else DataAgent(tools=tools)
                )
                result = fixed_agent.run(agent_input)
                if (
                    mode == "enforce"
                    and decision is not None
                    and decision.layer == "fixed"
                    and not result.success
                    and should_escalate_to_model_tools(result.error_code)
                    and data_source is not None
                    and catalog is not None
                ):
                    prev_code = result.error_code
                    result = ToolCallingDataAgent(
                        tools=tools, data_source=data_source, snapshot_catalog=catalog
                    ).run(agent_input)
                    result.attempts = {
                        **(result.attempts or {}),
                        "escalated_from_fixed": prev_code,
                    }
        if decision is not None and mode in ("shadow", "enforce"):
            result.attempts = {
                **(result.attempts or {}),
                "dispatch": decision.to_record(mode),
            }
    if result.success:
        update: dict[str, Any] = {
            "data_result": {
                "status": "ready",
                "evidence": result.evidence,
                "attempts": result.attempts,
            }
        }
        update["confirmed_facts"] = [
            fact.model_dump()
            for fact in build_confirmed_facts(
                build_data_evidence(update["data_result"])
            )
        ]
        update["data_outcome"] = NodeOutcome(
            status="succeeded",
            output=update["data_result"],
            checkpoint_patch={"stage": "querying_data"},
        ).model_dump()
        return NodeStep(
            next_node=(
                "knowledge_node"
                if (state.get("plan") or {}).get("route") == "hybrid"
                else "reviewer_node"
            ),
            update=update,
        )
    if result.error_code == "no_matching_records":
        data_result = {
            "status": "insufficient_evidence",
            "error": result.error or "没有匹配的经营记录。",
            "error_code": result.error_code,
            "attempts": result.attempts,
            "candidate": result.evidence[0] if result.evidence else None,
        }
        update = {
            "data_result": data_result,
            "data_outcome": NodeOutcome(
                status="no_matching_records",
                output=data_result,
                error_code=result.error_code,
                checkpoint_patch={"stage": "querying_data"},
            ).model_dump(),
        }
        return NodeStep(
            next_node=(
                "knowledge_node"
                if (state.get("plan") or {}).get("route") == "hybrid"
                else "reviewer_node"
            ),
            update=update,
        )
    if result.error_code in {
        "insufficient_schema",
        "sql_semantic_unsupported",
        "no_matching_records",
        "invalid_result_shape",
        "query_contract_missing",
        "query_contract_incomplete",
    }:
        data_result = {
            "status": "insufficient_evidence",
            "error": result.error or "当前契约快照不足以回答该问题。",
            "error_code": result.error_code,
            "attempts": result.attempts,
            "candidate": result.evidence[0] if result.evidence else None,
        }
        update = {
            "data_result": data_result,
            "data_outcome": NodeOutcome(
                status=(
                    "repairable_error"
                    if result.error_code
                    in {"sql_semantic_unsupported", "query_contract_incomplete"}
                    else "insufficient_evidence"
                ),
                output=data_result,
                error_code=result.error_code,
                retry_hint=(
                    "repair"
                    if result.error_code
                    in {"sql_semantic_unsupported", "query_contract_incomplete"}
                    else "stop"
                ),
                checkpoint_patch={"stage": "querying_data"},
            ).model_dump(),
        }
        return NodeStep(
            next_node=(
                "knowledge_node"
                if (state.get("plan") or {}).get("route") == "hybrid"
                else "reviewer_node"
            ),
            update=update,
        )
    error_code = result.error_code or "business_db_execution_failed"
    retryable = error_code in {
        "business_db_execution_failed",
        "sql_generation_retryable_error",
        "sql_generation_invalid_output",
        "data_attempt_budget_exhausted",
    }
    data_result = {
        "status": "failed",
        "error": result.error or "经营数据查询失败",
        "error_code": error_code,
        "attempts": result.attempts,
        "candidate": result.evidence[0] if result.evidence else None,
    }
    update = {
        "data_result": data_result,
        "data_outcome": NodeOutcome(
            status="retryable_error" if retryable else "denied",
            output=data_result,
            error_code=error_code,
            retry_hint="retry" if retryable else "stop",
            checkpoint_patch={"stage": "querying_data"},
        ).model_dump(),
        "error": result.error,
    }
    return NodeStep(
        next_node=(
            "knowledge_node"
            if (state.get("plan") or {}).get("route") == "hybrid"
            else "reviewer_node"
        ),
        update=update,
    )


data_node = run_node("data_node", "querying_data", _data_node)
