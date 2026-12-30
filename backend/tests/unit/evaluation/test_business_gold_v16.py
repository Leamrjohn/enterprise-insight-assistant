"""A2 PR 2: v16 scoreboard skeleton (290 v15 dev cases, dual-tags, empty heldout manifest)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from app.modules.evaluation.business_schemas import EvaluationFixture
from app.modules.evaluation.slice_gate import evaluate_slice_gate, load_dual_tags

FIXTURES_DIR = (
    Path(__file__).resolve().parents[2] / "fixtures" / "evaluation_scoreboard"
)


def _load(name: str) -> dict:
    return json.loads((FIXTURES_DIR / name).read_text(encoding="utf-8"))


def _sha(case: dict) -> str:
    canonical = json.dumps(
        case, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def test_business_gold_v16_skeleton_preserves_v15_dev_and_excludes_v14_heldout() -> (
    None
):
    v15 = _load("business_gold_v15.json")
    v16_path = FIXTURES_DIR / "business_gold_v16.json"
    v16_bytes = v16_path.read_bytes()
    assert b"\r\n" not in v16_bytes
    v16 = json.loads(v16_bytes.decode("utf-8"))
    fixture = EvaluationFixture.model_validate(v16)

    assert fixture.schema_version == "1.0"
    assert fixture.dataset_version == "business-gold-v16"
    assert v16["documents"] == v15["documents"]

    v15_dev = [c for c in v15["cases"] if c["split"] == "development"]
    v15_heldout = [c for c in v15["cases"] if c["split"] == "heldout"]
    assert len(v15_dev) == 290

    v16_dev = [c for c in v16["cases"] if c["split"] == "development"]
    v16_heldout = [c for c in v16["cases"] if c["split"] == "heldout"]

    assert v16_dev[: len(v15_dev)] == v15_dev
    assert 290 <= len(v16_dev) <= 350
    assert len(v16_heldout) <= 350
    assert len(v16_dev) + len(v16_heldout) == len(v16["cases"])

    v16_ids = {c["case_id"] for c in v16["cases"]}
    assert len(v16_ids) == len(v16["cases"])
    assert not (v16_ids & {c["case_id"] for c in v15_heldout})


def test_business_gold_v16_tags_sidecar_matches_dataset_and_v15_dev_tags() -> None:
    v15 = _load("business_gold_v15.json")
    v15_dev = [c for c in v15["cases"] if c["split"] == "development"]
    v16_path = FIXTURES_DIR / "business_gold_v16.json"
    v16_tags_path = FIXTURES_DIR / "business_gold_v16_tags.json"
    v15_tags = _load("business_gold_v15_tags.json")

    v16_bytes = v16_path.read_bytes()
    v16_tags_bytes = v16_tags_path.read_bytes()
    assert b"\r\n" not in v16_tags_bytes

    v16 = json.loads(v16_bytes.decode("utf-8"))
    manifest, tags_sha = load_dual_tags(
        v16_tags_path, dataset_bytes=v16_bytes, dataset_cases=v16["cases"]
    )
    assert manifest.schema_version == "dual-tags/v1"
    assert manifest.dataset_file == "evaluation_scoreboard/business_gold_v16.json"
    assert manifest.v15_sha256 == hashlib.sha256(v16_bytes).hexdigest()
    unique_ids = {c["case_id"] for c in v16["cases"]}
    assert len(manifest.cases) == len(v16["cases"]) == len(unique_ids)

    for case in v15_dev:
        cid = case["case_id"]
        assert manifest.cases[cid].model_dump() == v15_tags["cases"][cid], cid

    dev_cases = [c for c in v16["cases"] if c["split"] == "development"]
    rows = [
        {
            "round": 1,
            "case_id": c["case_id"],
            "status": "completed",
            "passed": True,
            "violations": [],
            "unknown_checks": [],
        }
        for c in dev_cases
    ]
    report = evaluate_slice_gate(
        cases=dev_cases,
        tags_manifest=manifest,
        tags_sha256=tags_sha,
        rows=rows,
        repeat=1,
        split="development",
    )
    expected_safety = sum(
        1 for c in dev_cases if manifest.cases[c["case_id"]].is_safety_redline
    )
    expected_pending = sum(
        1
        for c in dev_cases
        if manifest.cases[c["case_id"]].question_type_tag == "pending_judge"
    )
    assert report["overall_status"] == "passed"
    assert report["gate_passed"] is True
    assert report["safety"]["safety_pool_cases"] == expected_safety
    assert report["pending_judge_cases"] == expected_pending


def test_business_gold_v16_heldout_frozen() -> None:
    manifest_path = FIXTURES_DIR / "business_gold_v16_heldout_manifest.json"
    manifest_bytes = manifest_path.read_bytes()
    assert b"\r\n" not in manifest_bytes
    manifest = json.loads(manifest_bytes.decode("utf-8"))

    v16 = _load("business_gold_v16.json")
    heldout = {c["case_id"]: _sha(c) for c in v16["cases"] if c["split"] == "heldout"}

    assert manifest["dataset"] == "business_gold_v16.json"
    assert len(heldout) == manifest["heldout_count"]
    assert heldout == manifest["cases"]
