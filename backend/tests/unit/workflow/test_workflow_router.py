import pytest
from app.modules.workflow.orchestration.nodes import smart_router_node
from app.modules.workflow.orchestration.router import build_feedback, choose_next_action


@pytest.mark.parametrize("data_result", [None, {"status": "not_run"}])
def test_ready_knowledge_only_finishes_without_sql(data_result) -> None:
    result = smart_router_node(
        {
            "plan": {"route": "knowledge_only"},
            "data_result": data_result,
            "knowledge_result": {"status": "ready"},
            "review_result": {"review_status": "completed"},
            "reviewer_outcome": {"status": "succeeded"},
        }
    )

    assert result["terminal_result"] == {
        "outcome": "completed",
        "reason": "evidence_complete",
    }


@pytest.mark.parametrize(
    ("override", "expected"),
    [
        ({"plan": {"route": "hybrid"}}, ("stop", "non_retryable_or_unknown_failure")),
        (
            {"plan": {"route": "data_only"}},
            ("stop", "non_retryable_or_unknown_failure"),
        ),
        (
            {"data_result": {"status": "failed"}},
            ("stop", "non_retryable_or_unknown_failure"),
        ),
        ({"knowledge_outcome": {"status": "denied"}}, ("stop", "knowledge_denied")),
        ({"knowledge_outcome": {"status": "cancelled"}}, ("stop", "cancelled")),
        (
            {"reviewer_outcome": {"status": "retryable_error", "retry_hint": "retry"}},
            ("retry_reviewer", "retryable_reviewer_failure"),
        ),
        (
            {"review_result": {"answer_validation": {"citations_valid": False}}},
            ("stop", "validation_failure"),
        ),
        (
            {"review_result": {"answer_validation": {"numbers_valid": False}}},
            ("replan", "validation_failure"),
        ),
    ],
)
def test_ready_knowledge_does_not_bypass_other_requirements(override, expected) -> None:
    state = {
        "plan": {"route": "knowledge_only"},
        "data_result": None,
        "knowledge_result": {"status": "ready"},
        "review_result": {"review_status": "completed"},
        **override,
    }
    assert choose_next_action(state) == expected


def test_retries_only_data_when_knowledge_is_cached() -> None:
    state = {
        "data_result": {
            "status": "failed",
            "error_code": "business_db_execution_failed",
            "candidate": {"sql": "SELECT 1", "purpose": "查询销售额"},
        },
        "knowledge_result": {"status": "ready", "evidences": [{"chunk_id": 7}]},
        "review_result": {},
    }

    action, reason = choose_next_action(state)

    assert (action, reason) == ("retry_data", "retryable_data_failure")
    assert build_feedback(state, action, reason)["previous_sql"] == "SELECT 1"
    assert build_feedback(state, action, reason)["suggestion"]


def test_retries_only_knowledge_when_data_is_ready() -> None:
    action, reason = choose_next_action(
        {
            "data_result": {"status": "ready"},
            "knowledge_result": {
                "status": "failed",
                "error_code": "knowledge_retrieval_failed",
            },
            "review_result": {},
        }
    )

    assert (action, reason) == ("retry_knowledge", "retryable_knowledge_failure")


def test_retries_transient_sql_generation_failure_without_replaying_missing_sql() -> (
    None
):
    state = {
        "data_result": {
            "status": "failed",
            "error_code": "sql_generation_retryable_error",
        },
        "knowledge_result": {"status": "ready"},
        "review_result": {},
    }

    action, reason = choose_next_action(state)

    assert (action, reason) == ("retry_data", "retryable_data_failure")
    assert build_feedback(state, action, reason)["mode"] == "retry_generation"


def test_stops_when_both_sources_are_objectively_insufficient() -> None:
    action, reason = choose_next_action(
        {
            "data_result": {"status": "insufficient_evidence"},
            "knowledge_result": {"status": "insufficient_evidence"},
            "review_result": {},
        }
    )

    assert (action, reason) == ("stop", "evidence_exhausted")


