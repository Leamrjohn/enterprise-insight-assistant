"""Offline unit tests for Batch A1c model drift & 20-case judge calibration tools."""

from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[4]
if str(ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(ROOT / "backend"))

from scripts.evaluation.drift_and_calibration import (
    CalibrationDataError,
    build_calibration_export,
    compare_runs_drift,
    extract_case_criteria,
    load_run_snapshot,
    render_calibration_markdown,
    render_drift_markdown,
    score_calibration_records,
    select_calibration_cases,
)
from scripts.evaluation.eval_cost_probe import load_anchor_manifest
from scripts.evaluation.run_scoreboard import group_of


def _make_probe_snapshot(run_id: str, rows: list[dict]) -> dict:
    return {
        "source_kind": "eval_probe_json",
        "run_id": run_id,
        "identity": {"run_id": run_id},
        "rows": rows,
    }


def test_compare_runs_drift_detects_rate_model_shift_and_regressions() -> None:
    fixtures = ROOT / "backend/tests/fixtures/evaluation_scoreboard"
    anchor_ids = load_anchor_manifest(fixtures / "drift_anchor_v1.json")["case_ids"]

    base_rows = [
        {
            "case_id": cid,
            "group": "data_only" if i < 18 else "pending_judge",
            "passed": i not in (3, 4),
            "first_failure": "passed" if i not in (3, 4) else "data:timeout",
            "violations": [] if i not in (3, 4) else ["sql_result_equivalent"],
            "served_models": ["deepseek-chat-2026-10"],
        }
        for i, cid in enumerate(anchor_ids)
    ]
    # Candidate: case 0 regresses, case 3 recovers, case 4 stays failing, case 19 unexecuted (budget stop)
    cand_rows = []
    for i, cid in enumerate(anchor_ids[:-1]):
        if i == 0:
            passed, ff, viol = False, "planning:route", ["route_correct"]
        elif i == 3:
            passed, ff, viol = True, "passed", []
        elif i == 4:
            passed, ff, viol = False, "validation", ["numeric_consistent"]
        else:
            passed, ff, viol = True, "passed", []
        cand_rows.append(
            {
                "case_id": cid,
                "group": "data_only" if i < 18 else "pending_judge",
                "passed": passed,
                "first_failure": ff,
                "violations": viol,
                "served_models": ["deepseek-chat-2026-12"],
            }
        )

    report = compare_runs_drift(
        _make_probe_snapshot("probe-base", base_rows),
        _make_probe_snapshot("probe-cand", cand_rows),
        anchor_case_ids=anchor_ids,
    )
    assert report["baseline_summary"]["passed"] == 16
    assert report["baseline_summary"]["scored"] == 18
    assert report["candidate_summary"]["passed"] == 16
    assert report["candidate_summary"]["scored"] == 18
    assert [r["case_id"] for r in report["regressed"]] == [anchor_ids[0]]
    assert [r["case_id"] for r in report["recovered"]] == [anchor_ids[3]]
    assert [r["case_id"] for r in report["still_failing"]] == [anchor_ids[4]]
    assert report["not_executed"] == [
        {"case_id": anchor_ids[-1], "missing_in": "candidate"}
    ]
    assert len(report["served_model_changes"]) == 19
    assert report["served_model_counts"]["baseline"] == {"deepseek-chat-2026-10": 20}
    assert report["served_model_counts"]["candidate"] == {"deepseek-chat-2026-12": 19}

    md = render_drift_markdown(report)
    assert anchor_ids[0] in md
    assert "deepseek-chat-2026-12" in md


