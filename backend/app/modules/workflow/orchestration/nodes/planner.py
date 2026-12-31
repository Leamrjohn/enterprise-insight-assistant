"""Planner 节点组：规划、语义复核、终止和规划失败。"""

import re

from app.core.config.snapshot import runtime_settings
from app.core.exceptions import (
    PermanentModelError,
    RetryableModelError,
    StructuredOutputError,
)
from app.modules.analysis.agent_protocol import Agent, AgentInput, AgentOutput
from app.modules.analysis.catalog.entity_values import resolve_entity_values
from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
from app.modules.analysis.planner.assumptions import (
    assumed_quarter,
    may_assume_time,
    planner_feedback,
    time_assumption,
    time_blocker,
    with_assumed_period,
)
from app.modules.analysis.planner.capability import (
    NO_SOURCES,
    asks_what_it_can_do,
    capability_cards,
    what_i_can_do,
)
from app.modules.analysis.planner.clarification import (
    GIVEN_FEEDBACK,
    given_slots,
    nothing_is_missing,
    stated_periods,
)
from app.modules.analysis.planner.direct_reply import (
    FIGURE_FEEDBACK,
    NOT_LOOKED_UP,
    PLAIN_REPLIES,
    states_a_finding,
)
from app.modules.analysis.planner.facts import CAUSAL_WORDS
from app.modules.analysis.planner.period import restore_half_year
from app.modules.analysis.planner.planner_agent import PlannerAgent
from app.modules.analysis.planner.planner_decision import (
    PlannerDecision,
    contains_raw_sql_request,
    enforce_explicit_document_evidence_contract,
    raw_sql_refusal_decision,
)
from app.modules.analysis.planner.planning import (
    CONTEXT_TOO_LONG_TEXT,
    ground_plan_entities,
)
from app.modules.analysis.planner.tool_agent import ToolCallingPlannerAgent
from app.modules.knowledge.rag.validity import business_today
from app.modules.reporting.semantic_review_service import SemanticReviewService
from app.modules.runtime.context.engine import ContextBudgetExceeded
from app.modules.runtime.model_governance import (
    ModelBudgetExceeded,
    extra_calls_fit,
    model_node_scope,
)
from app.modules.workflow.orchestration.node_outcome import NodeOutcome
from app.modules.workflow.orchestration.node_runner import NodeStep, run_node
from app.modules.workflow.orchestration.nodes._common import (
    _next_after_plan,
    model_tools_enabled,
)
from app.modules.workflow.orchestration.nodes.planning_context import (
    planning_context,
)
from app.modules.workflow.orchestration.router import (
    build_scope_fingerprint,
)
from app.modules.workflow.orchestration.state import WorkflowState
from app.modules.workflow.orchestration.toolsets import build_toolset

_CLARIFICATION_SLOT_LABELS = {
    "metric": "需要查询的经营指标",
    "time_range": "时间范围",
    "comparison_period": "对比时间范围",
    "region": "区域",
    "customer": "客户",
    "product": "产品",
    "object": "分析对象",
}
# Table and column names such as invoices.status or due_date never reach users.
_INTERNAL_NAME = re.compile(r"[A-Za-z]+_[A-Za-z_]+|[A-Za-z_]+\.[A-Za-z_]+")


def _with_depth(question: str, plan: dict) -> dict:
    """Issue #290: the prompt never mentions analysis_depth, so code derives it.

    Run once, on the plan that will be followed: a review may change the intent.
    Both signs are needed: the model also calls "数字 + 文档" questions a cause, and
    the words also appear in questions about what a document says.
    """
    asked = f"{question}\n{plan.get('resolved_question') or ''}"
    if (
        runtime_settings().diagnostic_depth_enabled
        and plan.get("action") == "analyze"
        and (plan.get("intent") or {}).get("kind") == "business_cause"
        and any(word in asked for word in (*CAUSAL_WORDS, "诊断"))
    ):
        return {**plan, "analysis_depth": "diagnostic"}
    return plan