def test_hybrid_empty_evidence_has_insufficient_terminal_outcome() -> None:
    result = smart_router_node(
        {
            "external_retry_count": 0,
            "max_external_retries": 2,
            "loop_history": [],
            "plan": {"route": "hybrid"},
            "data_result": {"status": "insufficient_evidence"},
            "knowledge_result": {"status": "insufficient_evidence"},
            "review_result": {"review_status": "partial"},
        }
    )

    assert result["terminal_result"] == {
        "outcome": "insufficient_evidence",
        "reason": "evidence_exhausted",
    }


def test_knowledge_only_insufficient_evidence_has_a_distinct_terminal_outcome() -> None:
    state = {
        "plan": {"route": "knowledge_only"},
        "data_result": {"status": "not_run"},
        "knowledge_result": {"status": "insufficient_evidence"},
        "review_result": {"review_status": "partial"},
    }

    assert choose_next_action(state) == ("stop", "knowledge_insufficient")

    result = smart_router_node(
        {
            "external_retry_count": 0,
            "max_external_retries": 2,
            "loop_history": [],
            **state,
        }
    )

    assert result["terminal_result"] == {
        "outcome": "insufficient_evidence",
        "reason": "knowledge_insufficient",
    }


def test_replans_once_after_empty_result_to_check_scope_alias() -> None:
    state = {
        "data_result": {
            "status": "insufficient_evidence",
            "error_code": "no_matching_records",
        },
        "knowledge_result": {"status": "insufficient_evidence"},
        "review_result": {},
        "empty_result_replanned": False,
    }

    assert choose_next_action(state) == ("replan", "empty_result_scope_check")
    state["empty_result_replanned"] = True
    assert choose_next_action(state) == ("stop", "evidence_exhausted")


def test_node_outcome_keeps_empty_business_data_distinct_from_failure() -> None:
    action, reason = choose_next_action(
        {
            "data_outcome": {
                "status": "no_matching_records",
                "output": {},
                "error_code": "no_matching_records",
                "retry_hint": "stop",
                "checkpoint_patch": {},
            },
            "knowledge_result": {"status": "insufficient_evidence"},
            "review_result": {},
        }
    )

    assert (action, reason) == ("stop", "no_matching_records")

    result = smart_router_node(
        {
            "external_retry_count": 0,
            "max_external_retries": 2,
            "loop_history": [],
            "data_outcome": {
                "status": "no_matching_records",
                "output": {},
                "error_code": "no_matching_records",
                "retry_hint": "stop",
                "checkpoint_patch": {},
            },
            "data_result": {"status": "insufficient_evidence"},
            "knowledge_result": {"status": "insufficient_evidence"},
            "review_result": {},
        }
    )

    assert result["terminal_result"] == {
        "outcome": "insufficient_evidence",
        "reason": "no_matching_records",
    }


def test_node_outcome_denied_never_retries_or_exposes_repair_context() -> None:
    state = {
        "data_outcome": {
            "status": "denied",
            "output": {},
            "error_code": "sql_forbidden_table",
            "retry_hint": "stop",
            "checkpoint_patch": {},
        },
        "knowledge_result": {"status": "ready"},
        "review_result": {},
    }

    action, reason = choose_next_action(state)

    assert (action, reason) == ("stop", "data_denied")
    assert build_feedback(state, action, reason) is None


def test_smart_router_marks_a_denied_data_outcome_as_failed() -> None:
    result = smart_router_node(
        {
            "external_retry_count": 0,
            "max_external_retries": 2,
            "loop_history": [],
            "data_outcome": {
                "status": "denied",
                "output": {},
                "error_code": "metric_contract_insufficient",
                "retry_hint": "stop",
                "checkpoint_patch": {},
            },
            "data_result": {
                "status": "failed",
                "error_code": "metric_contract_insufficient",
            },
            "knowledge_result": {},
            "review_result": {},
        }
    )

    assert result["terminal_result"] == {
        "outcome": "failed",
        "reason": "data_denied",
    }


def test_reviewer_retryable_outcome_retries_same_evidence() -> None:
    state = {
        "data_result": {"status": "ready"},
        "knowledge_result": {"status": "ready"},
        "review_result": {},
        "reviewer_outcome": {
            "status": "retryable_error",
            "output": {},
            "error_code": "reviewer_rate_limited",
            "retry_hint": "retry",
            "checkpoint_patch": {},
        },
    }

    action, reason = choose_next_action(state)

    assert (action, reason) == ("retry_reviewer", "retryable_reviewer_failure")
    assert build_feedback(state, action, reason)["mode"] == "retry_same_evidence"


