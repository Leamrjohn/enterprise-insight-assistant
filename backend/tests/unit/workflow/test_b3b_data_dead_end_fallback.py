"""B3b: fall back from a data_only dead end to documents once, and stop hybrid document questions on repairable data errors."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, cast

import pytest
from app.core.config.flags import FeatureFlags
from app.core.config.settings import get_settings
from app.core.config.snapshot import (
    SNAPSHOT_FIELDS,
    build_config_snapshot,
    task_config_scope,
)
from app.core.exceptions import PermanentModelError
from app.modules.analysis.agent_protocol import AgentOutput
from app.modules.reporting.reviewer_agent import ReviewerAgent
from app.modules.reporting.schemas import NOTE_CODES, FinalAnalysisReport
from app.modules.reporting.semantic_review import EvidenceSemanticReview
from app.modules.runtime.model_governance import (
    TOKENS_PER_CALL,
    ModelCallCancelled,
    model_call_scope,
)
from app.modules.workflow.audit.events_models import WorkflowEvent
from app.modules.workflow.audit.model_call import ModelCallRecord
from app.modules.workflow.lifecycle.checkpoint import (
    CHECKPOINT_SCHEMA_VERSION,
    WorkflowCheckpoint,
)
from app.modules.workflow.lifecycle.event_fold import (
    EVENT_TYPE_NODE_OBSERVATION,
    OrderedWorkflowEvent,
    build_node_observation_details,
    fold_workflow_events,
)
from app.modules.workflow.lifecycle.execution_attempt import TaskExecutionAttempt
from app.modules.workflow.lifecycle.publication import (
    _confirmed_none,
    answer_result,
    approved_decision,
    decide_completion,
)
from app.modules.workflow.lifecycle.recovery import (
    RESUME_STATE_KEYS,
    recovery_decision_for_node,
)
from app.modules.workflow.models import AnalysisTask
from app.modules.workflow.orchestration import graph as workflow_graph
from app.modules.workflow.orchestration import nodes as workflow_nodes
from app.modules.workflow.orchestration.graph import _route_after_data
from app.modules.workflow.orchestration.nodes import data as data_module
from app.modules.workflow.orchestration.nodes import reviewer as reviewer_module
from app.modules.workflow.orchestration.nodes import smart_router as smart_router_module
from app.modules.workflow.orchestration.router import (
    build_scope_fingerprint,
    choose_next_action,
)
from app.modules.workflow.orchestration.state import WorkflowState

DEAD_END_CODES = (
    "insufficient_schema",
    "metric_contract_incomplete",
    "metric_contract_insufficient",
    "metric_contract_irrelevant",
)
FALLBACK_NOTE_TEXT = "经营库没有查到，以下来自公司资料"


def _with_flag(enabled: bool):
    settings = get_settings().model_copy(
        update={"data_dead_end_document_fallback_enabled": enabled}
    )
    return task_config_scope(build_config_snapshot(settings))


class _FakeGovernanceDb:
    def __init__(self, task: Any) -> None:
        self.task = task
        self.records: list[Any] = []

    def get(self, model: Any, identity: Any, **kwargs: Any) -> Any:
        if model is ModelCallRecord:
            return self.records[-1] if self.records else None
        return self.task

    def add(self, record: Any) -> None:
        self.records.append(record)

    def commit(self) -> None:
        return None

    def refresh(self, value: Any) -> None:
        return None

    def scalar(self, statement: Any) -> datetime:
        return datetime(2026, 12, 30, tzinfo=timezone.utc)


def _governed_task(
    *,
    max_calls: int = 10,
    max_calls_per_node: int = 4,
    max_total_tokens: int = 20_000,
    used_calls: int = 0,
    used_tokens: int = 0,
    calls_by_node: dict[str, int] | None = None,
) -> tuple[Any, Any, Any]:
    task = AnalysisTask(user_id=1, question="退货政策怎么规定？")
    task.id = 7
    task.status = "running"
    task.model_policy_snapshot = {}
    task.model_budget_snapshot = {
        "max_calls": max_calls,
        "max_calls_per_node": max_calls_per_node,
        "max_total_tokens": max_total_tokens,
        "max_cost": "1.00",
        "max_repairs": 2,
        "semantic_review_max_calls": 6,
    }
    task.model_budget_usage = {
        "calls": used_calls,
        "tokens": used_tokens,
        "cost": "0.00",
        "calls_by_node": dict(calls_by_node or {}),
    }
    attempt = TaskExecutionAttempt(
        task_id=7,
        execution_id="exec-7",
        retry_number=0,
        status="running",
    )
    attempt.id = 9
    return _FakeGovernanceDb(task), task, attempt


def _base_data_state(**overrides: Any) -> WorkflowState:
    plan = {
        "action": "analyze",
        "route": "data_only",
        "reason": "按经营指标查询",
        "clarification_question": None,
        "response_message": None,
        "resolved_question": "公司退货审批流程怎么规定？",
        "intent": {
            "kind": "business_metric",
            "required_capabilities": ["退货笔数"],
        },
    }
    state: dict[str, Any] = {
        "question": "公司退货审批流程怎么规定？",
        "user_id": 1,
        "company_id": 3,
        "plan": plan,
        "document_ids": [101, 102],
        "semantic_review_enabled": True,
    }
    state["scope_fingerprint"] = build_scope_fingerprint(state, plan)
    state.update(overrides)
    return cast(WorkflowState, state)


def _stub_data_agent(monkeypatch: pytest.MonkeyPatch, error_code: str) -> None:
    class _StubDataAgent:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def run(self, _agent_input: Any) -> AgentOutput:
            return AgentOutput(
                success=False,
                error=f"failed with {error_code}",
                error_code=error_code,
                attempts={"model_attempts": 1, "sql_attempts": 0},
            )

    monkeypatch.setattr(data_module, "DataAgent", _StubDataAgent)


def _ready_knowledge_result() -> dict[str, Any]:
    return {
        "status": "ready",
        "answer": "单笔退货超过五千元需由区域总监审批。",
        "evidences": [
            {
                "chunk_id": 42,
                "document_id": 101,
                "content": "单笔退货超过五千元需由区域总监审批。",
                "score": 0.92,
            }
        ],
        "attempts": {"support_checked": True},
    }


def test_switch_is_disabled_by_default() -> None:
    assert FeatureFlags().data_dead_end_document_fallback_enabled is False
    assert "data_dead_end_document_fallback_enabled" in SNAPSHOT_FIELDS


@pytest.mark.parametrize("error_code", DEAD_END_CODES)
def test_switch_off_leaves_data_dead_end_unchanged(
    monkeypatch: pytest.MonkeyPatch, error_code: str
) -> None:
    _stub_data_agent(monkeypatch, error_code)
    state = _base_data_state()

    with _with_flag(False):
        step = data_module._data_node(state)

    assert step.next_node == "reviewer_node"
    assert "data_fallback" not in step.update
    assert "plan" not in step.update
    expected_status = (
        "insufficient_evidence" if error_code == "insufficient_schema" else "failed"
    )
    assert step.update["data_result"]["status"] == expected_status
    assert step.update["data_outcome"]["error_code"] == error_code


def test_switch_off_leaves_hybrid_document_question_replan_unchanged() -> None:
    state = {
        "plan": {
            "route": "hybrid",
            "intent": {"kind": "document_question"},
        },
        "data_outcome": {
            "status": "repairable_error",
            "output": {},
            "error_code": "sql_semantic_unsupported",
            "retry_hint": "repair",
        },
        "knowledge_result": {"status": "ready"},
    }
    with _with_flag(False):
        assert choose_next_action(state) == ("replan", "data_repairable_error")


@pytest.mark.parametrize("error_code", DEAD_END_CODES)
def test_data_only_dead_end_falls_back_to_documents_for_each_code(
    monkeypatch: pytest.MonkeyPatch, error_code: str
) -> None:
    _stub_data_agent(monkeypatch, error_code)
    state = _base_data_state()
    original_plan = dict(state["plan"] or {})
    original_fingerprint = state["scope_fingerprint"]

    with _with_flag(True):
        step = data_module._data_node(state)

    assert step.next_node == "knowledge_node"
    assert state["plan"] == original_plan
    assert step.update["plan"]["route"] == "knowledge_only"
    assert step.update["data_result"] == {"status": "not_run"}
    assert step.update["data_outcome"] is None
    assert step.update["data_fallback"] == {"from_error_code": error_code}
    assert step.update["scope_fingerprint"] != original_fingerprint
    assert step.update["scope_fingerprint"] == build_scope_fingerprint(
        state, step.update["plan"]
    )
    merged = cast(WorkflowState, {**state, **step.update})
    assert _route_after_data(merged) == "knowledge_node"


@pytest.mark.parametrize(
    "error_code",
    [
        "no_matching_records",
        "sql_semantic_unsupported",
        "query_contract_incomplete",
        "business_db_execution_failed",
        "sql_statement_timeout",
        "tool_company_scope_denied",
        "sql_forbidden_table",
    ],
)
def test_non_dead_end_or_protected_codes_never_fall_back(
    monkeypatch: pytest.MonkeyPatch, error_code: str
) -> None:
    _stub_data_agent(monkeypatch, error_code)
    state = _base_data_state()

    with _with_flag(True):
        step = data_module._data_node(state)

    assert step.next_node == "reviewer_node"
    assert "data_fallback" not in step.update
    assert "plan" not in step.update


def test_cancellation_and_hybrid_route_do_not_trigger_data_only_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_data_agent(monkeypatch, "insufficient_schema")
    hybrid_plan = {
        **(cast(dict[str, Any], _base_data_state()["plan"])),
        "route": "hybrid",
    }
    hybrid_state = _base_data_state(plan=hybrid_plan)

    with _with_flag(True):
        hybrid_step = data_module._data_node(hybrid_state)
        assert hybrid_step.next_node == "knowledge_node"
        assert "data_fallback" not in hybrid_step.update
        assert hybrid_step.update["data_result"]["status"] == "insufficient_evidence"

        cancelled_state = _base_data_state(cancel_check=lambda: True)
        with pytest.raises(ModelCallCancelled):
            workflow_nodes.data_node(cancelled_state)


@pytest.mark.parametrize("document_ids", [[], None])
def test_does_not_fall_back_without_visible_documents(
    monkeypatch: pytest.MonkeyPatch, document_ids: list[int] | None
) -> None:
    _stub_data_agent(monkeypatch, "insufficient_schema")
    state = _base_data_state(document_ids=document_ids)

    with _with_flag(True):
        step = data_module._data_node(state)

    assert step.next_node == "reviewer_node"
    assert "data_fallback" not in step.update


def test_does_not_fall_back_when_remaining_budget_cannot_fit_three_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_data_agent(monkeypatch, "insufficient_schema")
    needed_tokens = (
        TOKENS_PER_CALL["semantic_review"]
        + 2 * TOKENS_PER_CALL["knowledge"]
        + TOKENS_PER_CALL["reviewer"]
    )
    state = _base_data_state()

    # 1) Total answer calls remaining is 2 (< 3 needed for knowledge=2 + reviewer=1).
    db_calls, task_calls, attempt_calls = _governed_task(
        max_calls=5, used_calls=3, max_total_tokens=50_000
    )
    with (
        _with_flag(True),
        model_call_scope(
            db_calls, task=task_calls, attempt=attempt_calls, node_name="data"
        ),
    ):
        step = data_module._data_node(state)
        assert step.next_node == "reviewer_node"
        assert "data_fallback" not in step.update

    # 2) Per-node cap cannot fit knowledge=2.
    db_node, task_node, attempt_node = _governed_task(
        max_calls=10,
        max_calls_per_node=2,
        calls_by_node={"knowledge": 1},
        max_total_tokens=50_000,
    )
    with (
        _with_flag(True),
        model_call_scope(
            db_node, task=task_node, attempt=attempt_node, node_name="data"
        ),
    ):
        step = data_module._data_node(state)
        assert step.next_node == "reviewer_node"
        assert "data_fallback" not in step.update

    # 3) Token ceiling is 1 token short of the round estimate.
    db_tok, task_tok, attempt_tok = _governed_task(
        max_calls=10,
        max_total_tokens=20_000,
        used_tokens=20_000 - needed_tokens + 1,
    )
    with (
        _with_flag(True),
        model_call_scope(db_tok, task=task_tok, attempt=attempt_tok, node_name="data"),
    ):
        step = data_module._data_node(state)
        assert step.next_node == "reviewer_node"
        assert "data_fallback" not in step.update

    # 4) Exact remaining 3 calls and exact needed_tokens succeed.
    db_ok, task_ok, attempt_ok = _governed_task(
        max_calls=5,
        used_calls=2,
        max_total_tokens=20_000,
        used_tokens=20_000 - needed_tokens,
    )
    with (
        _with_flag(True),
        model_call_scope(db_ok, task=task_ok, attempt=attempt_ok, node_name="data"),
    ):
        step = data_module._data_node(state)
        assert step.next_node == "knowledge_node"
        assert step.update["data_fallback"] == {
            "from_error_code": "insufficient_schema"
        }


def test_falls_back_at_most_once_and_survives_replan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_data_agent(monkeypatch, "metric_contract_insufficient")
    already_fell_back = _base_data_state(
        data_fallback={"from_error_code": "insufficient_schema"}
    )

    with _with_flag(True):
        step = data_module._data_node(already_fell_back)

    assert step.next_node == "reviewer_node"
    assert "plan" not in step.update
    assert step.update["data_result"]["status"] == "failed"

    assert "data_fallback" in RESUME_STATE_KEYS
    planner_decision = recovery_decision_for_node("planner_node")
    assert planner_decision is not None
    assert "data_fallback" not in planner_decision.invalidated_state_keys

    replan_result = smart_router_module.smart_router_node(
        cast(
            WorkflowState,
            {
                "question": "退货流程",
                "user_id": 1,
                "plan": {"action": "analyze", "route": "knowledge_only"},
                "data_fallback": {"from_error_code": "insufficient_schema"},
                "data_result": {"status": "not_run"},
                "knowledge_result": _ready_knowledge_result(),
                "review_result": {
                    "review_status": "partial",
                    "answer_validation": {
                        "schema_valid": True,
                        "numbers_valid": False,
                        "citations_valid": True,
                    },
                },
                "external_retry_count": 0,
                "max_external_retries": 2,
                "loop_history": [],
            },
        )
    )
    assert replan_result["routing_action"] == "replan"
    assert "data_fallback" not in replan_result


def test_checkpoint_resume_follows_same_knowledge_route_without_repeating_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_runs = 0
    knowledge_runs = 0
    saved_checkpoints: list[tuple[str, str | None, dict[str, Any]]] = []

    class _OncePlanner:
        def run(self, _input: Any) -> AgentOutput:
            return AgentOutput(
                success=True,
                plan=cast(dict[str, Any], _base_data_state()["plan"]),
                attempts={"model_attempts": 1},
            )

    class _DeadEndData:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def run(self, _input: Any) -> AgentOutput:
            nonlocal data_runs
            data_runs += 1
            return AgentOutput(
                success=False,
                error="缺少表",
                error_code="insufficient_schema",
                attempts={"model_attempts": 1},
            )

    class _ReadyKnowledge:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def run(self, _input: Any) -> AgentOutput:
            nonlocal knowledge_runs
            knowledge_runs += 1
            return AgentOutput(
                success=True,
                answer="单笔退货超过五千元需由区域总监审批。",
                evidence=[
                    {
                        "chunk_id": 42,
                        "document_id": 101,
                        "content": "单笔退货超过五千元需由区域总监审批。",
                        "score": 0.92,
                    }
                ],
                attempts={"support_checked": True},
            )

    class _SupportedReview:
        model_attempts = 1

        def review_plan(self, **kwargs: Any) -> Any:
            from app.modules.analysis.planner.planner_decision import PlannerDecision

            return PlannerDecision.model_validate(kwargs["proposed_plan"])

        def review_evidence(self, **_kwargs: Any) -> EvidenceSemanticReview:
            return EvidenceSemanticReview(
                verdict="supported",
                reason="文档直接说明了退货审批权限。",
                supported_document_chunk_ids=[42],
            )

    monkeypatch.setattr(workflow_nodes.planner, "PlannerAgent", _OncePlanner)
    monkeypatch.setattr(
        workflow_nodes.planner, "SemanticReviewService", _SupportedReview
    )
    monkeypatch.setattr(data_module, "DataAgent", _DeadEndData)
    monkeypatch.setattr(workflow_nodes.knowledge, "KnowledgeAgent", _ReadyKnowledge)
    monkeypatch.setattr(
        reviewer_module,
        "ReviewerAgent",
        lambda: ReviewerAgent(semantic_reviewer=_SupportedReview()),  # type: ignore[arg-type]
    )
    monkeypatch.setattr(
        reviewer_module, "validate_citations", lambda *_a, **_k: (True, [])
    )

    with _with_flag(True):
        direct_result = workflow_graph.run_analysis(
            "公司退货审批流程怎么规定？",
            user_id=1,
            company_id=3,
            document_ids=[101],
            semantic_review_enabled=True,
            checkpoint_callback=lambda node, nxt, patch: saved_checkpoints.append(
                (node, nxt, dict(patch))
            ),
        )

    assert data_runs == 1
    assert knowledge_runs == 1
    data_cp = next(item for item in saved_checkpoints if item[0] == "data_node")
    assert data_cp[1] == "knowledge_node"
    assert data_cp[2]["plan"]["route"] == "knowledge_only"
    assert data_cp[2]["data_fallback"] == {"from_error_code": "insufficient_schema"}
    assert data_cp[2]["data_result"] == {"status": "not_run"}
    assert data_cp[2]["data_outcome"] is None

    # Verify event folding preserves data_fallback and resume_next_node="knowledge_node".
    fingerprint = "a" * 64
    checkpoint_row = WorkflowCheckpoint(
        id=11,
        execution_attempt_id=9,
        sequence=1,
        completed_node="data_node",
        next_node=data_cp[1],
        schema_version=CHECKPOINT_SCHEMA_VERSION,
        task_input_fingerprint=fingerprint,
        state_patch={"workflow_state": data_cp[2]},
    )
    event_row = WorkflowEvent(
        id=21,
        task_id=7,
        execution_attempt_id=9,
        sequence=1,
        event_type=EVENT_TYPE_NODE_OBSERVATION,
        status="succeeded",
        details=build_node_observation_details(
            checkpoint_id=11,
            step_id="data_node#1",
            completed_node="data_node",
            next_node=data_cp[1],
            workflow_state=data_cp[2],
            task_input_fingerprint=fingerprint,
        ),
    )
    folded = fold_workflow_events(
        [
            OrderedWorkflowEvent(
                event=event_row,
                attempt_started_at=datetime(2026, 12, 30, tzinfo=timezone.utc),
                attempt_id=9,
            )
        ],
        {11: checkpoint_row},
        expected_fingerprint=fingerprint,
    )
    assert folded.resume_next_node == "knowledge_node"
    assert folded.resume_state is not None
    assert folded.resume_state["data_fallback"] == {
        "from_error_code": "insufficient_schema"
    }

    # Resume from the checkpoint after data_node: must not run data_node again.
    with _with_flag(True):
        resumed_result = workflow_graph.run_analysis(
            "公司退货审批流程怎么规定？",
            user_id=1,
            company_id=3,
            document_ids=[101],
            semantic_review_enabled=True,
            resume_next_node=folded.resume_next_node,
            resume_state=folded.resume_state,
        )

    assert data_runs == 1
    assert knowledge_runs == 2
    assert resumed_result["terminal_result"] == direct_result["terminal_result"]
    assert resumed_result["data_fallback"] == {"from_error_code": "insufficient_schema"}
    resumed_report = resumed_result["review_result"]["report"]
    assert any(
        item["code"] == "answered_from_documents"
        and item["message"] == FALLBACK_NOTE_TEXT
        for item in resumed_report["limitations"]
    )


def _reviewed(monkeypatch, state_overrides):
    """The state after the real Reviewer and router, with the review stubbed."""

    class _Review:
        def review_evidence(self, **_kwargs: Any) -> EvidenceSemanticReview:
            return EvidenceSemanticReview(
                verdict="supported",
                reason="文档回答了问题。",
                supported_document_chunk_ids=[42],
            )

    monkeypatch.setattr(
        reviewer_module,
        "ReviewerAgent",
        lambda: ReviewerAgent(semantic_reviewer=_Review()),  # type: ignore[arg-type]
    )
    monkeypatch.setattr(
        reviewer_module, "validate_citations", lambda *_a, **_k: (True, [])
    )
    state: dict[str, Any] = {
        "question": "上个月退货率是多少？",
        "user_id": 1,
        "company_id": 3,
        "plan": {
            "action": "analyze",
            "route": "knowledge_only",
            "resolved_question": "上个月退货率是多少？",
            "intent": {"kind": "document_question", "required_capabilities": []},
        },
        "data_result": {"status": "not_run"},
        "data_fallback": {"from_error_code": "insufficient_schema"},
        "knowledge_result": _ready_knowledge_result(),
        "semantic_review_enabled": True,
        "external_retry_count": 0,
        "max_external_retries": 2,
        "loop_history": [],
        **state_overrides,
    }
    state.update(reviewer_module._reviewer_node(cast(WorkflowState, state)).update)
    state.update(
        smart_router_module._smart_router_node(cast(WorkflowState, state)).update
    )
    return state


def _codes(state) -> list[str]:
    return [i["code"] for i in state["review_result"]["report"]["limitations"]]


SILENT = {
    "status": "insufficient_evidence",
    "answer": "所选资料中没有找到相关内容。",
    "evidences": [],
    "error_code": "knowledge_confirmed_none",
    "attempts": {"searched": {"statement": "已查阅 1 份资料，没有找到相关内容。"}},
}


def test_documents_that_answer_after_a_fallback_are_a_note_not_a_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert "answered_from_documents" in NOTE_CODES
    state = _reviewed(monkeypatch, {})
    report = FinalAnalysisReport.model_validate(state["review_result"]["report"])
    assert _codes(state) == ["answered_from_documents"]
    assert report.limitations[0].message == FALLBACK_NOTE_TEXT
    assert report.complete is True


@pytest.mark.parametrize("policy", ["auto", "approved"])
@pytest.mark.parametrize(
    ("data_result", "error_code"),
    [
        *(({"status": "not_run"}, code) for code in DEAD_END_CODES),
        # A new plan clears data_result; data_fallback survives.
        (None, "insufficient_schema"),
    ],
)
def test_silent_documents_after_a_fallback_are_no_confirmed_none(
    monkeypatch: pytest.MonkeyPatch, data_result, error_code, policy
) -> None:
    state = _reviewed(
        monkeypatch,
        {
            "data_result": data_result,
            "data_fallback": {"from_error_code": error_code},
            "knowledge_result": SILENT,
        },
    )
    review = state["review_result"]
    report = FinalAnalysisReport.model_validate(review["report"])
    assert _codes(state) == ["data_empty", "insufficient_documents"]
    terminal = state["terminal_result"]
    sources = {"data_result": data_result, "knowledge_result": SILENT}
    if policy == "approved":
        decision = approved_decision(
            report,
            data_result,
            SILENT,
            review_status=review["review_status"],
            terminal_reason=terminal["reason"],
        )
    else:
        decision = decide_completion(
            final_answer=state["final_answer"],
            terminal_outcome=terminal["outcome"],
            terminal_reason=terminal["reason"],
            review_status=review["review_status"],
            report=report,
            company_id=3,
            deterministic_validation={"status": "passed"},
            **sources,
        )
    assert decision.task_status == "incomplete"
    result = answer_result(
        decision=decision, outcome=terminal["outcome"], report=report, **sources
    )
    assert result is not None and result["kind"] == "cannot_answer"


def test_silent_documents_without_a_fallback_stay_a_confirmed_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _reviewed(
        monkeypatch,
        {"data_result": None, "data_fallback": None, "knowledge_result": SILENT},
    )
    report = FinalAnalysisReport.model_validate(state["review_result"]["report"])
    assert _codes(state) == ["insufficient_documents"]
    assert _confirmed_none(report, None, SILENT) == "knowledge_confirmed_none"


def test_a_fallback_replanned_as_hybrid_gets_neither_the_note_nor_a_second_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _reviewed(
        monkeypatch,
        {
            "plan": {
                "action": "analyze",
                "route": "hybrid",
                "intent": {"kind": "document_question"},
            },
            "data_result": {"status": "failed", "error_code": "sql_statement_timeout"},
        },
    )
    codes = _codes(state)
    assert "answered_from_documents" not in codes
    assert [c for c in codes if c in ("data_empty", "data_unavailable")] == [
        "data_unavailable"
    ]


def test_fallback_with_no_supported_document_claim_reports_data_gap_not_note(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    no_claim = {
        "status": "insufficient_evidence",
        "answer": "未找到可引用的结论。",
        "evidences": [],
        "error_code": "knowledge_no_supported_claim",
    }
    state = _reviewed(monkeypatch, {"knowledge_result": no_claim})
    assert _codes(state) == ["data_empty", "insufficient_documents"]
    assert "answered_from_documents" not in _codes(state)


@pytest.mark.parametrize(
    ("review_mode", "intent_kind", "expected_kind"),
    [
        ("partial", "document_question", "partial_answer"),
        ("partial", "business_metric", "cannot_answer"),
        ("error", "document_question", "cannot_answer"),
        ("disabled", "document_question", "partial_answer"),
    ],
)
def test_fallback_with_partial_or_unfinished_review_is_never_complete_answer(
    monkeypatch: pytest.MonkeyPatch,
    review_mode: str,
    intent_kind: str,
    expected_kind: str,
) -> None:
    class _StubSemanticReviewer:
        def review_evidence(self, **_kwargs: Any) -> EvidenceSemanticReview:
            if review_mode == "error":
                raise PermanentModelError("review unavailable")
            return EvidenceSemanticReview(
                verdict="partial",
                reason="资料只覆盖了审批流程，未包含退货统计数字。",
                limitations=["缺少实际退货笔数统计。"],
                supported_document_chunk_ids=[42],
            )

    monkeypatch.setattr(
        reviewer_module,
        "ReviewerAgent",
        lambda: ReviewerAgent(
            semantic_reviewer=_StubSemanticReviewer()  # type: ignore[arg-type]
        ),
    )
    monkeypatch.setattr(
        reviewer_module, "validate_citations", lambda *_a, **_k: (True, [])
    )

    state = cast(
        WorkflowState,
        {
            "question": "公司退货笔数和审批流程是什么？",
            "user_id": 1,
            "company_id": 3,
            "plan": {
                "action": "analyze",
                "route": "knowledge_only",
                "resolved_question": "公司退货笔数和审批流程是什么？",
                "intent": {"kind": intent_kind, "required_capabilities": []},
            },
            "data_result": {"status": "not_run"},
            "data_fallback": {"from_error_code": "insufficient_schema"},
            "knowledge_result": _ready_knowledge_result(),
            "semantic_review_enabled": review_mode != "disabled",
            "external_retry_count": 0,
            "max_external_retries": 2,
            "loop_history": [],
        },
    )

    review_step = reviewer_module._reviewer_node(state)
    merged = cast(WorkflowState, {**state, **review_step.update})
    router_step = smart_router_module._smart_router_node(merged)

    review_result = review_step.update["review_result"]
    assert review_result["review_status"] == "partial"
    report = FinalAnalysisReport.model_validate(review_result["report"])
    assert report.complete is False
    # The documents the review dropped answer nothing: the report has a data gap.
    codes = [item.code for item in report.limitations]
    assert ("answered_from_documents" in codes) is bool(report.document_findings)
    assert ("data_empty" in codes) is not bool(report.document_findings)
    assert bool(report.document_findings) is (expected_kind == "partial_answer")

    terminal = router_step.update["terminal_result"]
    decision = decide_completion(
        final_answer=review_step.update["final_answer"],
        terminal_outcome=terminal.get("outcome"),
        terminal_reason=terminal.get("reason"),
        review_status=review_result["review_status"],
        report=report,
        company_id=3,
        deterministic_validation={"status": "passed"},
        data_result=state["data_result"],
        knowledge_result=state["knowledge_result"],
    )
    assert decision.publication == "published_partial"
    result_kind = answer_result(
        decision=decision,
        outcome=terminal.get("outcome"),
        report=report,
        data_result=state["data_result"],
        knowledge_result=state["knowledge_result"],
    )
    assert result_kind is not None
    assert result_kind["kind"] == expected_kind
    assert result_kind["kind"] != "full_answer"


@pytest.mark.parametrize(
    "error_code",
    ["sql_semantic_unsupported", "query_contract_incomplete"],
)
def test_hybrid_document_question_with_ready_documents_stops_on_data_repairable_error(
    monkeypatch: pytest.MonkeyPatch, error_code: str
) -> None:
    class _SupportedReview:
        def review_evidence(self, **_kwargs: Any) -> EvidenceSemanticReview:
            return EvidenceSemanticReview(
                verdict="supported",
                reason="文档回答了政策规定。",
                supported_document_chunk_ids=[42],
            )

    monkeypatch.setattr(
        reviewer_module,
        "ReviewerAgent",
        lambda: ReviewerAgent(semantic_reviewer=_SupportedReview()),  # type: ignore[arg-type]
    )
    monkeypatch.setattr(
        reviewer_module, "validate_citations", lambda *_a, **_k: (True, [])
    )

    state = cast(
        WorkflowState,
        {
            "question": "制度对退货笔数考核怎么规定？",
            "user_id": 1,
            "company_id": 3,
            "plan": {
                "action": "analyze",
                "route": "hybrid",
                "resolved_question": "制度对退货笔数考核怎么规定？",
                "intent": {
                    "kind": "document_question",
                    "required_capabilities": ["document_evidence"],
                },
            },
            "data_result": {
                "status": "insufficient_evidence",
                "error_code": error_code,
            },
            "data_outcome": {
                "status": "repairable_error",
                "output": {},
                "error_code": error_code,
                "retry_hint": "repair",
            },
            "knowledge_result": _ready_knowledge_result(),
            "knowledge_outcome": {
                "status": "succeeded",
                "output": {},
                "retry_hint": "stop",
            },
            "semantic_review_enabled": True,
            "external_retry_count": 0,
            "max_external_retries": 2,
            "loop_history": [],
        },
    )

    with _with_flag(True):
        review_step = reviewer_module._reviewer_node(state)
        merged = cast(WorkflowState, {**state, **review_step.update})
        assert choose_next_action(merged) == ("stop", "data_insufficient")
        router_step = smart_router_module._smart_router_node(merged)

    terminal = router_step.update["terminal_result"]
    assert terminal == {
        "outcome": "insufficient_evidence",
        "reason": "data_insufficient",
    }
    review_result = review_step.update["review_result"]
    report = FinalAnalysisReport.model_validate(review_result["report"])
    # Retains composer.py's data_empty gap so the report remains a partial answer.
    assert any(item.code == "data_empty" for item in report.limitations)
    assert report.complete is False
    assert report.document_findings
    decision = decide_completion(
        final_answer=review_step.update["final_answer"],
        terminal_outcome=terminal["outcome"],
        terminal_reason=terminal["reason"],
        review_status=review_result["review_status"],
        report=report,
        company_id=3,
        deterministic_validation={"status": "passed"},
        data_result=state["data_result"],
        knowledge_result=state["knowledge_result"],
    )
    assert decision.publication == "published_partial"


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        (
            {"plan": {"route": "hybrid", "intent": {"kind": "business_cause"}}},
            ("replan", "data_repairable_error"),
        ),
        (
            {"plan": {"route": "data_only", "intent": {"kind": "document_question"}}},
            ("replan", "data_repairable_error"),
        ),
        (
            {"knowledge_result": {"status": "insufficient_evidence"}},
            ("replan", "data_repairable_error"),
        ),
        # The review dropped the documents: no answer to keep, so the repair stays.
        (
            {"review_result": {"report": {"document_findings": []}}},
            ("replan", "data_repairable_error"),
        ),
        ({"review_result": None}, ("replan", "data_repairable_error")),
        (
            {"data_outcome": {"status": "cancelled", "retry_hint": "stop"}},
            ("stop", "cancelled"),
        ),
        (
            {"reviewer_outcome": {"status": "cancelled", "retry_hint": "stop"}},
            ("stop", "cancelled"),
        ),
        (
            {
                "data_outcome": {
                    "status": "denied",
                    "error_code": "sql_forbidden_table",
                    "retry_hint": "stop",
                }
            },
            ("stop", "data_denied"),
        ),
        (
            {
                "knowledge_outcome": {
                    "status": "denied",
                    "error_code": "tool_document_scope_denied",
                    "retry_hint": "stop",
                }
            },
            ("stop", "knowledge_denied"),
        ),
        (
            {
                "data_outcome": {
                    "status": "retryable_error",
                    "error_code": "business_db_execution_failed",
                    "retry_hint": "retry",
                }
            },
            ("retry_data", "retryable_data_failure"),
        ),
        (
            {
                "data_outcome": {
                    "status": "failed",
                    "error_code": "sql_statement_timeout",
                    "retry_hint": "stop",
                }
            },
            ("stop", "data_failed"),
        ),
        (
            {
                "reviewer_outcome": {
                    "status": "retryable_error",
                    "error_code": "reviewer_rate_limited",
                    "retry_hint": "retry",
                }
            },
            ("retry_reviewer", "retryable_reviewer_failure"),
        ),
    ],
)
def test_hybrid_stop_preserves_cancelled_denied_db_failure_and_other_intents(
    overrides: dict[str, Any], expected: tuple[str, str]
) -> None:
    state: dict[str, Any] = {
        "plan": {
            "route": "hybrid",
            "intent": {"kind": "document_question"},
        },
        "data_outcome": {
            "status": "repairable_error",
            "output": {},
            "error_code": "sql_semantic_unsupported",
            "retry_hint": "repair",
        },
        "knowledge_result": {"status": "ready"},
        "review_result": {"report": {"document_findings": [{"statement": "x"}]}},
        **overrides,
    }
    with _with_flag(True):
        assert choose_next_action(state) == expected