def _with_today(conversation_context: dict | None) -> dict | None:
    """W3-5: relative periods can only be worked out from today's date."""
    if not runtime_settings().plan_period_enabled:
        return conversation_context
    return {**(conversation_context or {}), "business_today": str(business_today())}


def _keep_assumed_period(
    plan: dict, assumptions: list[dict]
) -> tuple[dict, list[dict]]:
    """W3-5: what the report says was assumed is what the plan analyses."""
    if (
        assumptions
        and plan.get("action") == "analyze"
        and runtime_settings().plan_period_enabled
    ):
        plan = with_assumed_period(plan, assumptions[0], business_today())
        if plan["action"] != "analyze":
            return plan, []
    return plan, assumptions


def _render_clarification(plan: dict) -> str:
    """Show the specific question when there is one; missing slots are the fallback."""
    question = plan.get("clarification_question")
    if question and not _INTERNAL_NAME.search(question):
        return question
    clarification = plan.get("clarification")
    if not isinstance(clarification, dict):
        return "请补充需要分析的指标、时间、区域或对象。"
    slots = clarification.get("missing_slots")
    if not isinstance(slots, list) or not slots:
        return "请补充需要分析的指标、时间、区域或对象。"
    labels = [_CLARIFICATION_SLOT_LABELS.get(slot, str(slot)) for slot in slots[:3]]
    examples = clarification.get("examples")
    example_text = ""
    if isinstance(examples, list) and examples:
        example_text = "，例如：" + "；".join(str(item) for item in examples[:3])
    return "请补充" + "、".join(labels) + example_text + "。"


def _unclear_part(state: WorkflowState, part: dict) -> dict:
    """#305: what the user is told about the part the plan leaves out.

    Code writes it all.  The answer quotes the part only in the asker's own words;
    the report, which colleagues may read, never does.
    """
    labels = "、".join(_CLARIFICATION_SLOT_LABELS[s] for s in part["missing_slots"])
    quoted = part["point"] in state["question"]
    named = f"“{part['point']}”这一部分" if quoted else "问题里还有一部分"
    return {
        **part,
        "message": f"问题里还有一部分没写清{labels}，这次没有回答。",
        "next_step": f"请补充{labels}后再问这一部分。",
        "ask": f"另外，{named}没写清{labels}，这次没有回答。请补充{labels}。",
    }


def _time_assumption(
    state: WorkflowState, plan: dict | None
) -> tuple[dict | None, str | None]:
    """T9c: the period to assume instead of asking back, or None to keep asking
    (提前-2: with the reason when an empty table is why)."""
    if state.get("routing_feedback") is not None or state.get("tool_runtime") is None:
        return None, None
    if not may_assume_time(state["question"], plan, business_today()):
        return None, None
    if runtime_settings().clarification_check_enabled and stated_periods(
        state["question"]
    ):
        return None, None  # #305: written out, so there is nothing to assume
    reply = build_toolset("data", state).call("data_freshness", {})
    if not reply.success:
        return None, None
    return time_assumption(reply.data), time_blocker(reply.data)


def _snapshot_catalog(state: WorkflowState) -> SnapshotCatalog | None:
    catalog_data = state.get("schema_catalog")
    return (
        SnapshotCatalog.from_snapshot(catalog_data)
        if isinstance(catalog_data, dict)
        else None
    )


def _data_catalog(state: WorkflowState) -> SnapshotCatalog | None:
    return _snapshot_catalog(state) if state.get("business_data_source") else None


def _given(state: WorkflowState) -> set[str]:
    """#305: what the question already states; empty with the switch off."""
    if not runtime_settings().clarification_check_enabled:
        return set()
    return given_slots(state["question"], _data_catalog(state))


def _missing_slots(plan: dict | None) -> list[str]:
    """What a plan that asks the user back asks for."""
    if not plan or plan.get("action") != "needs_clarification":
        return []
    return (plan.get("clarification") or {}).get("missing_slots") or []


