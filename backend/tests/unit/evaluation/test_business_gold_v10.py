"""P4 heldout v10: v9 kept as-is, 20 independently written SQL cases added, heldout frozen."""

import hashlib
import json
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


def test_business_gold_v10_keeps_v9_and_adds_batch1() -> None:
    v9, v10 = _load("business_gold_v9.json"), _load("business_gold_v10.json")
    fixture = EvaluationFixture.model_validate(v10)

    assert fixture.dataset_version == "business-gold-v10"
    assert v10["documents"] == v9["documents"]
    assert v10["cases"][: len(v9["cases"])] == v9["cases"]
    added = v10["cases"][len(v9["cases"]) :]
    assert len(added) == 20
    assert all(c["split"] == "heldout" for c in added)
    assert all("p4_heldout_batch1" in c["coverage_tags"] for c in added)
    assert len({c.case_id for c in fixture.cases}) == len(fixture.cases) == 386


def test_business_gold_v10_heldout_frozen() -> None:
    manifest = _load("business_gold_v10_heldout_manifest.json")
    heldout = {
        c["case_id"]: _sha(c)
        for c in _load("business_gold_v10.json")["cases"]
        if c["split"] == "heldout"
    }

    assert len(heldout) == manifest["heldout_count"] == 136
    assert heldout == manifest["cases"]
