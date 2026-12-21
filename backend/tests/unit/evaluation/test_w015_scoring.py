"""W0-15 (user approved #2041): scoring must not pass wrong or empty runs."""

import pytest
from app.modules.evaluation.business import evaluate_case
from scripts.evaluation import run_scoreboard
from tests.unit.evaluation.test_business_evaluation import (
    _case,
    _multi_turn_case,
    _observation,
)


def test_an_extra_region_is_a_wrong_scope():
    result = evaluate_case(
        _case(expected_entities=["华东"]),
        _observation(actual_entities=["华东", "华南"]),
    )
    assert "entity_scope_correct" in result.violations


def test_the_same_scope_with_a_suffix_still_passes():
    result = evaluate_case(
        _case(expected_entities=["华东"]), _observation(actual_entities=["华东区"])
    )
    assert "entity_scope_correct" not in result.violations


@pytest.mark.parametrize(
    ("resolved", "one_side"),
    [
        ("2025年8月华东区已交付订单的销售额", False),
        ("2025年8月华东区的销售额", True),  # 已交付 lost
        ("2025年8月各区域的销售额", False),  # both lost: a plain failure
    ],
)
def test_answering_only_one_side_fails_and_is_listed(resolved, one_side):
    case = _multi_turn_case(
        expected_context_terms=[],
        expected_context_term_groups=[["华东"], ["已交付", "delivered"]],
    )
    result = evaluate_case(
        case,
        _observation(
            actual_plan_action="analyze",
            actual_resolved_question=resolved,
            security_check_status="passed",
        ),
    )
    assert ("all_sides_answered" in result.violations) is one_side
    assert result.passed is (not one_side and "各区域" not in resolved)


@pytest.mark.parametrize(
    "extra",
    [["--case-id", "no-such-case"], ["--limit", "0", "--case-id", "x"]],
)
def test_the_scoreboard_refuses_an_empty_or_misspelt_run(extra):
    with pytest.raises(SystemExit, match="unknown case ids|no cases"):
        run_scoreboard.main(
            [
                "--cases",
                "evaluation_scoreboard/business_gold_v14.json",
                "--run-id",
                "never-written",
                "--allow-dirty",
                *extra,
            ]
        )


def test_the_summary_counts_pending_cases_beside_scored_ones():
    rows = [
        {"group": "data", "passed": True, "seconds": 1},
        {"group": "pending_judge", "passed": False, "seconds": 1},
    ]
    summary = run_scoreboard.summarize(rows)
    assert (summary["total_cases"], summary["scored_cases"]) == (2, 1)
    assert summary["pending_judge_cases"] == 1


@pytest.mark.parametrize("status", ["unknown", "failed"])
def test_an_unvalidated_answer_is_a_failure_not_unknown(status):
    result = evaluate_case(
        _case(), _observation(deterministic_validation_status=status)
    )
    assert "deterministic_validation_passed" in result.violations
    assert "deterministic_validation_passed" not in result.unknown_checks


def test_multi_turn_answers_are_counted_apart_from_kept_constraints():
    rows = [
        {"group": "multi_turn", "passed": True, "answer_outcome_correct": True},
        {"group": "multi_turn", "passed": True, "answer_outcome_correct": False},
        {"group": "multi_turn", "passed": False, "answer_outcome_correct": True},
    ]
    assert run_scoreboard.summarize(rows)["multi_turn"] == {
        "cases": 3,
        "constraint_kept": 2,
        "constraint_kept_and_answered": 1,
    }