def _capabilities(state: WorkflowState) -> list[dict]:
    """W3-1: cards of the sources this task froze; [] with the switch off."""
    if not runtime_settings().planner_points_enabled:
        return []
    return capability_cards(
        state["question"],
        catalog=_data_catalog(state),
        document_ids=state.get("document_ids"),
    )


def _what_i_can_do(state: WorkflowState) -> str:
    return what_i_can_do(
        state["question"],
        catalog=_data_catalog(state),
        document_ids=state.get("document_ids"),
    )


def asks_capabilities(state: WorkflowState) -> bool:
    """#305: a question code answers from what the task froze."""
    return runtime_settings().direct_reply_check_enabled and asks_what_it_can_do(
        state["question"]
    )


def _plan_again(
    state: WorkflowState,
    agent: Agent,
    context: dict,
    first: AgentOutput,
    feedback: dict,
    kept_as: str,
) -> AgentOutput:
    """``first``, or a second pass told ``feedback`` when it fits and succeeds."""
    # One plan and one repair; tokens as TOKENS_PER_CALL in model_governance.
    if not extra_calls_fit({"planner": 2}, 5_600):
        return first
    try:
        second = agent.run(
            AgentInput(
                question=state["question"],
                user_id=state["user_id"],
                context={**context, "feedback": feedback},
            )
        )
    except ModelBudgetExceeded:
        return first
    if not second.success:
        return first
    second.attempts = {**(second.attempts or {}), kept_as: first.attempts}
    return second


def _replan_answered_question(
    state: WorkflowState, agent: Agent, context: dict, first: AgentOutput
) -> AgentOutput:
    """#305: plan once more when the user is asked only for what they wrote."""
    missing = _missing_slots(first.plan) if first.success else []
    if (
        not missing
        or "feedback" in context
        or not runtime_settings().clarification_check_enabled
        or not nothing_is_missing(state["question"], missing, _data_catalog(state))
    ):
        return first
    second = _plan_again(
        state, agent, context, first, GIVEN_FEEDBACK, "before_clarification_check"
    )
    # Asking again, or anything but an analysis, leaves the first question.
    return second if (second.plan or {}).get("action") == "analyze" else first


def _replan_figure_reply(
    state: WorkflowState, agent: Agent, context: dict, first: AgentOutput
) -> AgentOutput:
    """W3-4: plan once more when a direct reply states a finding nobody looked up.

    Keeps ``first`` when there is no budget or the second pass fails;
    planner_terminal_node still replaces its reply then.
    """
    plan = (first.plan if first.success else None) or {}
    if (
        plan.get("action") != "direct_response"
        or "feedback" in context
        or not runtime_settings().direct_reply_check_enabled
        or not states_a_finding(plan.get("response_message"), state["question"])
    ):
        return first
    return _plan_again(
        state, agent, context, first, FIGURE_FEEDBACK, "before_figure_check"
    )


