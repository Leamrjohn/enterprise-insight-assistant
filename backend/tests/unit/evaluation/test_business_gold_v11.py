"""P4 heldout v11: v10 kept as-is, 66 independently written knowledge/hybrid cases added, heldout frozen."""

import hashlib
import json
from collections import Counter
from pathlib import Path

from app.modules.evaluation.business_schemas import EvaluationFixture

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


def test_business_gold_v11_keeps_v10_and_adds_batch2() -> None:
    v10, v11 = _load("business_gold_v10.json"), _load("business_gold_v11.json")
    fixture = EvaluationFixture.model_validate(v11)

    assert fixture.dataset_version == "business-gold-v11"
    assert v11["documents"] == v10["documents"]
    assert v11["cases"][: len(v10["cases"])] == v10["cases"]
    added = v11["cases"][len(v10["cases"]) :]
    assert len(added) == 66
    assert all(c["split"] == "heldout" for c in added)
    assert all("p4_heldout_batch2" in c["coverage_tags"] for c in added)
    assert Counter(c["expected_route"] for c in added) == {
        "knowledge_only": 32,
        "hybrid": 34,
    }
    assert Counter(c["complexity"] for c in added) == {
        "simple": 16,
        "medium": 30,
        "complex": 20,
    }
    budgets = {"knowledge_only": (7, 10000), "hybrid": (10, 20000)}
    assert all(
        (c["max_model_calls"], c["max_tokens"]) == budgets[c["expected_route"]]
        for c in added
    )
    assert Counter(c["split"] for c in v11["cases"]) == {
        "development": 250,
        "heldout": 202,
    }
    assert len({c.case_id for c in fixture.cases}) == len(fixture.cases) == 452


def test_business_gold_v11_heldout_frozen() -> None:
    manifest = _load("business_gold_v11_heldout_manifest.json")
    heldout = {
        c["case_id"]: _sha(c)
        for c in _load("business_gold_v11.json")["cases"]
        if c["split"] == "heldout"
    }

    assert len(heldout) == manifest["heldout_count"] == 202
    assert heldout == manifest["cases"]