def test_smart_router_creates_bounded_retry_context_for_each_agent() -> None:
    cases = (
        (
            {
                "data_outcome": {
                    "status": "retryable_error",
                    "output": {},
                    "retry_hint": "retry",
                    "error_code": "business_db_execution_failed",
                    "checkpoint_patch": {},
                }
            },
            "data_node",
            "business_db_execution_failed",
        ),
        (
            {
                "knowledge_outcome": {
                    "status": "retryable_error",
                    "output": {},
                    "retry_hint": "retry",
                    "error_code": "knowledge_retrieval_failed",
                    "checkpoint_patch": {},
                }
            },
            "knowledge_node",
            "knowledge_retrieval_failed",
        ),
        (
            {
                "reviewer_outcome": {
                    "status": "retryable_error",
                    "output": {},
                    "retry_hint": "retry",
                    "error_code": "reviewer_rate_limited",
                    "checkpoint_patch": {},
                }
            },
            "reviewer_node",
            "reviewer_rate_limited",
        ),
    )
    for outcome, node, code in cases:
        result = smart_router_node(
            {
                "external_retry_count": 0,
                "max_external_retries": 2,
                "loop_history": [],
                "data_result": {"status": "ready"},
                "knowledge_result": {"status": "ready"},
                "review_result": {},
                **outcome,
            }
        )
        assert result["retry_context"]["failed_node"] == node
        assert result["retry_context"]["error_code"] == code
        assert result["retry_context"]["retry_number"] == 1
        assert result["retry_context"]["recovery_mode"] == (
            "retry_node" if node == "reviewer_node" else "rerun_downstream"
        )


def test_security_citation_failure_never_replans() -> None:
    action, reason = choose_next_action(
        {
            "data_result": {"status": "ready"},
            "knowledge_result": {"status": "ready"},
            "review_result": {
                "answer_validation": {
                    "schema_valid": True,
                    "numbers_valid": True,
                    "citations_valid": False,
                }
            },
        }
    )

    assert (action, reason) == ("stop", "validation_failure")


def test_numeric_validation_failure_replans() -> None:
    action, reason = choose_next_action(
        {
            "data_result": {"status": "ready"},
            "knowledge_result": {"status": "ready"},
            "review_result": {
                "answer_validation": {
                    "schema_valid": True,
                    "numbers_valid": False,
                    "citations_valid": True,
                }
            },
        }
    )

    assert (action, reason) == ("replan", "validation_failure")


def test_smart_router_stops_at_the_external_retry_budget() -> None:
    result = smart_router_node(
        {
            "external_retry_count": 2,
            "max_external_retries": 2,
            "loop_history": [],
            "data_result": {
                "status": "failed",
                "error_code": "business_db_execution_failed",
            },
            "knowledge_result": {"status": "ready"},
            "review_result": {},
        }
    )

    assert result["routing_action"] == "stop"
    assert result["loop_stop_reason"] == "external_retry_budget_exhausted"


def test_smart_router_preserves_an_existing_terminal_result() -> None:
    result = smart_router_node(
        {
            "external_retry_count": 0,
            "max_external_retries": 2,
            "loop_history": [],
            "data_result": {"status": "ready"},
            "knowledge_result": {"status": "ready"},
            "review_result": {},
            "terminal_result": {"outcome": "needs_clarification", "reason": "保留原因"},
        }
    )

    assert result["terminal_result"] == {
        "outcome": "needs_clarification",
        "reason": "保留原因",
    }


def test_only_a_denial_code_is_recorded_as_denied() -> None:
    from app.modules.workflow.orchestration.node_outcome import stop_status

    assert stop_status("tool_company_scope_denied") == "denied"
    # Audit 3: an ordinary failure is not a permission problem.
    assert stop_status("metric_contract_insufficient") == "failed"
    assert stop_status(None) == "failed"


