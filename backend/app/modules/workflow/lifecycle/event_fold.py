"""P2b-1: pure deterministic State = fold(events) for workflow recovery.

Privacy boundary (events.py:27): workflow_events stores ONLY metadata and
integrity references (checkpoint_id + state_patch_sha256 + allow-listed key
names), NEVER SQL, data rows, document excerpts, or prompts.  The append-only
workflow_checkpoints rows remain the payload store; workflow_events is the
authoritative ordered log that decides which patches apply and which retries
invalidate earlier state.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from app.modules.workflow.audit.events_models import WorkflowEvent
from app.modules.workflow.lifecycle.checkpoint import (
    CHECKPOINT_SCHEMA_VERSION,
    WorkflowCheckpoint,
)
from app.modules.workflow.lifecycle.recovery import (
    apply_recovery_decision,
    recovery_decision_for_node,
)

EVENT_SCHEMA_VERSION_V2 = "workflow-event/v2"
EVENT_TYPE_NODE_OBSERVATION = "node_observation"
EVENT_TYPE_RECOVERY_INVALIDATION = "recovery_invalidation"
EVENT_TYPE_FOLD_MISMATCH = "checkpoint_fold_mismatch"
FOLDABLE_EVENT_TYPES = (
    EVENT_TYPE_NODE_OBSERVATION,
    EVENT_TYPE_RECOVERY_INVALIDATION,
)

# Exact same allow-list as workflow/orchestration/graph.py:267-294.
# Frozen scope fields (company_id, document_ids, tool_runtime, etc.) can never
# be introduced or overwritten by event folding.
ALLOWED_RESUME_STATE_KEYS = frozenset(
    {
        "conversation_state",
        "state_extraction",
        "plan",
        "planner_result",
        "planner_failure",
        "planner_outcome",
        "semantic_review_outcome",
        "data_result",
        "confirmed_facts",
        "knowledge_result",
        "data_outcome",
        "knowledge_outcome",
        "review_result",
        "reviewer_outcome",
        "terminal_result",
        "final_answer",
        "error",
        "scope_fingerprint",
        "external_retry_count",
        "routing_action",
        "routing_feedback",
        "retry_context",
        "recovery_decision",
        "loop_stop_reason",
        "loop_history",
        "empty_result_replanned",
    }
)


@dataclass(frozen=True)
class OrderedWorkflowEvent:
    """One workflow event annotated with its attempt's total-order sort key."""

    event: WorkflowEvent
    attempt_started_at: datetime
    attempt_id: int

    @property
    def sort_key(self) -> tuple[datetime, int, int]:
        return (self.attempt_started_at, self.attempt_id, self.event.sequence)


@dataclass(frozen=True)
class FoldResult:
    """Deterministic outcome of folding a task's ordered v2 event stream."""

    has_v2_events: bool
    resume_next_node: str | None
    resume_state: dict[str, Any] | None
    last_event_id: int | None = None
    rejection_event_type: str | None = None
    rejection_reason: str | None = None
    mismatch_event_id: int | None = None
    mismatch_checkpoint_id: int | None = None


