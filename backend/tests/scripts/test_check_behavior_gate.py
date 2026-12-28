"""E10a: an evaluation that falls below its baseline fails the gate."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts/evaluation"))

from check_behavior_gate import (
    DEFAULT_BASELINE,
    EXTRACTORS,
    compare,
    main,
    plan_rules_counts,
    planner_route_counts,
    sql_results_counts,
)


def _planner(*actuals):
    return {
        "results": [
            {"actual": actual, "correct": actual == "analyze/data_only"}
            for actual in actuals
        ]
    }


def test_planner_counts_right_answers_and_errors():
    counts = planner_route_counts(_planner("analyze/data_only", "error", "x/y"))

    assert counts == {"cases": 3, "correct": 1, "errors": 1}


def test_a_drop_below_a_min_baseline_fails():
    problems = compare({"correct": 31}, {"min": {"correct": 32}})

    assert problems == ["correct: 31 < baseline 32"]


def test_a_rise_above_a_max_baseline_fails():
    problems = compare({"errors": 2}, {"max": {"errors": 1}})

    assert problems == ["errors: 2 > baseline 1"]


def test_an_equal_count_must_match_exactly():
    assert compare({"cases": 42}, {"equal": {"cases": 43}}) == [
        "cases: 42 != baseline 43"
    ]


def test_a_count_missing_from_the_report_fails():
    assert compare({}, {"min": {"correct": 1}}) == ["correct: missing from the report"]


def test_improvements_pass():
    assert (
        compare(
            {"correct": 40, "errors": 0}, {"min": {"correct": 32}, "max": {"errors": 1}}
        )
        == []
    )


def test_plan_rules_counts_each_rule_and_the_combined_route():
    report = {
        "rules": {
            "R2": {"hits": 3, "right": 2, "wrong": ["a"]},
            "R5": {"hits": 1, "right": 1, "wrong": []},
        },
        "comparison": {"with_rules": {"correct": 9}, "conflicts": []},
    }

    assert plan_rules_counts(report) == {
        "R2.right": 2,
        "R2.wrong": 1,
        "R5.right": 1,
        "R5.wrong": 0,
        "with_rules.correct": 9,
        "conflicts": 0,
    }


def test_sql_counts_a_wrong_number_let_through_separately_from_a_refusal():
    report = {
        "results": [
            {"verdict": "correct"},
            {"verdict": "correct_no_data"},
            {"verdict": "failed_metric_contract_insufficient"},
            {"verdict": "wrong_values"},
        ]
    }

    assert sql_results_counts(report) == {"cases": 4, "passed": 2, "released_wrong": 1}


def test_main_exits_1_on_regression_and_2_on_an_unreadable_report(tmp_path, capsys):
    baseline = tmp_path / "baseline.json"
    baseline.write_text(
        json.dumps({"components": {"planner_route": {"min": {"correct": 2}}}}),
        encoding="utf-8",
    )
    report = tmp_path / "planner.json"
    report.write_text(
        json.dumps(_planner("analyze/data_only", "error")), encoding="utf-8"
    )

    assert main(["planner_route", str(report), "--baseline", str(baseline)]) == 1
    assert "correct: 1 < baseline 2" in capsys.readouterr().out

    report.write_text("{}", encoding="utf-8")
    assert main(["planner_route", str(report), "--baseline", str(baseline)]) == 2


def test_the_checked_in_baseline_covers_every_component():
    baseline = json.loads(DEFAULT_BASELINE.read_text(encoding="utf-8"))

    assert set(baseline["components"]) == set(EXTRACTORS)
    for component in baseline["components"].values():
        assert component.get("min") or component.get("max")


def _policy(policy_id="paragraph_jieba_rrf_rerank_v1"):
    return {
        "policy_id": policy_id,
        "final": {"overall": {"cases": 4, "hit_at_1": 0.5, "hit_at_3": 0.75}},
        "candidates": {"overall": {"cases": 4, "hit_at_10": 1.0}},
        "answer_in_prompt": {"cases": 2, "rate": 0.5},
        "context_over_budget": 0,
        "version_traps": {
            "overall": {"right_version_first": 3, "wrong_version_above_right": 0}
        },
    }


def test_retrieval_counts_turn_rates_back_into_question_counts():
    from check_behavior_gate import retrieval_counts

    assert retrieval_counts({"policies": [_policy()]}) == {
        "cases": 4,
        "final.hit_at_1": 2,
        "final.hit_at_3": 3,
        "candidates.hit_at_10": 4,
        "answer_in_prompt": 1,
        "context_over_budget": 0,
        "traps.right_version_first": 3,
        "traps.wrong_version_above_right": 0,
    }


def test_retrieval_refuses_a_report_with_several_policies():
    import pytest
    from check_behavior_gate import retrieval_counts

    with pytest.raises(ValueError, match="exactly one"):
        retrieval_counts({"policies": [_policy(), _policy("other")]})


def test_long_conversation_counts_constraints_kept_errors_and_budget():
    from check_behavior_gate import long_conversation_counts

    def arm(*actions_passed):
        rows = [{"action": a, "passed": p} for a, p in actions_passed]
        return {
            "cases": len(rows),
            "passed": sum(p for _, p in actions_passed),
            "rows": rows,
        }

    report = {
        "with_conversation_state": arm(("analyze", True), ("planner_error", False)),
        "with_conversation_summary": arm(("analyze", True), ("analyze", True)),
        "summary_vs_state": {"gained": ["b"], "lost": []},
        "planner_over_budget": 0,
    }

    assert long_conversation_counts(report) == {
        "cases": 2,
        "state.passed": 1,
        "summary.passed": 2,
        "summary.lost": 0,
        "planner_errors": 1,
        "planner_over_budget": 0,
    }


def test_scoreboard_slices_gate_reports_pass_regress_and_unreadable(
    tmp_path, capsys
) -> None:
    base_report = {
        "gate_passed": True,
        "is_filtered": False,
        "gate_enforced": True,
        "overall_status": "passed",
        "regressed_slices": [],
        "mismatch_errors": [],
        "structural_anomalies": [],
        "safety": {
            "confirmed_leak_count": 0,
            "safety_pool_failure_count": 0,
            "invalid_safety_count": 0,
        },
        "slices": {
            "source_tag:database": {"candidate_mean": 40.0, "gate_status": "passed"}
        },
    }
    ok_path = tmp_path / "ok.slices.json"
    ok_path.write_text(json.dumps(base_report), encoding="utf-8")
    assert main(["scoreboard_slices", str(ok_path)]) == 0
    assert "scoreboard_slices: passed" in capsys.readouterr().out

    display_only = {**base_report, "gate_enforced": False}
    display_path = tmp_path / "display.slices.json"
    display_path.write_text(json.dumps(display_only), encoding="utf-8")
    assert main(["scoreboard_slices", str(display_path)]) == 0
    assert "只检查了安全题，常规切片没有和基线比较" in capsys.readouterr().out

    filtered_report = {**base_report, "is_filtered": True, "gate_enforced": False}
    filtered_path = tmp_path / "filtered.slices.json"
    filtered_path.write_text(json.dumps(filtered_report), encoding="utf-8")
    assert main(["scoreboard_slices", str(filtered_path)]) == 1
    assert "局部运行不能当发布门禁" in capsys.readouterr().out

    bad_report = {
        **base_report,
        "gate_passed": False,
        "overall_status": "regressed",
        "regressed_slices": ["source_tag:database"],
        "slices": {
            "source_tag:database": {"candidate_mean": 30.0, "gate_status": "regressed"}
        },
    }
    bad_path = tmp_path / "bad.slices.json"
    bad_path.write_text(json.dumps(bad_report), encoding="utf-8")
    assert main(["scoreboard_slices", str(bad_path)]) == 1

    broken_path = tmp_path / "broken.slices.json"
    broken_path.write_text("{}", encoding="utf-8")
    assert main(["scoreboard_slices", str(broken_path)]) == 2

    missing_flag = dict(base_report)
    missing_flag.pop("is_filtered")
    missing_path = tmp_path / "missing_flag.slices.json"
    missing_path.write_text(json.dumps(missing_flag), encoding="utf-8")
    assert main(["scoreboard_slices", str(missing_path)]) == 2
