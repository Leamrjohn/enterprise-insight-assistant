"""Deterministic, bounded routing policy for one analysis workflow invocation."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any, Literal

from app.core.config.snapshot import runtime_settings
from app.modules.workflow.orchestration.node_outcome import NodeOutcome

RoutingAction = Literal[
    "stop", "retry_data", "retry_knowledge", "retry_reviewer", "replan"
]

MAX_EXTERNAL_RETRIES = 2
RETRYABLE_DATA_CODES = frozenset(
    {
        "business_db_execution_failed",
        "sql_generation_retryable_error",
        "sql_generation_invalid_output",
        "data_attempt_budget_exhausted",
    }
)
RETRYABLE_KNOWLEDGE_CODES = frozenset({"knowledge_retrieval_failed"})
SECURITY_VALIDATION_FAILURES = frozenset({"citations_valid"})


def _outcome_from_state(state: Mapping[str, Any], name: str) -> NodeOutcome | None:
    """Read the durable node contract, tolerating pre-contract workflow state."""
    raw = state.get(f"{name}_outcome")
    if not isinstance(raw, dict):
        return None
    return NodeOutcome.model_validate(raw)


def build_scope_fingerprint(state: Mapping[str, Any], plan: dict | None = None) -> str:
    """Bind reusable artifacts to the user, company, question, plan and documents."""
    source = state.get("business_data_source")
    payload = {
        "user_id": state.get("user_id"),
        "company_id": state.get("company_id"),
        "document_ids": sorted(state.get("document_ids") or []),
        "question": (plan or state.get("plan") or {}).get("resolved_question")
        or state.get("question"),
        "route": (plan or state.get("plan") or {}).get("route"),
        "data_source_id": getattr(source, "id", None),
        "schema_snapshot": state.get("schema_catalog"),
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def failure_fingerprint(
    state: Mapping[str, Any], action: RoutingAction, reason: str
) -> str:
    """Decision 23: how this round failed and on what, to spot a repeat of it.

    When in doubt two failures count as different: that costs one more bounded
    round, while calling them the same could give up a task that was improving.
    """
    results = {
        "data": state.get("data_result") or {},
        "knowledge": state.get("knowledge_result") or {},
        "reviewer": state.get("reviewer_outcome") or {},
    }
    # Only the side the reason names: the other one may vary between rounds.
    named = [side for side in results if side in reason] or list(results)
    data = results["data"]
    candidate = data.get("candidate") or {}
    validation = (state.get("review_result") or {}).get("answer_validation") or {}
    # A data retry replays its SQL, so only a new plan can have changed it.
    sql = (
        [
            " ".join(item["sql"].split())
            for item in [candidate, *(data.get("evidence") or [])]
            if isinstance(item.get("sql"), str)
        ]
        if action == "replan"
        else []
    )
    payload = {
        "action": action,
        "reason": reason,
        "error_codes": {side: results[side].get("error_code") for side in named},
        "validation": [
            # Some reviews record no checks at all: the same as nothing wrong.
            validation.get("schema_errors") or [],
            validation.get("number_errors") or [],
        ],
        "sql": sql,
        # Code works this list out; the one a semantic review gives is model text.
        "missing": (
            candidate.get("missing_requirements")
            if data.get("error_code") == "query_contract_incomplete"
            else None
        ),
        # The same SQL failing the same way is no progress, however the new plan
        # words the question.
        "scope": None if sql else build_scope_fingerprint(state),
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _validation_action(review_result: dict) -> RoutingAction | None:
    validation = review_result.get("answer_validation")
    if not isinstance(validation, dict):
        return None
    invalid_fields = {
        name
        for name in ("schema_valid", "numbers_valid", "citations_valid")
        if validation.get(name) is False
    }
    if not invalid_fields:
        return None
    if invalid_fields & SECURITY_VALIDATION_FAILURES:
        return "stop"
    return "replan"


def _stops_hybrid_document_question(state: Mapping[str, Any]) -> bool:
    if not runtime_settings().data_dead_end_document_fallback_enabled:
        return False
    plan = state.get("plan") or {}
    intent = plan.get("intent")
    report = (state.get("review_result") or {}).get("report") or {}
    return (
        plan.get("route") == "hybrid"
        and isinstance(intent, dict)
        and intent.get("kind") == "document_question"
        and (state.get("knowledge_result") or {}).get("status") == "ready"
        # The review may have dropped the documents: then nothing is worth keeping.
        and bool(report.get("document_findings"))
    )


def choose_next_action(state: Mapping[str, Any]) -> tuple[RoutingAction, str]:
    """Return a policy decision without asking an LLM or inspecting answer prose."""
    review_result = state.get("review_result") or {}
    validation_action = _validation_action(review_result)
    if validation_action is not None:
        return validation_action, "validation_failure"

    data_outcome = _outcome_from_state(state, "data")
    knowledge_outcome = _outcome_from_state(state, "knowledge")
    reviewer_outcome = _outcome_from_state(state, "reviewer")
    outcomes = (
        ("data", data_outcome),
        ("knowledge", knowledge_outcome),
        ("reviewer", reviewer_outcome),
    )
    # 提前-1: empty data must not hide a retry the other side can still make.
    retry_pending = any(
        outcome is not None
        and outcome.status == "retryable_error"
        and outcome.retry_hint == "retry"
        for _name, outcome in outcomes
    )
    for name, outcome in outcomes:
        if outcome is None:
            continue
        if outcome.status == "cancelled":
            return "stop", "cancelled"
        if outcome.status == "denied":
            return "stop", f"{name}_denied"
        if outcome.status == "failed":
            return "stop", f"{name}_failed"
        if outcome.status == "no_matching_records":
            # Empty business data is a valid fact, not a transport or SQL error.
            if not retry_pending:
                return "stop", "no_matching_records"
            continue
        if outcome.status == "repairable_error":
            if name == "data" and _stops_hybrid_document_question(state):
                if retry_pending or any(
                    other is not None
                    and other.status in {"cancelled", "denied", "failed"}
                    for _other_name, other in outcomes
                ):
                    continue
                return "stop", "data_insufficient"
            return (
                ("replan", f"{name}_repairable_error")
                if name == "data"
                else ("retry_knowledge", "knowledge_repairable_error")
                if name == "knowledge"
                else ("replan", "reviewer_repairable_error")
            )
        if outcome.status == "retryable_error" and outcome.retry_hint == "retry":
            return (
                ("retry_data", "retryable_data_failure")
                if name == "data"
                else ("retry_knowledge", "retryable_knowledge_failure")
                if name == "knowledge"
                else ("retry_reviewer", "retryable_reviewer_failure")
            )

    data_result = state.get("data_result") or {}
    knowledge_result = state.get("knowledge_result") or {}
    data_status = data_result.get("status")
    knowledge_status = knowledge_result.get("status")
    data_code = data_result.get("error_code")
    knowledge_code = knowledge_result.get("error_code")

    if (
        (state.get("plan") or {}).get("route") == "knowledge_only"
        and knowledge_status == "ready"
        and data_status in {None, "not_run"}
    ):
        return "stop", "evidence_complete"

    if (
        knowledge_status == "insufficient_evidence"
        and (state.get("plan") or {}).get("route") == "knowledge_only"
    ):
        return "stop", "knowledge_insufficient"

    # Legacy state from before NodeOutcome preserves its previous one-time repair.
    if data_code == "no_matching_records" and not state.get("empty_result_replanned"):
        return "replan", "empty_result_scope_check"

    # W2-1, #271: evidence that cannot answer is unanswered, not a broken task.
    if (state.get("plan") or {}).get(
        "route"
    ) == "data_only" and data_status == "insufficient_evidence":
        return "stop", "data_insufficient"

    if data_status == "ready" and knowledge_status in {
        "ready",
        "insufficient_evidence",
        None,
    }:
        if (
            knowledge_status == "ready"
            or (state.get("plan") or {}).get("route") == "data_only"
        ):
            return "stop", "evidence_complete"
        return "stop", "knowledge_insufficient"
    if knowledge_status == "ready" and data_status == "insufficient_evidence":
        return "stop", "data_insufficient"
    if (
        data_status == "insufficient_evidence"
        and knowledge_status == "insufficient_evidence"
    ):
        return "stop", "evidence_exhausted"

    if data_status == "failed" and data_code in RETRYABLE_DATA_CODES:
        if knowledge_status == "ready":
            return "retry_data", "retryable_data_failure"
        if knowledge_status == "insufficient_evidence":
            return "stop", "knowledge_insufficient"
        if knowledge_status == "failed" and knowledge_code in RETRYABLE_KNOWLEDGE_CODES:
            return "replan", "both_sources_retryable"
    if knowledge_status == "failed" and knowledge_code in RETRYABLE_KNOWLEDGE_CODES:
        if data_status == "ready":
            return "retry_knowledge", "retryable_knowledge_failure"
        if data_status == "insufficient_evidence":
            return "stop", "data_insufficient"

    return "stop", "non_retryable_or_unknown_failure"


def build_feedback(
    state: Mapping[str, Any], action: RoutingAction, reason: str
) -> dict | None:
    if action == "stop":
        return None
    data_result = state.get("data_result") or {}
    knowledge_result = state.get("knowledge_result") or {}
    review_result = state.get("review_result") or {}
    validation = review_result.get("answer_validation") or {}
    if action == "retry_data":
        candidate = data_result.get("candidate") or {}
        previous_sql = candidate.get("sql")
        return {
            "target": "data",
            "mode": (
                "replay_validated_sql"
                if isinstance(previous_sql, str)
                else "retry_generation"
            ),
            "error_code": data_result.get("error_code"),
            "previous_sql": previous_sql,
            "purpose": candidate.get("purpose"),
            "query_contract": candidate.get("query_contract"),
            "reason": reason,
            "suggestion": (
                "重放已通过受控 SQL 校验的语句，不改变查询口径。"
                if isinstance(previous_sql, str)
                else "上次 SQL 生成未完成；保留原问题和计划后重新生成受控 SQL。"
            ),
        }
    if action == "retry_knowledge":
        return {
            "target": "knowledge",
            "mode": "retry_same_scope",
            "error_code": knowledge_result.get("error_code"),
            "reason": reason,
            "suggestion": "保持问题、公司和文档范围不变，重试文档检索与引用生成。",
        }
    if action == "retry_reviewer":
        return {
            "target": "reviewer",
            "mode": "retry_same_evidence",
            "reason": reason,
            "suggestion": "保持已确认的数据与文档证据不变，重试报告合成。",
        }
    return {
        "target": "planner",
        "reason": reason,
        "data_available": data_result.get("status") == "ready",
        "knowledge_available": knowledge_result.get("status") == "ready",
        "validation_failures": {
            key: value
            for key, value in validation.items()
            if key.endswith("_valid") and value is False
        },
        "suggestion": (
            "检查上轮的范围别名、指标口径或证据相关性；可改为 data_only、"
            "needs_clarification，或明确证据不足。"
        ),
    }
