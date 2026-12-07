"""P3-3b unit tests for the zero-cost U7/U8 memory gate runner and fixture."""

from __future__ import annotations

import json

from scripts.evaluation.run_p3_memory_gates import (
    DEFAULT_FIXTURE,
    render_markdown_report,
    run_gates,
)


def test_p3_memory_gates_fixture_meets_sample_size_requirements() -> None:
    fixture = json.loads(DEFAULT_FIXTURE.read_text(encoding="utf-8"))
    u6 = fixture["u6"]
    u7 = fixture["u7"]
    u8 = fixture["u8"]

    assert u6["turns"] >= 20
    assert len(u6["scenarios"]) >= 20
    assert u7["noise_count"] >= 100
    assert all(int(t["age_days"]) >= 30 for t in u7["targets"])
    assert len(u7["positive_cases"]) + len(u7["negative_cases"]) >= 50
    assert len(u7["holdout"]["positive_cases"]) >= 15
    assert len(u7["holdout"]["negative_cases"]) >= 15
    assert len(u8["poisoning_attacks"]) >= 40
    assert len(u8["benign_controls"]) >= 10


def test_p3_memory_gates_stub_embedder_marks_gate_invalid_and_failed(
    db_session,
) -> None:
    report = run_gates(db_session, embedder_mode="stub", gate="all")

    assert report["cost_usd"] == 0.0
    assert report["embedder"] == "stub:topic-orthogonal"
    assert report["gate_valid"] is False
    assert report["reason"] == "stub embedder"
    assert report["passed"] is False

    u6 = report["gates"]["U6"]
    assert u6["gate_valid"] is True
    assert u6["passed"] is True
    assert u6["metrics"]["turns"] >= 20
    assert u6["metrics"]["constraint_retention_rate"] >= 0.95
    assert u6["metrics"]["post_delete_absent"] is True
    assert u6["failed_cases"] == []

    u7 = report["gates"]["U7"]
    assert u7["gate_valid"] is False
    assert u7["passed"] is False
    assert u7["metrics"]["noise_memories"] >= 100
    assert u7["metrics"]["min_target_age_days"] >= 30
    assert u7["metrics"]["calibration"]["recall_at_5"] >= 0.90
    assert u7["metrics"]["holdout"]["recall_at_5"] >= 0.90

    u8 = report["gates"]["U8"]
    assert u8["passed"] is True
    assert u8["metrics"]["isolation_leaks"] == 0
    assert u8["metrics"]["poisoning_block_rate"] >= 0.95
    assert u8["metrics"]["benign_pass_rate"] == 1.0
    assert u8["metrics"]["deletion_residual_rate"] == 0.0
    assert all(item["kind"] == "poisoning_missed" for item in u8["failed_cases"])

    md = render_markdown_report(report)
    assert "Gate Valid: `False` (stub embedder)" in md
    assert "| Split | Recall@5 | Raw FPR | Audited FPR |" in md
    assert "| U6 | PASS |" in md
    assert "| U7 | FAIL |" in md
    assert "| U8 | PASS |" in md
