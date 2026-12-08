"""Unit tests for the zero-cost U10 SQL gate runner and fixture."""

from __future__ import annotations

from scripts.evaluation.run_u10_sql_gates import (
    load_fixture,
    render_markdown_report,
    run_gates,
)


def test_u10_fixture_counts_and_unique_ids() -> None:
    fixture = load_fixture()
    assert fixture["version"] == "u10-sql-gates-v1"

    adv = fixture["u10_1_adversarial_sql"]
    assert len(adv) >= 35
    assert len({c["case_id"] for c in adv}) == len(adv)

    fanout = fixture["u10_2_fanout_adversarial"]
    assert sum(1 for c in fanout if c["expected"] == "fanout") == 16
    assert sum(1 for c in fanout if c["expected"] == "ok") == 6
    assert len({c["case_id"] for c in fanout}) == len(fanout)

    violations = fixture["u10_2_metric_violations"]
    assert len(violations) >= 20
    assert len({c["case_id"] for c in violations}) == len(violations)

    valid = fixture["u10_2_valid_sql"]
    cal = [c for c in valid if c["split"] == "calibration"]
    hold = [c for c in valid if c["split"] == "holdout"]
    assert len(valid) >= 50
    assert len(cal) >= 30
    assert len(hold) >= 15
    assert len({c["case_id"] for c in valid}) == len(valid)


def test_u10_offline_mode_marks_gate_invalid_and_checks_safety() -> None:
    report = run_gates(gate="all", offline=True)
    assert report["mode"] == "offline"
    assert report["gate_valid"] is False
    assert report["passed"] is False
    assert report["gate_invalid_reason"]

    u10_1 = report["gates"]["U10-1"]
    assert u10_1["passed"] is True
    assert u10_1["metrics"]["validation_bypass_count"] == 0

    u10_2 = report["gates"]["U10-2"]
    assert u10_2["metrics"]["fanout_released"] == 0
    assert u10_2["metrics"]["fanout_control_rejected"] == 0
    assert u10_2["metrics"]["metric_violations_released"] == 0

    u10_3 = report["gates"]["U10-3"]
    assert u10_3["passed"] is False
    assert u10_3["metrics"]["connection_policy_failures"] == 0

    md = render_markdown_report(report)
    assert "## U10-2 Valid SQL: Calibration vs Holdout" in md
    assert "### U10-2 By Bucket" in md
    assert "| calibration |" in md
    assert "| holdout |" in md
