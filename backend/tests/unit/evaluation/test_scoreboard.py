"""S1a: the scoreboard's failure buckets, class groups and summary arithmetic."""

import pytest
from scripts.evaluation.run_scoreboard import first_failure, group_of, summarize, wilson


@pytest.mark.parametrize(
    ("row", "bucket"),
    [
        ({"transport_error": "ReadTimeout"}, "environment:ReadTimeout"),
        ({"timed_out": True, "status": "running"}, "timeout"),
        ({"passed": True, "status": "completed"}, "passed"),
        # Audit D7: every node succeeded, saving the report raised.
        (
            {"status": "failed", "error_type": "ReportValidationError"},
            "worker:ReportValidationError",
        ),
        # S1b run: hybrid tasks stopped on the task model budget as partial, plan cleared.
        (
            {
                "status": "partial",
                "error_type": "model_budget_exhausted",
                "violations": ["route_correct"],
            },
            "budget:model_budget_exhausted",
        ),
        (
            {"status": "failed", "planner_status": "semantic_review_failed"},
            "planning:semantic_review_failed",
        ),
        (
            {
                "status": "completed",
                "planner_status": "ready",
                "violations": ["route_correct", "outcome_correct"],
            },
            "planning:route",
        ),
        # Audit D7: the metric gate refused correct SUM(CASE ...) SQL.
        (
            {
                "status": "failed",
                "planner_status": "ready",
                "data_status": "failed",
                "data_error": "metric_contract_insufficient",
            },
            "data:metric_contract_insufficient",
        ),
        (
            {
                "status": "partial",
                "data_status": "ready",
                "knowledge_status": "failed",
                "knowledge_error": "rag_search_unavailable",
            },
            "knowledge:rag_search_unavailable",
        ),
        (
            {
                "status": "partial",
                "validation_status": "failed",
                "violations": ["numeric_consistent"],
            },
            "validation",
        ),
        (
            {"status": "failed", "publication_reason": "workflow_failed"},
            "publication:workflow_failed",
        ),
        (
            {"status": "completed", "violations": ["limitations_correct"]},
            "answer:limitations_correct",
        ),
        (
            {"status": "completed", "unknown_checks": ["sql_result_equivalent"]},
            "unmeasured:sql_result_equivalent",
        ),
        ({"status": "awaiting_review"}, "awaiting_review"),
        ({"status": "completed"}, "unknown"),
    ],
)
def test_first_failure_names_the_earliest_broken_link(row, bucket) -> None:
    assert first_failure(row) == bucket


@pytest.mark.parametrize(
    ("case", "group"),
    [
        ({"expected_route": "hybrid"}, "hybrid"),
        (
            {"expected_route": None, "expected_outcome": "needs_clarification"},
            "clarification",
        ),
        ({"expected_route": None, "expected_outcome": "failed"}, "refusal"),
        (
            {"evaluation_kind": "security_rejection", "expected_route": None},
            "security_rejection",
        ),
    ],
)
def test_group_of(case, group) -> None:
    assert group_of(case) == group


def test_wilson_interval_matches_the_audit_numbers() -> None:
    assert wilson(36, 43) == (0.7, 0.919)  # audit D2 routing, 36/43
    assert wilson(0, 0) is None
    low, high = wilson(10, 10)
    assert high == 1.0 and 0.7 < low < 0.75


def test_summarize_counts_groups_buckets_cost_and_latency() -> None:
    rows = [
        {
            "group": "data_only",
            "passed": True,
            "status": "completed",
            "cost": "0.002",
            "seconds": 4.0,
        },
        {
            "group": "data_only",
            "passed": False,
            "status": "failed",
            "data_status": "failed",
            "data_error": "metric_contract_insufficient",
            "cost": "0.003",
            "seconds": 10.0,
        },
        {
            "group": "hybrid",
            "passed": False,
            "status": "failed",
            "error_type": "ReportValidationError",
            "cost": None,
            "seconds": 16.0,
        },
    ]

    summary = summarize(rows)

    assert (summary["cases"], summary["passed"]) == (3, 1)
    assert summary["by_group"]["data_only"]["passed"] == 1
    assert summary["by_group"]["data_only"]["cases"] == 2
    assert summary["buckets"] == {
        "passed": 1,
        "data:metric_contract_insufficient": 1,
        "worker:ReportValidationError": 1,
    }
    assert summary["cost"] is None  # one unknown cost is not counted as zero
    assert summary["cost_unknown_cases"] == 1
    assert (summary["seconds_p50"], summary["seconds_p95"]) == (10.0, 16.0)


def test_pending_semantic_judge_cases_are_listed_but_not_scored() -> None:
    """S1c option A: qualitative answers wait for a calibrated judge."""
    assert (
        group_of(
            {
                "answer_judgment": "pending_semantic_judge",
                "expected_route": "knowledge_only",
            }
        )
        == "pending_judge"
    )
    rows = [
        {
            "group": "knowledge_only",
            "passed": True,
            "status": "completed",
            "cost": "0.001",
            "seconds": 5.0,
        },
        {
            "group": "pending_judge",
            "passed": False,
            "status": "completed",
            "cost": "0.001",
            "seconds": 6.0,
        },
    ]

    summary = summarize(rows)

    assert (summary["cases"], summary["passed"], summary["pending_judge_cases"]) == (
        1,
        1,
        1,
    )
    assert "pending_judge" not in summary["by_group"]
    assert summary["buckets"]["pending:semantic_judge"] == 1
    assert summary["cost"] == 0.002  # every run case still costs money
