"""P2a-2: cross-source action-observation loop workflow node."""

from __future__ import annotations

import logging
from typing import Any

from app.db.session import SessionLocal, set_tenant_scope
from app.modules.analysis.action_loop import (
    ActionLoopAgent,
    build_knowledge_result_from_evidences,
    only_empty_results,
)
from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
from app.modules.analysis.metrics.facts import (
    build_confirmed_facts,
    build_data_evidence,
)
from app.modules.analysis.tool_protocol import Toolset
from app.modules.documents.models import Documents
from app.modules.runtime.model_governance import (
    ACTION_LOOP_NODE_NAME,
    model_node_scope,
)
from app.modules.workflow.orchestration.node_outcome import NodeOutcome
from app.modules.workflow.orchestration.node_runner import NodeStep, run_node
from app.modules.workflow.orchestration.nodes._common import _no_records_update
from app.modules.workflow.orchestration.nodes.planning_context import (
    planning_context,
)
from app.modules.workflow.orchestration.router import build_scope_fingerprint
from app.modules.workflow.orchestration.state import WorkflowState
from app.modules.workflow.orchestration.toolsets import build_toolset
from app.modules.workflow.orchestration.watermark import task_watermark
from celery.exceptions import SoftTimeLimitExceeded

logger = logging.getLogger(__name__)


def _frozen_document_titles(state: WorkflowState) -> list[dict[str, Any]]:
    """Load titles/validity of ONLY the task's frozen document_ids for this company."""
    document_ids = state.get("document_ids")
    company_id = state.get("company_id")
    if not document_ids or not isinstance(company_id, int):
        return []
    db = SessionLocal()
    try:
        set_tenant_scope(db, company_id)
        rows = (
            db.query(Documents)
            .filter(
                Documents.company_id == company_id,
                Documents.id.in_(sorted(set(document_ids))),
                # N-4: retired since the task was queued, or not searchable yet.
                Documents.retired_at.is_(None),
                Documents.status == "completed",
            )
            .order_by(Documents.id)
            .all()
        )
        return [
            {
                "document_id": doc.id,
                "name": doc.name,
                "effective_from": str(doc.effective_from)
                if doc.effective_from is not None
                else None,
                "effective_to": str(doc.effective_to)
                if doc.effective_to is not None
                else None,
            }
            for doc in rows
        ]
    except SoftTimeLimitExceeded:
        raise  # the task is out of time, not this step
    except Exception:
        logger.warning(
            "Could not load frozen document titles for action loop", exc_info=True
        )
        return []
    finally:
        db.close()