def test_a_failed_reviewer_stops_as_failed_even_when_evidence_is_ready() -> None:
    result = smart_router_node(
        {
            "external_retry_count": 0,
            "max_external_retries": 2,
            "loop_history": [],
            "reviewer_outcome": {
                "status": "failed",
                "output": {},
                "error_code": "reviewer_failed",
                "retry_hint": "stop",
                "checkpoint_patch": {},
            },
            # Ready evidence must not turn a failed review into "evidence_complete".
            "plan": {"route": "hybrid"},
            "data_result": {"status": "ready"},
            "knowledge_result": {"status": "ready"},
            "review_result": {},
        }
    )

    assert result["terminal_result"] == {
        "outcome": "failed",
        "reason": "reviewer_failed",
    }


# The reviewer writes an answer in both rounds, so the state carries one.
_REJECTED_ROUNDS = {
    # Reviewer's validation rejected the answer: replan.
    "validation_failure": {
        "final_answer": "销售额为 100。",
        "data_result": {"status": "ready"},
        "review_result": {
            "answer_validation": {
                "schema_valid": True,
                "numbers_valid": False,
                "citations_valid": True,
            }
        },
    },
    # Data asked for a repair: replan.
    "data_repairable_error": {
        "final_answer": "可用数据不足以回答该问题。",
        "data_outcome": {
            "status": "repairable_error",
            "output": {},
            "error_code": "data_insufficient",
            "retry_hint": "repair",
        },
        "data_result": {"status": "insufficient_evidence"},
        "review_result": {},
    },
}


def _stopped_for_budget(monkeypatch, rejected_by: str) -> dict:
    from app.modules.workflow.orchestration.nodes import smart_router

    monkeypatch.setattr(smart_router, "retry_round_fits", lambda calls, tokens: False)
    return smart_router_node(
        {
            "external_retry_count": 0,
            "loop_history": [],
            "plan": {"route": "hybrid"},
            **_REJECTED_ROUNDS[rejected_by],
        }
    )


@pytest.mark.parametrize(
    "rejected_by, outcome",
    [
        ("data_repairable_error", "insufficient_evidence"),
        # Validation keeps its outcome; publication makes it partial (below).
        ("validation_failure", "completed"),
    ],
)
def test_router_stops_a_rejected_round_the_budget_cannot_retry(
    monkeypatch, rejected_by, outcome
) -> None:
    result = _stopped_for_budget(monkeypatch, rejected_by)

    assert result["routing_action"] == "stop"
    assert result["loop_stop_reason"] == "retry_budget_insufficient"
    assert result["terminal_result"] == {
        "outcome": outcome,
        "reason": "retry_budget_insufficient",
        "rejected_by": rejected_by,
    }


@pytest.mark.parametrize("rejected_by", list(_REJECTED_ROUNDS))
def test_a_budget_stopped_round_never_publishes_a_full_answer(
    monkeypatch, rejected_by
) -> None:
    from app.modules.reporting.schemas import FinalAnalysisReport
    from app.modules.workflow.lifecycle.publication import decide_completion

    terminal = _stopped_for_budget(monkeypatch, rejected_by)["terminal_result"]
    report = FinalAnalysisReport.model_validate(
        {
            "executive_summary": "已完成。",
            "confirmed_facts": [
                {
                    "fact_id": "fact-1",
                    "statement": "销售额为 100。",
                    "data_evidence_ids": ["data-1"],
                }
            ],
            "data_evidence": [
                {
                    "evidence_id": "data-1",
                    "purpose": "销售额",
                    "columns": ["销售额"],
                    "rows": [[100]],
                }
            ],
        }
    )
    # Even a validated, completed-looking report is a partial answer.
    decision = decide_completion(
        final_answer="销售额为 100。",
        terminal_outcome=terminal.get("outcome"),
        terminal_reason=terminal.get("reason"),
        review_status="completed",
        report=report,
        company_id=1,
        deterministic_validation={"status": "passed"},
    )

    assert decision.task_status == "completed"
    assert decision.publication == "published_partial"
    assert decision.reason_code == "retry_budget_insufficient"