def test_load_run_snapshot_supports_scoreboard_jsonl_and_traces_dir(
    tmp_path: Path,
) -> None:
    jsonl_path = tmp_path / "sb.jsonl"
    jsonl_path.write_text(
        "\n".join(
            [
                json.dumps({"event": "identity", "run_id": "sb-1"}),
                json.dumps(
                    {
                        "event": "result",
                        "case_id": "c1",
                        "task_id": 77,
                        "group": "data_only",
                        "passed": True,
                        "first_failure": "passed",
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    traces_dir = tmp_path / "traces"
    traces_dir.mkdir()
    (traces_dir / "77.json").write_text(
        json.dumps(
            {
                "task": {"id": 77},
                "model_calls": [
                    {"served_model": "MiniMax-M3.1-Flash"},
                    {"served_model": "MiniMax-M3.1-Flash"},
                ],
            }
        ),
        encoding="utf-8",
    )
    snap = load_run_snapshot(jsonl_path, traces_dir=traces_dir)
    assert snap["run_id"] == "sb-1"
    assert snap["rows"][0]["served_models"] == ["MiniMax-M3.1-Flash"]
    assert snap["rows"][0]["served_model_source"] == "trace_dir"


def test_select_calibration_cases_9_plus_11_from_business_gold_v15() -> None:
    dataset = json.loads(
        (
            ROOT / "backend/tests/fixtures/evaluation_scoreboard/business_gold_v15.json"
        ).read_bytes()
    )
    selected, notes = select_calibration_cases(dataset["cases"])
    assert len(selected) == 20
    assert len({c["case_id"] for c in selected}) == 20
    assert all(c["split"] == "development" for c in selected)

    pending = [
        c for c in selected if c.get("answer_judgment") == "pending_semantic_judge"
    ]
    supp = [c for c in selected if c.get("answer_judgment") != "pending_semantic_judge"]
    assert len(pending) == 9
    assert len(supp) == 11
    supp_groups = [group_of(c) for c in supp]
    assert supp_groups.count("knowledge_only") == 5
    assert supp_groups.count("hybrid") == 4
    assert supp_groups.count("out_of_scope") == 2
    assert notes == []

    # Determinism check across repeated runs
    selected_again, _ = select_calibration_cases(dataset["cases"])
    assert [c["case_id"] for c in selected] == [c["case_id"] for c in selected_again]

    # Verify criteria extraction relies only on real EvaluationCase fields
    criteria, forbidden = extract_case_criteria(pending[0])
    assert any("预期结论状态" in line for line in criteria)
    assert isinstance(forbidden, list)


def test_export_calibration_blind_and_missing_answer_guard() -> None:
    dataset = json.loads(
        (
            ROOT / "backend/tests/fixtures/evaluation_scoreboard/business_gold_v15.json"
        ).read_bytes()
    )
    selected, _ = select_calibration_cases(dataset["cases"])
    answers = {
        c["case_id"]: {"task_id": 100 + idx, "answer_text": f"回答正文 {idx}"}
        for idx, c in enumerate(selected)
    }
    verdicts = {
        c["case_id"]: {
            "judge_passed": idx % 2 == 0,
            "judge_confidence": "high",
            "judge_reason": "测试理由",
        }
        for idx, c in enumerate(selected)
    }

    review_items, judge_keys, _ = build_calibration_export(
        cases=dataset["cases"],
        answers_by_case=answers,
        judge_by_case=verdicts,
        blind=True,
    )
    assert len(review_items) == 20
    assert all(item["judge_passed"] is None for item in review_items)
    assert all(item["answer_text"].startswith("回答正文") for item in review_items)
    assert all(isinstance(key["judge_passed"], bool) for key in judge_keys)

    # Removing an answer drops available pool below 20 -> explicit error, never fabricated
    partial_answers = {
        c["case_id"]: {"task_id": 1, "answer_text": "only-one"} for c in selected[:5]
    }
    with pytest.raises(CalibrationDataError, match="20"):
        build_calibration_export(
            cases=dataset["cases"],
            answers_by_case=partial_answers,
            judge_by_case=verdicts,
        )


def test_score_calibration_17_of_20_and_16_of_20_wilson_ci(tmp_path: Path) -> None:
    # 17/20 agreement = 0.85 -> calibrated=True, wilson(17, 20) == [0.64, 0.948]
    rows_17 = []
    for idx in range(20):
        human = idx < 12
        # Disagreements at idx 0 (FN), 18 (FP), 19 (FP) => 3 disagreements, 17 agreed
        if idx == 0:
            judge = False
        elif idx in (18, 19):
            judge = True
        else:
            judge = human
        rows_17.append(
            {
                "case_id": f"case-{idx:02d}",
                "human_passed": human,
                "judge_passed": judge,
                "human_note": "mismatch" if human != judge else "",
            }
        )
    res_17 = score_calibration_records(rows_17)
    assert res_17["agreed"] == 17
    assert res_17["total"] == 20
    assert res_17["agreement_rate"] == 0.85
    assert res_17["calibrated"] is True
    assert res_17["ci95"] == [0.64, 0.948]
    assert res_17["confusion_matrix"] == {
        "both_pass": 11,
        "judge_false_positive": 2,
        "judge_false_negative": 1,
        "both_fail": 6,
    }
    assert len(res_17["disagreements"]) == 3

    md = render_calibration_markdown(res_17, name="cal-v1")
    assert "17/20 = 0.85" in md
    assert "[0.64, 0.948]" in md

    # Blind CSV + judge_key roundtrip with 16/20 -> calibrated=False
    csv_path = tmp_path / "reviewed.csv"
    key_path = tmp_path / "judge_key.jsonl"
    with csv_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(
            fh, fieldnames=["case_id", "human_passed", "human_note"]
        )
        writer.writeheader()
        for idx in range(20):
            writer.writerow(
                {
                    "case_id": f"case-{idx:02d}",
                    "human_passed": "true" if idx < 16 else "false",
                    "human_note": "",
                }
            )
    key_rows = [
        {"case_id": f"case-{idx:02d}", "judge_passed": True} for idx in range(20)
    ]
    key_path.write_text(
        "".join(json.dumps(k) + "\n" for k in key_rows), encoding="utf-8"
    )
    from scripts.evaluation.drift_and_calibration import (
        _load_json_or_jsonl,
        _read_reviewed_file,
    )

    res_16 = score_calibration_records(
        _read_reviewed_file(csv_path),
        judge_key_rows=_load_json_or_jsonl(key_path),
    )
    assert res_16["agreed"] == 16
    assert res_16["agreement_rate"] == 0.8
    assert res_16["calibrated"] is False

    # Missing or non-bool human_passed must be rejected
    rows_bad = list(rows_17)
    rows_bad[0] = {**rows_bad[0], "human_passed": None}
    with pytest.raises(CalibrationDataError, match="human_passed"):
        score_calibration_records(rows_bad)