def _planner_node(state: WorkflowState) -> NodeStep:
    """
    Planner 节点：分析问题，输出计划。

    读 state["question"] 和 state["user_id"]，
    写 state["plan"]。
    """
    # T11e: with model tools on, the planner's model may look things up first.
    use_tools = state.get("tool_runtime") is not None and model_tools_enabled(
        state.get("company_id")
    )
    agent = (
        ToolCallingPlannerAgent(tools=build_toolset("planner", state))
        if use_tools
        else PlannerAgent()
    )
    # shortcut: the tool route plans without cards, its submit_plan has no points;
    # add both when that route leaves its allowlist.
    capabilities = [] if use_tools else _capabilities(state)
    grounding = resolve_entity_values(_data_catalog(state), state["question"])
    memory = planning_context(state)
    context = {
        "conversation_context": _with_today(memory.conversation_context),
        **({"entity_grounding": grounding} if not grounding.is_empty else {}),
        **(
            {"history_summary": memory.history_summary}
            if memory.history_summary
            else {}
        ),
        **({"planner_memory": memory.planner_memory} if memory.planner_memory else {}),
        **({"core_memory": memory.core_memory} if memory.core_memory else {}),
        **({"capabilities": capabilities} if capabilities else {}),
        **(
            {"attachment_context": state["attachment_context"]}
            if state.get("attachment_context")
            else {}
        ),
        **(
            {"feedback": state["routing_feedback"]}
            if state.get("routing_feedback") is not None
            else {}
        ),
        **(
            {"retry_context": state["retry_context"]}
            if state.get("retry_context") is not None
            else {}
        ),
    }
    with model_node_scope("planner"):
        result = agent.run(
            AgentInput(
                question=state["question"], user_id=state["user_id"], context=context
            )
        )
        result = _replan_answered_question(state, agent, context, result)
        assumption, blocker = (
            _time_assumption(state, result.plan) if result.success else (None, None)
        )
        if assumption is None and blocker and result.plan:
            result.plan = {**result.plan, "clarification_question": blocker}
        if assumption is not None:
            retried = agent.run(
                AgentInput(
                    question=state["question"],
                    user_id=state["user_id"],
                    context={**context, "feedback": planner_feedback(assumption)},
                )
            )
            # Keep the assumption only when the second pass plans an analysis.
            if retried.success and (retried.plan or {}).get("action") == "analyze":
                result = retried
            else:
                assumption = None
        result = _replan_figure_reply(state, agent, context, result)
    if result.success and result.plan:
        carried = (state.get("routing_feedback") or {}).get("time_assumption")
        if carried and result.plan.get("action") == "analyze":
            assumption = assumed_quarter(carried["period"])
        assumptions = [assumption] if assumption is not None else []
        result.plan, assumptions = _keep_assumed_period(result.plan, assumptions)
        result.plan = restore_half_year(state["question"], result.plan)
        if not state.get("semantic_review_enabled"):
            result.plan = _with_depth(state["question"], result.plan)
        unclear = None
        if result.plan.get("action") == "analyze":
            if result.unclear:
                unclear = _unclear_part(state, result.unclear)
            elif state.get("routing_feedback") is not None:
                unclear = state.get("unclear")
        update = {
            "plan": result.plan,
            # Kept apart from the plan: semantic review may rebuild the plan.
            "assumptions": assumptions,
            # Apart from the plan too: it goes into later prompts.
            **({"points": result.points} if result.points else {}),
            **({"unclear": unclear} if unclear or state.get("unclear") else {}),
            "scope_fingerprint": build_scope_fingerprint(state, result.plan),
            "planner_result": {
                "status": "ready",
                "attempts": result.attempts,
            },
            "planner_outcome": NodeOutcome(
                status="succeeded",
                output={"plan": result.plan},
                checkpoint_patch={"stage": "planning"},
            ).model_dump(),
        }
        return NodeStep(
            next_node="planner_semantic_review_node",
            update=update,
        )
    failure = {
        "code": result.error_code or "planner_unknown_error",
        "message": result.error or "Planner 未能生成有效决策",
        "retryable": result.retryable,
    }
    if result.error_code == "planner_context_budget_exceeded":
        failure["answer"] = CONTEXT_TOO_LONG_TEXT
    update = {
        "plan": None,
        "planner_result": {
            "status": "failed",
            "attempts": result.attempts,
        },
        "planner_failure": failure,
        "planner_outcome": NodeOutcome(
            status="retryable_error" if result.retryable else "repairable_error",
            output={},
            error_code=result.error_code or "planner_unknown_error",
            retry_hint="retry" if result.retryable else "repair",
            checkpoint_patch={"stage": "planning"},
        ).model_dump(),
    }
    return NodeStep(
        next_node="planning_failure_node",
        update=update,
    )