def canonical_state_patch_sha256(workflow_state: Mapping[str, Any]) -> str:
    """Deterministic SHA-256 of a JSON-safe workflow_state patch."""
    encoded = json.dumps(
        workflow_state,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def build_node_observation_details(
    *,
    checkpoint_id: int,
    sequence: int,
    completed_node: str,
    next_node: str | None,
    workflow_state: Mapping[str, Any],
    task_input_fingerprint: str,
) -> dict[str, Any]:
    """Metadata-only observation details referencing an append-only checkpoint."""
    return {
        "schema_version": EVENT_SCHEMA_VERSION_V2,
        "event_kind": "observation",
        "step_id": f"{completed_node}:{sequence}",
        "checkpoint_id": checkpoint_id,
        "state_patch_sha256": canonical_state_patch_sha256(workflow_state),
        "keys": sorted(str(key) for key in workflow_state.keys()),
        "completed_node": completed_node,
        "next_node": next_node,
        "task_input_fingerprint": task_input_fingerprint,
    }


def build_recovery_invalidation_details(
    *,
    failed_node: str,
    sequence: int,
    invalidated_state_keys: Sequence[str],
    recovery_mode: str,
    error_code: str,
    retry_number: int,
) -> dict[str, Any]:
    """Metadata-only action details recording which state keys a retry invalidates."""
    return {
        "schema_version": EVENT_SCHEMA_VERSION_V2,
        "event_kind": "action",
        "step_id": f"recovery:{failed_node}:{sequence}",
        "failed_node": failed_node,
        "invalidated_state_keys": list(invalidated_state_keys),
        "recovery_mode": recovery_mode,
        "error_code": error_code,
        "retry_number": retry_number,
    }


def _is_v2_foldable(event: WorkflowEvent) -> bool:
    details = event.details if isinstance(event.details, dict) else {}
    return (
        event.event_type in FOLDABLE_EVENT_TYPES
        and details.get("schema_version") == EVENT_SCHEMA_VERSION_V2
    )


def fold_workflow_events(
    ordered_events: Sequence[OrderedWorkflowEvent],
    checkpoints_by_id: Mapping[int, WorkflowCheckpoint],
    *,
    expected_fingerprint: str,
    current_retry_number: int | None = None,
) -> FoldResult:
    """Fold ordered v2 events across attempts into (resume_next_node, resume_state).

    Pure function (no DB IO).  Legacy v1 / audit events are ignored; tasks with
    no v2 events return ``has_v2_events=False`` so callers can fall back cleanly.
    Any integrity mismatch rejects unsafe replay instead of returning corrupt state.
    """
    v2_events = sorted(
        (entry for entry in ordered_events if _is_v2_foldable(entry.event)),
        key=lambda entry: entry.sort_key,
    )
    if not v2_events:
        return FoldResult(
            has_v2_events=False,
            resume_next_node=None,
            resume_state=None,
            last_event_id=None,
        )

    state: dict[str, Any] = {}
    resume_next_node: str | None = None
    last_event_id: int | None = None

    for entry in v2_events:
        event = entry.event
        details = event.details
        last_event_id = event.id

        if event.event_type == EVENT_TYPE_NODE_OBSERVATION:
            checkpoint_id = details.get("checkpoint_id")
            if not isinstance(checkpoint_id, int) or isinstance(checkpoint_id, bool):
                return FoldResult(
                    has_v2_events=True,
                    resume_next_node=None,
                    resume_state=None,
                    last_event_id=last_event_id,
                    rejection_event_type=EVENT_TYPE_FOLD_MISMATCH,
                    rejection_reason="checkpoint_id_invalid",
                    mismatch_event_id=event.id,
                    mismatch_checkpoint_id=None,
                )
            checkpoint = checkpoints_by_id.get(checkpoint_id)
            if checkpoint is None:
                return FoldResult(
                    has_v2_events=True,
                    resume_next_node=None,
                    resume_state=None,
                    last_event_id=last_event_id,
                    rejection_event_type=EVENT_TYPE_FOLD_MISMATCH,
                    rejection_reason="checkpoint_missing",
                    mismatch_event_id=event.id,
                    mismatch_checkpoint_id=checkpoint_id,
                )
            if checkpoint.schema_version != CHECKPOINT_SCHEMA_VERSION:
                return FoldResult(
                    has_v2_events=True,
                    resume_next_node=None,
                    resume_state=None,
                    last_event_id=last_event_id,
                    rejection_event_type="checkpoint_resume_rejected",
                    rejection_reason="checkpoint_schema_version_incompatible",
                    mismatch_event_id=event.id,
                    mismatch_checkpoint_id=checkpoint_id,
                )
            if (
                details.get("task_input_fingerprint") != expected_fingerprint
                or checkpoint.task_input_fingerprint != expected_fingerprint
            ):
                return FoldResult(
                    has_v2_events=True,
                    resume_next_node=None,
                    resume_state=None,
                    last_event_id=last_event_id,
                    rejection_event_type="checkpoint_resume_rejected",
                    rejection_reason="checkpoint_input_contract_changed",
                    mismatch_event_id=event.id,
                    mismatch_checkpoint_id=checkpoint_id,
                )
            patch_wrapper = checkpoint.state_patch
            workflow_state = (
                patch_wrapper.get("workflow_state")
                if isinstance(patch_wrapper, dict)
                else None
            )
            if not isinstance(workflow_state, dict):
                return FoldResult(
                    has_v2_events=True,
                    resume_next_node=None,
                    resume_state=None,
                    last_event_id=last_event_id,
                    rejection_event_type=EVENT_TYPE_FOLD_MISMATCH,
                    rejection_reason="checkpoint_state_patch_invalid",
                    mismatch_event_id=event.id,
                    mismatch_checkpoint_id=checkpoint_id,
                )
            expected_sha = details.get("state_patch_sha256")
            if (
                not isinstance(expected_sha, str)
                or canonical_state_patch_sha256(workflow_state) != expected_sha
            ):
                return FoldResult(
                    has_v2_events=True,
                    resume_next_node=None,
                    resume_state=None,
                    last_event_id=last_event_id,
                    rejection_event_type=EVENT_TYPE_FOLD_MISMATCH,
                    rejection_reason="state_patch_sha256_mismatch",
                    mismatch_event_id=event.id,
                    mismatch_checkpoint_id=checkpoint_id,
                )
            completed_node = details.get("completed_node")
            prior_retry = state.get("retry_context")
            if (
                isinstance(prior_retry, dict)
                and prior_retry.get("failed_node") == completed_node
                and "retry_context" not in workflow_state
            ):
                state.pop("retry_context", None)
                state.pop("recovery_decision", None)
            for key, value in workflow_state.items():
                if key in ALLOWED_RESUME_STATE_KEYS:
                    state[key] = value
            next_node = details.get("next_node")
            resume_next_node = next_node if isinstance(next_node, str) else None

        elif event.event_type == EVENT_TYPE_RECOVERY_INVALIDATION:
            failed_node = details.get("failed_node")
            if not isinstance(failed_node, str) or not failed_node:
                continue
            decision = recovery_decision_for_node(failed_node)
            if decision is not None:
                state = apply_recovery_decision(state, decision)
            else:
                for key in details.get("invalidated_state_keys") or []:
                    if isinstance(key, str):
                        state.pop(key, None)
            retry_no = (
                current_retry_number
                if current_retry_number is not None
                else int(details.get("retry_number") or 1)
            )
            recovery_mode = (
                decision.mode
                if decision is not None
                else str(details.get("recovery_mode") or "retry_node")
            )
            state["retry_context"] = {
                "failed_node": failed_node,
                "error_code": str(
                    details.get("error_code") or "retryable_execution_error"
                ),
                "retry_number": retry_no,
                "recovery_mode": recovery_mode,
            }
            resume_next_node = failed_node

    return FoldResult(
        has_v2_events=True,
        resume_next_node=resume_next_node,
        resume_state=state if resume_next_node is not None else None,
        last_event_id=last_event_id,
    )
