"""P4 heldout v12: v11 kept as-is, 50 independently written data/knowledge/clarification cases added, heldout frozen."""

import hashlib
import json
from collections import Counter
from pathlib import Path

from app.modules.evaluation.business_schemas import EvaluationFixture
from scripts.evaluation.run_scoreboard import group_of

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


def _budget(case: dict) -> tuple[int, int]:
    if case["expected_route"] is None:
        return 3, 7000
    if case["expected_route"] == "knowledge_only":
        return 7, 10000
    return (10, 20000) if case["complexity"] == "complex" else (8, 16000)


def test_business_gold_v12_keeps_v11_and_adds_batch3() -> None:
    v11, v12 = _load("business_gold_v11.json"), _load("business_gold_v12.json")
    fixture = EvaluationFixture.model_validate(v12)

    assert fixture.dataset_version == "business-gold-v12"
    assert v12["documents"] == v11["documents"]
    assert v12["cases"][: len(v11["cases"])] == v11["cases"]
    added = v12["cases"][len(v11["cases"]) :]
    assert len(added) == 50
    assert all(c["split"] == "heldout" for c in added)
    assert all("p4_heldout_batch3" in c["coverage_tags"] for c in added)
    assert Counter(c["expected_route"] for c in added) == {
        "data_only": 11,
        "knowledge_only": 4,
        None: 35,
    }
    clarification = [c for c in added if c.get("evaluation_kind") == "clarification"]
    assert len(clarification) == 35
    assert all(
        c["expected_result_fingerprint"] == {"scenario": c["case_id"]}
        for c in clarification
    )
    assert Counter(c["complexity"] for c in added) == {
        "simple": 22,
        "medium": 22,
        "complex": 6,
    }
    assert all((c["max_model_calls"], c["max_tokens"]) == _budget(c) for c in added)
    assert Counter(group_of(c) for c in added) == {
        "data_only": 11,
        "knowledge_only": 4,
        "clarification": 35,
    }
    assert Counter(c["split"] for c in v12["cases"]) == {
        "development": 250,
        "heldout": 252,
    }
    assert len({c.case_id for c in fixture.cases}) == len(fixture.cases) == 502


def test_business_gold_v12_heldout_frozen() -> None:
    manifest = _load("business_gold_v12_heldout_manifest.json")
    heldout = {
        c["case_id"]: _sha(c)
        for c in _load("business_gold_v12.json")["cases"]
        if c["split"] == "heldout"
    }

    assert len(heldout) == manifest["heldout_count"] == 252
    assert heldout == manifest["cases"]