def _planner_semantic_review_node(state: WorkflowState) -> NodeStep:
    """Let a second model pass check the Planner decision against the snapshot."""
    plan = state.get("plan")
    assert plan, "skip_if=_semantic_review_off keeps this node from running"
    catalog = _snapshot_catalog(state)
    memory = planning_context(state)
    unclear = state.get("unclear")
    service = SemanticReviewService()
    try:
        with model_node_scope("semantic_review"):
            reviewed_plan = service.review_plan(
                question=state["question"],
                proposed_plan=(
                    {
                        **plan,
                        "unclear_part": {
                            key: unclear[key] for key in ("point", "missing_slots")
                        },
                    }
                    if unclear
                    else plan
                ),
                catalog=catalog,
                # What the user said, never long-term memory: this is a check.
                conversation_context=_with_today(memory.conversation_context),
                history_summary=memory.history_summary,
                assumptions=state.get("assumptions"),
            )
            reviewed_plan = enforce_explicit_document_evidence_contract(
                state["question"], reviewed_plan
            )
            reviewed_plan = ground_plan_entities(
                state["question"],
                reviewed_plan,
                resolve_entity_values(_data_catalog(state), state["question"]),
            )
    except (
        PermanentModelError,
        RetryableModelError,
        StructuredOutputError,
        # C5: refused before any model call, so not worth retrying either.
        ContextBudgetExceeded,
    ) as error:
        retryable = isinstance(error, RetryableModelError)
        message = f"Planner 语义复核失败: {error}"
        # Decision 33 (W1-1): a technical failure, never a question back to the
        # user.  Clearing the old analyze plan is essential: the graph's
        # conditional edge otherwise would keep following it into Data.  A
        # retryable failure lets the next attempt resume this exact node.
        failure = {
            "code": "semantic_review_failed",
            "message": message,
            "retryable": retryable,
        }
        if isinstance(error, ContextBudgetExceeded):
            # Trying again cannot help; say what would.
            failure["answer"] = CONTEXT_TOO_LONG_TEXT
        return NodeStep(
            next_node="planning_failure_node",
            update={
                "plan": None,
                "planner_result": {
                    "status": "semantic_review_failed",
                    "attempts": {
                        **((state.get("planner_result") or {}).get("attempts") or {}),
                        "semantic_review_attempts": service.model_attempts,
                    },
                },
                "planner_failure": failure,
            },
        )
    if reviewed_plan.action == "analyze" and reviewed_plan.intent is None:
        # Our own output is incomplete: a failure, never a question to the user.
        message = "规划结果未说明需要哪些业务证据，未进入数据查询。"
        update = {
            "plan": None,
            "planner_failure": {
                "code": "planner_intent_contract_missing",
                "message": message,
                "retryable": False,
            },
            "planner_result": {
                "status": "intent_contract_missing",
                "attempts": {
                    **((state.get("planner_result") or {}).get("attempts") or {}),
                    "semantic_review_attempts": service.model_attempts,
                },
            },
        }
        return NodeStep(
            next_node="planning_failure_node",
            update=update,
        )
    assumed = state.get("assumptions") or []
    followed, kept = _keep_assumed_period(reviewed_plan.model_dump(), assumed)
    followed = restore_half_year(state["question"], followed)
    update = {
        **({"assumptions": []} if assumed and not kept else {}),
        **({"unclear": None} if unclear and followed["action"] != "analyze" else {}),
        "plan": _with_depth(state["question"], followed),
        # The points split the question as it was before the review changed it.
        **(
            {"points": None}
            if state.get("points")
            and reviewed_plan.resolved_question != plan.get("resolved_question")
            else {}
        ),
        "scope_fingerprint": build_scope_fingerprint(state, followed),
        "planner_result": {
            "status": "ready",
            "attempts": {
                **((state.get("planner_result") or {}).get("attempts") or {}),
                "semantic_review_attempts": service.model_attempts,
            },
        },
    }
    return NodeStep(
        next_node=_next_after_plan(update["plan"]),
        update=update,
    )


def _planner_terminal_node(state: WorkflowState) -> dict:
    """Return a deterministic terminal response for non-analysis Planner actions."""
    plan = state.get("plan") or {}
    if contains_raw_sql_request(state.get("question") or ""):
        plan = raw_sql_refusal_decision().model_dump()
        return {**_terminal(plan), "plan": plan}
    if asks_capabilities(state):
        plan = PlannerDecision(
            action="direct_response",
            route=None,
            reason="用户问能做什么，由系统按本次可用的来源回答。",
            clarification_question=None,
            response_message=_what_i_can_do(state) or NO_SOURCES,
            resolved_question=None,
        ).model_dump()
        return {**_terminal(plan), "plan": plan}
    asked = _without_given_slots(state, plan)
    if asked is not plan:
        return {**_terminal(asked), "plan": asked}
    if runtime_settings().direct_reply_check_enabled:
        return _checked_terminal(state, plan)
    return _terminal(plan)