def _loop_step(state: WorkflowState, tools: Toolset) -> NodeStep:
    """Run the cross-source action-observation loop when enabled for this company."""
    if state.get("tool_runtime") is None:
        return NodeStep(
            next_node="planner_node",
            update={
                "planner_result": {
                    "status": "fallback_to_static",
                    "attempts": {"fallback_reason": "tool_runtime_missing"},
                }
            },
        )

    snapshot_data = state.get("schema_catalog")
    data_source = state.get("business_data_source")
    catalog = (
        SnapshotCatalog.from_snapshot(snapshot_data)
        if data_source is not None and isinstance(snapshot_data, dict)
        else None
    )
    agent = ActionLoopAgent(tools=tools, snapshot_catalog=catalog)
    memory = planning_context(state)
    with model_node_scope(ACTION_LOOP_NODE_NAME):
        outcome = agent.run(
            question=state["question"],
            user_id=state["user_id"],
            company_id=state.get("company_id"),
            document_ids=state.get("document_ids"),
            document_titles=_frozen_document_titles(state),
            conversation_context=memory.conversation_context,
            history_summary=memory.history_summary,
            planner_memory=memory.planner_memory,
            core_memory=memory.core_memory,
            suspected_data=state.get("suspected_data") or [],
            semantic_review_enabled=bool(state.get("semantic_review_enabled", True)),
            cancel_check=state.get("cancel_check"),
        )

    if outcome.kind == "fallback_to_static":
        return NodeStep(
            next_node="planner_node",
            update={
                "planner_result": {
                    "status": "fallback_to_static",
                    "attempts": {
                        "action_loop": outcome.telemetry,
                        "fallback_reason": outcome.loop_stop_reason,
                    },
                }
            },
        )

    if outcome.kind == "direct" and outcome.plan is not None:
        return NodeStep(
            next_node="planner_terminal_node",
            update={
                "plan": outcome.plan,
                "scope_fingerprint": build_scope_fingerprint(state, outcome.plan),
                "planner_result": {
                    "status": "ready",
                    "attempts": {"action_loop": outcome.telemetry},
                },
                "planner_outcome": NodeOutcome(
                    status="succeeded",
                    output={"plan": outcome.plan},
                    checkpoint_patch={"stage": "planning"},
                ).model_dump(),
            },
        )

    if outcome.kind == "analysis" and outcome.plan is not None:
        update: dict[str, Any] = {
            "plan": outcome.plan,
            "scope_fingerprint": build_scope_fingerprint(state, outcome.plan),
            "planner_result": {
                "status": "ready",
                "attempts": {"action_loop": outcome.telemetry},
            },
            "planner_outcome": NodeOutcome(
                status="succeeded",
                output={"plan": outcome.plan},
                checkpoint_patch={"stage": "planning"},
            ).model_dump(),
        }
        # With documents the result stays "ready": its SQL marks suspected data for
        # human review and is what the evidence review reads.
        if not outcome.knowledge_evidences and only_empty_results(
            outcome.data_evidences
        ):
            first, *others = outcome.data_evidences
            update |= _no_records_update(
                {
                    "error": first["result_assessment"]["reason"],
                    "attempts": {"action_loop": outcome.telemetry},
                    "candidate": first,
                    # Their SQL marks suspected data for review too (#361).
                    **({"other_candidates": others} if others else {}),
                },
                {"stage": "querying_data"},
            )
        elif outcome.data_evidences:
            data_result = {
                "status": "ready",
                "evidence": outcome.data_evidences,
                "attempts": {"action_loop": outcome.telemetry},
            }
            update["data_result"] = data_result
            update["confirmed_facts"] = [
                fact.model_dump()
                for fact in build_confirmed_facts(build_data_evidence(data_result))
            ]
            update["data_outcome"] = NodeOutcome(
                status="succeeded",
                output=data_result,
                checkpoint_patch={"stage": "querying_data"},
            ).model_dump()
        if outcome.knowledge_evidences:
            knowledge_result = build_knowledge_result_from_evidences(
                question=outcome.plan.get("resolved_question") or state["question"],
                user_id=state["user_id"],
                company_id=state.get("company_id"),
                evidences=outcome.knowledge_evidences,
                answer=outcome.knowledge_answer,
                telemetry=outcome.telemetry,
            )
            update["knowledge_result"] = knowledge_result
            update["knowledge_outcome"] = NodeOutcome(
                status="succeeded",
                output=knowledge_result,
                checkpoint_patch={"stage": "retrieving_knowledge"},
            ).model_dump()
        return NodeStep(next_node="reviewer_node", update=update)

    return NodeStep(
        next_node=None,
        update={
            "plan": None,
            "loop_stop_reason": outcome.loop_stop_reason,
            "planner_result": {
                "status": outcome.terminal_outcome or "failed",
                "attempts": {"action_loop": outcome.telemetry},
            },
            "terminal_result": {
                "outcome": outcome.terminal_outcome or "failed",
                "stage": "action_loop",
                "reason": outcome.loop_stop_reason,
                "error_code": outcome.error_code or outcome.loop_stop_reason,
            },
            "final_answer": outcome.terminal_message
            or "本次分析未能获取足够证据，请稍后重试。",
        },
    )


def _action_loop_node(state: WorkflowState) -> NodeStep:
    tools = build_toolset("action_loop", state)
    watermark = task_watermark(state, tools)  # W3-8: before the data is read
    step = _loop_step(state, tools)
    if watermark is not None:
        update = step.update  # the name test_w13c_state_registry looks for
        update["data_watermark"] = watermark
    return step


action_loop_node = run_node("action_loop_node", "planning", _action_loop_node)
