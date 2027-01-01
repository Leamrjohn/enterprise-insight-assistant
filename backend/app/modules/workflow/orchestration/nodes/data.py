"""Data 节点：生成并执行查询。"""

from typing import Any

from app.core.config.snapshot import runtime_settings
from app.modules.analysis.agent_protocol import AgentInput, AgentOutput
from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
from app.modules.analysis.data.data_agent import DataAgent
from app.modules.analysis.data.tool_agent import ToolCallingDataAgent
from app.modules.analysis.metrics.facts import (
    build_confirmed_facts,
    build_data_evidence,
)
from app.modules.analysis.planner.facts import (
    asks_all_time,
    limits_time,
)
from app.modules.analysis.tool_protocol import Toolset
from app.modules.runtime.model_governance import model_node_scope
from app.modules.workflow.orchestration.dispatch import (
    DispatchContext,
    DispatchDecision,
    DispatchLayer,
    DispatchMode,
    dispatch_mode,
    select_dispatch,
)
from app.modules.workflow.orchestration.node_outcome import NodeOutcome, stop_status
from app.modules.workflow.orchestration.node_runner import NodeStep, run_node
from app.modules.workflow.orchestration.nodes._common import (
    _effective_question,
    _no_records_update,
)
from app.modules.workflow.orchestration.nodes.planning_context import (
    remembers_a_period,
)
from app.modules.workflow.orchestration.nodes.smart_router import round_budget_fits
from app.modules.workflow.orchestration.router import (
    RETRYABLE_DATA_CODES,
    build_scope_fingerprint,
)
from app.modules.workflow.orchestration.state import WorkflowState
from app.modules.workflow.orchestration.toolsets import build_toolset
from app.modules.workflow.orchestration.watermark import task_watermark

_DEAD_END_DOCUMENT_FALLBACK_CODES = frozenset(
    {
        "insufficient_schema",
        "metric_contract_incomplete",
        "metric_contract_insufficient",
        "metric_contract_irrelevant",
    }
)


def _can_fall_back_to_documents(state: WorkflowState, error_code: str | None) -> bool:
    return (
        runtime_settings().data_dead_end_document_fallback_enabled
        and (state.get("plan") or {}).get("route") == "data_only"
        and error_code in _DEAD_END_DOCUMENT_FALLBACK_CODES
        and bool(state.get("document_ids"))
        and not state.get("data_fallback")
        and round_budget_fits("retry_knowledge", state)
    )


def _run_layer(
    decision: DispatchDecision | None,
    mode: DispatchMode,
    *,
    tools: Toolset,
    data_source: Any,
    catalog: SnapshotCatalog | None,
    agent_input: AgentInput,
) -> tuple[AgentOutput, DispatchLayer]:
    """Run the one layer dispatch chose; never move to another layer on failure."""
    if (
        decision is not None
        and decision.layer == "model_chosen"
        and mode == "enforce"
        and data_source is not None
        and catalog is not None
    ):
        agent: DataAgent | ToolCallingDataAgent = ToolCallingDataAgent(
            tools=tools, data_source=data_source, snapshot_catalog=catalog
        )
        return agent.run(agent_input), "model_chosen"
    agent = (
        DataAgent(tools=tools, data_source=data_source, snapshot_catalog=catalog)
        if data_source is not None and catalog is not None
        else DataAgent(tools=tools)
    )
    if decision is not None and decision.template_request is not None:
        agent_input.context["template_request"] = decision.template_request
        return agent.run(agent_input), "template"
    return agent.run(agent_input), "fixed"


def _asks_all_time(state: WorkflowState) -> bool:
    """The user's own words ask for the whole history and nothing limits the time.

    The plan and the conversation may carry a period the question leaves out.
    """
    plan = state.get("plan") or {}
    return (
        asks_all_time(state["question"])
        and not limits_time(plan.get("resolved_question") or "")
        and not (plan.get("evaluation_scope") or {}).get("period")
        and not remembers_a_period(state)
    )


def _query_step(state: WorkflowState, tools: Toolset) -> NodeStep:
    """
    Data 节点：执行 SQL 查询。

    “使用 resolved_question，否则回退原始问题”。和 state["user_id"]，
    DataAgent 根据 question 生成候选 SQL，随后自行校验并执行。
    写 state["data_result"]。
    """

    data_source = state.get("business_data_source")
    snapshot_data = state.get("schema_catalog")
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
    if _asks_all_time(state):
        data_context["all_time"] = True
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
    mode: DispatchMode = (
        dispatch_mode(state.get("company_id")) if runtime is not None else "off"
    )
    # Repair rounds stay on the fixed path; the first pass is always dispatched.
    decision = (
        select_dispatch(
            DispatchContext.build(
                "data",
                question=question,
                plan=state.get("plan"),
                catalog=catalog,
            )
        )
        if state.get("routing_feedback") is None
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
            result, executed = _run_layer(
                decision,
                mode,
                tools=tools,
                data_source=data_source,
                catalog=catalog,
                agent_input=agent_input,
            )
        if decision is not None:
            record = decision.to_record(mode, executed)
            if executed == "fixed" and result.error_code == "sql_semantic_unsupported":
                # A single pass could not express it: evidence the rules misrouted.
                record["suspected_misroute"] = True
            # The default fixed path is implied; record only a rule hit or a misroute.
            if decision.rule != "default_fixed" or "suspected_misroute" in record:
                result.attempts = {**(result.attempts or {}), "dispatch": record}
    # Stored with the checkpoint only: attempts reach the evidence review prompt.
    rejections = (result.attempts or {}).pop("rejections", None)
    checkpoint_patch: dict[str, Any] = {"stage": "querying_data"}
    if rejections:
        checkpoint_patch["sql_rejections"] = rejections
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
            checkpoint_patch=checkpoint_patch,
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
        update = _no_records_update(
            {
                "error": result.error or "没有匹配的经营记录。",
                "attempts": result.attempts,
                "candidate": result.evidence[0] if result.evidence else None,
            },
            checkpoint_patch,
        )
        return NodeStep(
            next_node=(
                "knowledge_node"
                if (state.get("plan") or {}).get("route") == "hybrid"
                else "reviewer_node"
            ),
            update=update,
        )
    if _can_fall_back_to_documents(state, result.error_code):
        fallback_plan = {**(state.get("plan") or {}), "route": "knowledge_only"}
        update = {
            "plan": fallback_plan,
            "data_result": {"status": "not_run"},
            "data_outcome": None,
            "scope_fingerprint": build_scope_fingerprint(state, fallback_plan),
            "data_fallback": {"from_error_code": result.error_code},
        }
        return NodeStep(next_node="knowledge_node", update=update)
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
                checkpoint_patch=checkpoint_patch,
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
    # The router owns which data failures are retried (audit 3).
    retryable = error_code in RETRYABLE_DATA_CODES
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
            status="retryable_error" if retryable else stop_status(error_code),
            output=data_result,
            error_code=error_code,
            retry_hint="retry" if retryable else "stop",
            checkpoint_patch=checkpoint_patch,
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


def _data_node(state: WorkflowState) -> NodeStep:
    tools = build_toolset("data", state)
    watermark = task_watermark(state, tools)  # W3-8: before the data is read
    step = _query_step(state, tools)
    if watermark is not None:
        update = step.update  # the name test_w13c_state_registry looks for
        update["data_watermark"] = watermark
    return step


data_node = run_node("data_node", "querying_data", _data_node)
