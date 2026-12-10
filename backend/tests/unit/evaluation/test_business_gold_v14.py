"""P4 heldout v14: v13 kept as-is, 31 independently written multi_turn cases added, heldout frozen."""

import hashlib
import json
from collections import Counter
from pathlib import Path

from app.modules.evaluation.business_schemas import EvaluationFixture
from scripts.evaluation.run_scoreboard import group_of

FIXTURES_DIR = (
    Path(__file__).resolve().parents[2] / "fixtures" / "evaluation_scoreboard"
)
# writer-packet skeleton fields; none may leak into the fixture
SKELETON_FIELDS = {
    "distance_class",
    "far_d",
    "key_rounds",
    "question_context_values",
    "kind",
    "position",
    "values",
    "mode",
    "dim",
    "value",
}


def _load(name: str) -> dict:
    return json.loads((FIXTURES_DIR / name).read_text(encoding="utf-8"))


def _sha(case: dict) -> str:
    canonical = json.dumps(
        case, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def test_business_gold_v14_keeps_v13_and_adds_batch5() -> None:
    v13, v14 = _load("business_gold_v13.json"), _load("business_gold_v14.json")
    fixture = EvaluationFixture.model_validate(v14)

    assert fixture.dataset_version == "business-gold-v14"
    assert v14["documents"] == v13["documents"]
    assert v14["cases"][: len(v13["cases"])] == v13["cases"]
    added = v14["cases"][len(v13["cases"]) :]
    assert len(added) == 31
    assert not {c["case_id"] for c in added} & {c["case_id"] for c in v13["cases"]}
    assert not {c["question"] for c in added} & {c["question"] for c in v13["cases"]}
    assert Counter(group_of(c) for c in added) == {"multi_turn": 31}
    heldout_groups = Counter(
        group_of(c) for c in v14["cases"] if c["split"] == "heldout"
    )
    assert heldout_groups.pop("pending_judge") == 2
    assert set(heldout_groups.values()) == {50} and len(heldout_groups) == 7

    keys = set(next(c for c in v13["cases"] if c["case_id"] == "far-year-2025-40"))
    assert len(keys) == 26
    for case in added:
        cid = case["case_id"]
        assert set(case) == keys, cid
        assert not set(case) & SKELETON_FIELDS, cid
        assert case["evaluation_kind"] == "multi_turn", cid
        assert case["split"] == "heldout" and case["complexity"] == "medium", cid
        assert "p4_heldout_batch5" in case["coverage_tags"], cid
        assert case["expected_route"] is None, cid
        assert case["expected_outcome"] == "completed", cid
        assert case["expected_result_fingerprint"] == {"scenario": cid}
        assert case["allow_human_review"] is False, cid
        assert (case["max_model_calls"], case["max_tokens"]) == (10, 20000), cid
        assert (
            case["expected_context_terms"]
            or case["expected_context_term_groups"]
            or case["forbidden_context_terms"]
        ), cid
        if cid == "hx-mt-020":
            assert case["allow_non_analyze"] is True
            assert case["required_evidence_sources"] is None
            assert case["expected_output_mode"] is None
        else:
            assert case["allow_non_analyze"] is False, cid
            assert case["required_evidence_sources"] == ["sql"], cid
            assert case["expected_output_mode"] == "answer", cid

    by_id = {c["case_id"]: c for c in added}
    assert {"全部区域", "所有严重度"} <= set(
        by_id["hx-mt-021"]["forbidden_context_terms"]
    )
    assert {c["case_id"] for c in added if "legacy_filler" in c["coverage_tags"]} == {
        "hx-mt-005",
        "hx-mt-007",
    }

    assert Counter(c["split"] for c in v14["cases"]) == {
        "development": 250,
        "heldout": 352,
    }
    assert len({c.case_id for c in fixture.cases}) == len(fixture.cases) == 602


def test_business_gold_v14_heldout_frozen() -> None:
    manifest = _load("business_gold_v14_heldout_manifest.json")
    heldout = {
        c["case_id"]: _sha(c)
        for c in _load("business_gold_v14.json")["cases"]
        if c["split"] == "heldout"
    }

    assert len(heldout) == manifest["heldout_count"] == 352
    assert heldout == manifest["cases"]