def _without_given_slots(state: WorkflowState, plan: dict) -> dict:
    """#305: a question back that says which of its conditions are already there.

    The model's words stay: they may explain more than the slots do.
    """
    missing = _missing_slots(plan)
    given = _given(state) if missing else set()
    still = [slot for slot in missing if slot not in given]
    if not still or len(still) == len(missing):
        return plan
    labels = "、".join(_CLARIFICATION_SLOT_LABELS[s] for s in missing if s in given)
    return {
        **plan,
        "clarification": {**plan["clarification"], "missing_slots": still},
        "clarification_question": f"{_render_clarification(plan)}"
        f"（{labels}已在问题里写明，不用再补充。）",
    }


def _checked_terminal(state: WorkflowState, plan: dict) -> dict:
    """W3-4: every route ends here, so no finding without evidence gets past it."""
    action = plan.get("action")
    if action not in ("direct_response", "scope_exit", "refuse"):
        return _terminal(plan)
    finding = states_a_finding(plan.get("response_message"), state["question"])
    if action == "direct_response" and not finding:
        return _terminal(plan)
    help_text = _what_i_can_do(state)
    if action == "direct_response":
        plan = {
            **plan,
            "action": "needs_clarification",
            "response_message": None,
            "clarification_question": NOT_LOOKED_UP + help_text,
        }
        update = _terminal(plan)
        # Tells this apart from a question the model chose to ask.
        update["terminal_result"]["direct_reply_replaced"] = True
        return {**update, "plan": plan}
    if finding:
        plan = {**plan, "response_message": PLAIN_REPLIES[action]}
    update = _terminal(plan)
    if help_text:
        update["final_answer"] += f"\n\n{help_text}"
    return {**update, "plan": plan} if finding else update


def _terminal(plan: dict) -> dict:
    action = plan.get("action")
    terminal_result = {
        "outcome": action,
        "reason": plan.get("reason"),
    }

    if action == "needs_clarification":
        answer = _render_clarification(plan)
        clarification = plan.get("clarification") or {}
        missing_slots = clarification.get("missing_slots")
        if isinstance(missing_slots, list):
            terminal_result["missing_fields"] = [
                slot
                for slot in missing_slots
                if isinstance(slot, str) and slot in _CLARIFICATION_SLOT_LABELS
            ]
    else:
        answer = plan.get("response_message") or "当前问题无法进入分析流程。"

    return {
        "terminal_result": terminal_result,
        "final_answer": answer,
    }


def _planning_failure_node(state: WorkflowState) -> dict:
    """Stop safely when the Planner model call or JSON validation failed."""
    failure = state.get("planner_failure") or {}
    retryable = bool(failure.get("retryable"))
    answer = failure.get("answer") or "本次分析暂未完成，请稍后重试。"

    return {
        "terminal_result": {
            "outcome": "failed",
            "stage": "planning",
            "error_code": failure.get("code") or "planner_unknown_error",
            "retryable": retryable,
        },
        "final_answer": answer,
    }


planner_node = run_node("planner_node", "planning", _planner_node)


def _semantic_review_off(state: WorkflowState) -> bool:
    return not state.get("semantic_review_enabled") or not state.get("plan")


# The durable task stage remains "planning"; semantic review is a planning substep.
planner_semantic_review_node = run_node(
    "planner_semantic_review_node",
    "planning",
    _planner_semantic_review_node,
    skip_if=_semantic_review_off,
)
planner_terminal_node = run_node("planner_terminal_node", None, _planner_terminal_node)
planning_failure_node = run_node("planning_failure_node", None, _planning_failure_node)