def test_router_still_retries_when_the_budget_fits(monkeypatch) -> None:
    from app.modules.workflow.orchestration.nodes import smart_router

    asked: list = []

    def fits(calls: dict, tokens: int) -> bool:
        asked.append((calls, tokens))
        return True

    monkeypatch.setattr(smart_router, "retry_round_fits", fits)
    result = smart_router_node(
        {
            "external_retry_count": 0,
            "loop_history": [],
            "plan": {"route": "hybrid"},
            **_REJECTED_ROUNDS["validation_failure"],
        }
    )

    assert result["routing_action"] == "replan"
    # A hybrid replan reruns every node, plus a plan, SQL and evidence review.
    assert asked == [
        (
            {"planner": 1, "data": 2, "knowledge": 2, "reviewer": 1},
            3 * 3000 + 2800 + 2 * 2900 + 2 * 2400 + 3200,
        )
    ]


def test_review_tokens_alone_can_block_a_retry(monkeypatch) -> None:
    from app.modules.workflow.orchestration.nodes import smart_router

    # retry_data on data_only: node calls need 2*2900 + 3200 = 9000 tokens,
    # which fit; its SQL and evidence reviews add 6000, which do not.
    monkeypatch.setattr(
        smart_router, "retry_round_fits", lambda calls, tokens: tokens <= 12000
    )
    result = smart_router_node(
        {
            "external_retry_count": 0,
            "loop_history": [],
            "plan": {"route": "data_only"},
            "data_result": {
                "status": "failed",
                "error_code": "business_db_execution_failed",
                "candidate": {"sql": "SELECT 1", "purpose": "查询销售额"},
            },
            "knowledge_result": {"status": "ready", "evidences": [{"chunk_id": 7}]},
            "review_result": {},
        }
    )

    assert result["loop_stop_reason"] == "retry_budget_insufficient"
    assert result["terminal_result"]["rejected_by"] == "retryable_data_failure"


def test_a_round_out_of_retries_never_publishes_as_completed() -> None:
    from app.modules.workflow.lifecycle.publication import decide_completion

    result = smart_router_node(
        {
            "external_retry_count": 2,
            "max_external_retries": 2,
            "loop_history": [],
            "plan": {"route": "hybrid"},
            **_REJECTED_ROUNDS["validation_failure"],
        }
    )
    terminal = result["terminal_result"]
    assert terminal["reason"] == "external_retry_budget_exhausted"
    assert terminal["rejected_by"] == "validation_failure"

    decision = decide_completion(
        final_answer="销售额为 100。",
        terminal_outcome=terminal.get("outcome"),
        terminal_reason=terminal.get("reason"),
        review_status="completed",
        report=None,
        company_id=1,
        deterministic_validation={"status": "passed"},
    )
    assert decision.task_status == "incomplete"


@pytest.mark.parametrize(
    "action, route, nodes",
    [
        ("replan", "data_only", {"planner", "data", "reviewer"}),
        ("replan", "knowledge_only", {"planner", "knowledge", "reviewer"}),
        ("replan", "hybrid", {"planner", "data", "knowledge", "reviewer"}),
        ("retry_data", "data_only", {"data", "reviewer"}),
        # Recovery from data drops knowledge_result, so hybrid reruns it.
        ("retry_data", "hybrid", {"data", "knowledge", "reviewer"}),
        ("retry_knowledge", "hybrid", {"knowledge", "reviewer"}),
        ("retry_reviewer", "hybrid", {"reviewer"}),
    ],
)
def test_round_calls_cover_only_the_nodes_the_retry_reruns(
    action, route, nodes
) -> None:
    from app.modules.workflow.orchestration.nodes.smart_router import _round_calls

    assert set(_round_calls(action, {"plan": {"route": route}})) == nodes


def test_failed_data_is_partial_only_when_reviewed_documents_remain() -> None:
    def outcome(route: str, findings: list[dict]) -> str:
        state = {
            "plan": {"route": route},
            "data_outcome": {"status": "failed"},
            "data_result": {"status": "failed"},
            "knowledge_result": {"status": "ready"},
            "review_result": {
                "report": {
                    "document_findings": findings,
                    "limitations": [{"code": "data_unavailable"}],
                }
            },
        }
        return smart_router_node(state)["terminal_result"]["outcome"]

    kept = [{"statement": "续约一年。"}]
    assert outcome("hybrid", kept) == "insufficient_evidence"
    assert outcome("hybrid", []) == "failed"
    assert outcome("data_only", kept) == "failed"
