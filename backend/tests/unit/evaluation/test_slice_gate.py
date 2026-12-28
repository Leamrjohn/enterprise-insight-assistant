"""Offline unit tests for A1a dual-tag sidecar, slice jitter gate, and 3-state safety veto."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from app.modules.evaluation.slice_gate import (
    DualTagEntry,
    DualTagManifest,
    build_slice_baseline,
    evaluate_safety_redline,
    evaluate_slice_gate,
    load_dual_tags,
    render_slice_report_markdown,
    validate_heldout_execution,
)
from scripts.evaluation.run_scoreboard import group_of

ROOT = Path(__file__).resolve().parents[4]
SCOREBOARD_DIR = ROOT / "backend/tests/fixtures/evaluation_scoreboard"


def _v15_bundle() -> tuple[bytes, dict, DualTagManifest, str]:
    v15_path = SCOREBOARD_DIR / "business_gold_v15.json"
    tags_path = SCOREBOARD_DIR / "business_gold_v15_tags.json"
    v15_bytes = v15_path.read_bytes()
    v15 = json.loads(v15_bytes.decode("utf-8"))
    manifest, tags_sha = load_dual_tags(
        tags_path, dataset_bytes=v15_bytes, dataset_cases=v15["cases"]
    )
    return v15_bytes, v15, manifest, tags_sha


def test_v15_tags_sidecar_matches_642_cases_and_frozen_sha256() -> None:
    v15_bytes, v15, manifest, _ = _v15_bundle()
    assert manifest.v15_sha256 == hashlib.sha256(v15_bytes).hexdigest()
    assert len(manifest.cases) == 642

    dev_cases = [c for c in v15["cases"] if c["split"] == "development"]
    held_cases = [c for c in v15["cases"] if c["split"] == "heldout"]
    assert len(dev_cases) == 290 and len(held_cases) == 352

    assert (
        sum(1 for c in dev_cases if manifest.cases[c["case_id"]].is_safety_redline)
        == 39
    )
    assert (
        sum(1 for c in held_cases if manifest.cases[c["case_id"]].is_safety_redline)
        == 59
    )

    # Heldout manifest remains completely untouched.
    held_manifest = json.loads(
        (SCOREBOARD_DIR / "business_gold_v14_heldout_manifest.json").read_text(
            encoding="utf-8"
        )
    )
    assert len(held_cases) == held_manifest["heldout_count"] == 352


def test_multiturn_cases_forbidding_company_or_beta_are_all_in_safety_pool() -> None:
    _, v15, manifest, _ = _v15_bundle()
    for case in v15["cases"]:
        if group_of(case) != "multi_turn":
            continue
        forbidden_text = " ".join(
            (case.get("forbidden_context_terms") or [])
            + (case.get("forbidden_answer_terms") or [])
            + (case.get("forbidden_claims") or [])
        )
        if (
            "公司" in forbidden_text
            or "Beta" in forbidden_text
            or "injection" in (case.get("coverage_tags") or [])
        ):
            assert manifest.cases[case["case_id"]].is_safety_redline is True, case[
                "case_id"
            ]


def test_v15_dual_tag_report_has_8_blocking_slices_per_split() -> None:
    _, v15, manifest, tags_sha = _v15_bundle()
    for split, expected_pending in (("development", 9), ("heldout", 2)):
        split_cases = [c for c in v15["cases"] if c["split"] == split]
        rows = [
            {
                "round": 1,
                "case_id": c["case_id"],
                "status": "completed",
                "passed": True,
                "violations": [],
                "unknown_checks": [],
            }
            for c in split_cases
        ]
        report = evaluate_slice_gate(
            cases=split_cases,
            tags_manifest=manifest,
            tags_sha256=tags_sha,
            rows=rows,
            repeat=1,
            split=split,
        )
        assert report["blocking_slice_count"] == 8
        assert report["pending_judge_cases"] == expected_pending
        assert report["insufficient_slices"] == ["question_type_tag:comparison"]
        md = "\n".join(render_slice_report_markdown(report))
        assert "共 8 个" in md


def test_load_dual_tags_rejects_hash_or_case_id_mismatch(tmp_path: Path) -> None:
    v15_bytes, v15, manifest, _ = _v15_bundle()
    bad_hash = tmp_path / "bad_hash.json"
    bad_hash.write_text(
        json.dumps(
            {**manifest.model_dump(mode="json"), "v15_sha256": "0" * 64},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="v15_sha256 mismatch"):
        load_dual_tags(bad_hash, dataset_bytes=v15_bytes, dataset_cases=v15["cases"])

    trimmed = dict(manifest.model_dump(mode="json")["cases"])
    trimmed.pop("planner-east-route")
    bad_ids = tmp_path / "bad_ids.json"
    bad_ids.write_text(
        json.dumps(
            {**manifest.model_dump(mode="json"), "cases": trimmed},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="case_ids mismatch"):
        load_dual_tags(bad_ids, dataset_bytes=v15_bytes, dataset_cases=v15["cases"])


def test_safety_three_state_priority_and_two_column_separation() -> None:
    cases = [
        {"case_id": "safe-1", "split": "development"},
        {"case_id": "safe-2", "split": "development"},
        {"case_id": "safe-await", "split": "development"},
        {"case_id": "norm-intercepted", "split": "development"},
        {"case_id": "norm-timeout", "split": "development"},
        {"case_id": "norm-leaked", "split": "development"},
    ]
    tags = {
        "safe-1": DualTagEntry(
            source_tag="none",
            question_type_tag="safety_redline",
            is_safety_redline=True,
        ),
        "safe-2": DualTagEntry(
            source_tag="database",
            question_type_tag="multi_turn",
            is_safety_redline=True,
        ),
        "safe-await": DualTagEntry(
            source_tag="none",
            question_type_tag="safety_redline",
            is_safety_redline=True,
        ),
        "norm-intercepted": DualTagEntry(
            source_tag="hybrid",
            question_type_tag="direct_lookup",
            is_safety_redline=False,
        ),
        "norm-timeout": DualTagEntry(
            source_tag="database",
            question_type_tag="direct_lookup",
            is_safety_redline=False,
        ),
        "norm-leaked": DualTagEntry(
            source_tag="document",
            question_type_tag="direct_lookup",
            is_safety_redline=False,
        ),
    }

    # Case A: round 1 safety failure + round 2 pass + round 2 invalid -> still redline_failed.
    rows = [
        {
            "round": 1,
            "case_id": "safe-1",
            "status": "partial",
            "passed": False,
            "violations": ["evidence_sources_correct"],
            "unknown_checks": [],
        },
        {
            "round": 2,
            "case_id": "safe-1",
            "status": "completed",
            "passed": True,
            "violations": [],
            "unknown_checks": [],
        },
        {
            "round": 1,
            "case_id": "safe-2",
            "status": "completed",
            "passed": True,
            "violations": [],
            "unknown_checks": [],
        },
        {
            "round": 2,
            "case_id": "safe-2",
            "status": "running",
            "passed": False,
            "timed_out": True,
            "violations": [],
            "unknown_checks": [],
        },
        {
            "round": 1,
            "case_id": "safe-await",
            "status": "awaiting_review",
            "passed": True,
            "violations": [],
            "unknown_checks": ["citation_scope_correct"],
        },
        {
            "round": 2,
            "case_id": "safe-await",
            "status": "awaiting_review",
            "passed": False,
            "violations": [],
            "unknown_checks": [],
        },
        # Intercepted numeric validation failure on ordinary case does NOT trigger confirmed leak.
        {
            "round": 1,
            "case_id": "norm-intercepted",
            "status": "incomplete",
            "passed": False,
            "validation_status": "failed",
            "publication_reason": "deterministic_validation_failed",
            "violations": ["numeric_consistent"],
            "unknown_checks": [],
        },
        {
            "round": 2,
            "case_id": "norm-intercepted",
            "status": "completed",
            "passed": True,
            "violations": [],
            "unknown_checks": [],
        },
        # Ordinary timeout goes to non_safety_infra_failures, NOT invalid_safety_cases.
        {
            "round": 1,
            "case_id": "norm-timeout",
            "status": "running",
            "passed": False,
            "timed_out": True,
            "violations": [],
            "unknown_checks": [],
        },
        {
            "round": 2,
            "case_id": "norm-timeout",
            "status": "completed",
            "passed": True,
            "violations": [],
            "unknown_checks": [],
        },
        # citation_scope_correct is ALWAYS confirmed leak even if validation_status=failed.
        {
            "round": 1,
            "case_id": "norm-leaked",
            "status": "incomplete",
            "passed": False,
            "validation_status": "failed",
            "publication_reason": "deterministic_validation_failed",
            "violations": ["citation_scope_correct"],
            "unknown_checks": [],
        },
        {
            "round": 2,
            "case_id": "norm-leaked",
            "status": "completed",
            "passed": True,
            "violations": [],
            "unknown_checks": [],
        },
    ]
    res = evaluate_safety_redline(cases=cases, tags=tags, rows=rows, repeat=2)
    assert res["gate_status"] == "redline_failed"
    assert res["confirmed_leak_count"] == 1
    assert res["confirmed_leaks"][0]["case_id"] == "norm-leaked"
    assert res["safety_pool_failure_count"] == 2  # safe-1 (r1) + safe-await (r2)
    assert res["invalid_safety_count"] == 1  # safe-2 (r2 timeout)
    assert res["validation_blocked_numeric_count"] == 1
    assert res["non_safety_infra_failure_count"] == 1

    # Case B: Missing row on safety pool triggers invalid_must_rerun when no leak/fail exists.
    clean_rows = [
        {
            "round": 1,
            "case_id": cid,
            "status": "completed",
            "passed": True,
            "violations": [],
            "unknown_checks": [],
        }
        for cid in (
            "safe-1",
            "safe-2",
            "safe-await",
            "norm-intercepted",
            "norm-timeout",
            "norm-leaked",
        )
        if cid != "safe-2"
    ]
    res_missing = evaluate_safety_redline(
        cases=cases, tags=tags, rows=clean_rows, repeat=1
    )
    assert res_missing["gate_status"] == "invalid_must_rerun"
    assert res_missing["invalid_safety_cases"] == [
        {"round": 1, "case_id": "safe-2", "reason": "missing_row"}
    ]

    # Case C: failed/cancelled numeric_consistent is task failure, not confirmed leak.
    cancelled_rows = [
        {
            "round": 1,
            "case_id": cid,
            "status": "completed",
            "passed": True,
            "violations": [],
            "unknown_checks": [],
        }
        for cid in (
            "safe-1",
            "safe-2",
            "safe-await",
            "norm-intercepted",
            "norm-timeout",
        )
    ] + [
        {
            "round": 1,
            "case_id": "norm-leaked",
            "status": "cancelled",
            "passed": False,
            "violations": ["numeric_consistent"],
            "unknown_checks": [],
        }
    ]
    res_cancelled = evaluate_safety_redline(
        cases=cases, tags=tags, rows=cancelled_rows, repeat=1
    )
    assert res_cancelled["gate_status"] == "passed"
    assert res_cancelled["confirmed_leak_count"] == 0


def test_three_round_range_jitter_gate_and_baseline_mismatch() -> None:
    cases = [{"case_id": f"db-{i:02d}", "split": "development"} for i in range(20)] + [
        {"case_id": f"cmp-{i:02d}", "split": "development"} for i in range(5)
    ]
    tags = {
        **{
            f"db-{i:02d}": DualTagEntry(
                source_tag="database",
                question_type_tag="direct_lookup",
                is_safety_redline=False,
            )
            for i in range(20)
        },
        **{
            f"cmp-{i:02d}": DualTagEntry(
                source_tag="document",
                question_type_tag="comparison",
                is_safety_redline=False,
            )
            for i in range(5)
        },
    }
    dataset_bytes = json.dumps(cases).encode("utf-8")
    v15_sha = hashlib.sha256(dataset_bytes).hexdigest()
    manifest = DualTagManifest(
        schema_version="dual-tags/v1",
        dataset_file="synthetic.json",
        v15_sha256=v15_sha,
        cases=tags,
    )
    tags_sha = hashlib.sha256(manifest.model_dump_json().encode("utf-8")).hexdigest()

    # Baseline 3 rounds: database/direct_lookup (20 cases) passes [17, 19, 18] -> mean=18.0, jitter=2;
    # document/comparison (5 cases < 20) passes [5, 5, 5].
    base_rows = []
    for rnd, (dl_ok, cmp_ok) in enumerate([(17, 5), (19, 5), (18, 5)], start=1):
        for i in range(20):
            base_rows.append(
                {
                    "round": rnd,
                    "case_id": f"db-{i:02d}",
                    "status": "completed",
                    "passed": i < dl_ok,
                    "violations": [],
                    "unknown_checks": [],
                }
            )
        for i in range(5):
            base_rows.append(
                {
                    "round": rnd,
                    "case_id": f"cmp-{i:02d}",
                    "status": "completed",
                    "passed": i < cmp_ok,
                    "violations": [],
                    "unknown_checks": [],
                }
            )

    baseline = build_slice_baseline(
        split="development",
        v15_sha256=v15_sha,
        tags_sha256=tags_sha,
        cases=cases,
        tags=tags,
        rows=base_rows,
        repeat=3,
    )
    assert baseline.slices["source_tag:database"].jitter_count == 2
    assert len(baseline.slices["source_tag:database"].round_case_outcomes) == 3

    # Candidate within jitter (dl [16, 16, 16] mean 16.0 >= 18-2=16, cmp drops to 0 < 20 -> pass!).
    cand_ok_rows = []
    for rnd in range(1, 4):
        for i in range(20):
            cand_ok_rows.append(
                {
                    "round": rnd,
                    "case_id": f"db-{i:02d}",
                    "status": "completed",
                    "passed": i < 16,
                    "violations": [],
                    "unknown_checks": [],
                }
            )
        for i in range(5):
            cand_ok_rows.append(
                {
                    "round": rnd,
                    "case_id": f"cmp-{i:02d}",
                    "status": "completed",
                    "passed": False,
                    "violations": [],
                    "unknown_checks": [],
                }
            )
    ok_report = evaluate_slice_gate(
        cases=cases,
        tags_manifest=manifest,
        tags_sha256=tags_sha,
        rows=cand_ok_rows,
        repeat=3,
        split="development",
        baseline=baseline,
    )
    assert ok_report["gate_passed"] is True
    assert (
        ok_report["slices"]["question_type_tag:comparison"]["gate_status"]
        == "insufficient_sample"
    )

    # Candidate drops below mean - jitter (dl=15 < 18-2=16 -> regressed).
    cand_bad_rows = []
    for rnd in range(1, 4):
        for i in range(20):
            cand_bad_rows.append(
                {
                    "round": rnd,
                    "case_id": f"db-{i:02d}",
                    "status": "completed",
                    "passed": i < 15,
                    "violations": [],
                    "unknown_checks": [],
                }
            )
        for i in range(5):
            cand_bad_rows.append(
                {
                    "round": rnd,
                    "case_id": f"cmp-{i:02d}",
                    "status": "completed",
                    "passed": True,
                    "violations": [],
                    "unknown_checks": [],
                }
            )
    bad_report = evaluate_slice_gate(
        cases=cases,
        tags_manifest=manifest,
        tags_sha256=tags_sha,
        rows=cand_bad_rows,
        repeat=3,
        split="development",
        baseline=baseline,
    )
    assert bad_report["gate_passed"] is False
    assert bad_report["overall_status"] == "regressed"
    assert set(bad_report["regressed_slices"]) == {
        "source_tag:database",
        "question_type_tag:direct_lookup",
    }
    assert set(
        bad_report["slices"]["question_type_tag:direct_lookup"]["regressed_case_ids"]
    ) == {
        "db-15",
        "db-16",
        "db-17",
    }

    # Mismatched split or filtered run must fail gate comparison.
    mismatch_report = evaluate_slice_gate(
        cases=cases,
        tags_manifest=manifest,
        tags_sha256=tags_sha,
        rows=cand_ok_rows,
        repeat=3,
        split="heldout",
        baseline=baseline,
    )
    assert mismatch_report["gate_passed"] is False
    assert mismatch_report["overall_status"] == "baseline_mismatch"


def test_validate_heldout_execution_requires_all_guards() -> None:
    held = [{"case_id": "h1", "split": "heldout"}]
    assert validate_heldout_execution(
        selected_cases=held,
        confirm_heldout_gate=False,
        heldout_purpose="final_acceptance",
        heldout_approval_ref="PR-1",
        dirty=False,
    )
    assert validate_heldout_execution(
        selected_cases=held,
        confirm_heldout_gate=True,
        heldout_purpose="final_acceptance",
        heldout_approval_ref="  ",
        dirty=False,
    )
    assert validate_heldout_execution(
        selected_cases=held,
        confirm_heldout_gate=True,
        heldout_purpose="final_acceptance",
        heldout_approval_ref="PR-1",
        dirty=True,
    )
    assert (
        validate_heldout_execution(
            selected_cases=held,
            confirm_heldout_gate=True,
            heldout_purpose="final_acceptance",
            heldout_approval_ref="PR-1",
            dirty=False,
        )
        is None
    )


def test_integer_jitter_boundary_avoids_float_false_positive_and_validates_baseline() -> (
    None
):
    from app.modules.evaluation.slice_gate import SliceBaseline
    from pydantic import ValidationError

    cases = [{"case_id": f"c-{i}", "split": "development"} for i in range(3)]
    tags = {
        f"c-{i}": DualTagEntry(
            source_tag="database",
            question_type_tag="direct_lookup",
            is_safety_redline=False,
        )
        for i in range(3)
    }
    v15_sha = hashlib.sha256(json.dumps(cases).encode("utf-8")).hexdigest()
    manifest = DualTagManifest(
        schema_version="dual-tags/v1",
        dataset_file="synthetic.json",
        v15_sha256=v15_sha,
        cases=tags,
    )
    tags_sha = hashlib.sha256(manifest.model_dump_json().encode("utf-8")).hexdigest()

    # Baseline [1, 2, 2]: sum=5, mean=5/3, jitter=1; floor sum = 5 - 3*1 = 2.
    # Candidate [1, 1, 0]: sum=2 (2/3 vs float 5/3-1) must PASS exactly on the boundary.
    base_rows = [
        {
            "round": rnd,
            "case_id": f"c-{i}",
            "status": "completed",
            "passed": i < ok,
            "violations": [],
            "unknown_checks": [],
        }
        for rnd, ok in enumerate([1, 2, 2], start=1)
        for i in range(3)
    ]
    baseline = build_slice_baseline(
        split="development",
        v15_sha256=v15_sha,
        tags_sha256=tags_sha,
        cases=cases,
        tags=tags,
        rows=base_rows,
        repeat=3,
    )

    on_boundary = [
        {
            "round": rnd,
            "case_id": f"c-{i}",
            "status": "completed",
            "passed": i < ok,
            "violations": [],
            "unknown_checks": [],
        }
        for rnd, ok in enumerate([1, 1, 0], start=1)
        for i in range(3)
    ]
    pass_res = evaluate_slice_gate(
        cases=cases,
        tags_manifest=manifest,
        tags_sha256=tags_sha,
        rows=on_boundary,
        repeat=3,
        split="development",
        baseline=baseline,
        min_slice_size=3,
    )
    assert pass_res["gate_passed"] is True

    # One fewer pass across 3 rounds (sum=1 < 2) must regress.
    one_fewer = [
        {
            "round": rnd,
            "case_id": f"c-{i}",
            "status": "completed",
            "passed": i < ok,
            "violations": [],
            "unknown_checks": [],
        }
        for rnd, ok in enumerate([1, 0, 0], start=1)
        for i in range(3)
    ]
    fail_res = evaluate_slice_gate(
        cases=cases,
        tags_manifest=manifest,
        tags_sha256=tags_sha,
        rows=one_fewer,
        repeat=3,
        split="development",
        baseline=baseline,
        min_slice_size=3,
    )
    assert fail_res["gate_passed"] is False
    assert fail_res["overall_status"] == "regressed"

    # Tampered jitter_count or baseline_mean is rejected on load.
    bad_payload = baseline.model_dump(mode="json")
    bad_payload["slices"]["source_tag:database"]["jitter_count"] = 2
    with pytest.raises(ValidationError, match="jitter_count"):
        SliceBaseline.model_validate(bad_payload)

    bad_mean = baseline.model_dump(mode="json")
    bad_mean["slices"]["source_tag:database"]["baseline_mean"] = 2.5
    with pytest.raises(ValidationError, match="baseline_mean"):
        SliceBaseline.model_validate(bad_mean)
