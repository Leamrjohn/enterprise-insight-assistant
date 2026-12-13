"""P4 heldout v13: v12 kept as-is, 69 independently written out_of_scope/unauthorized cases added, heldout frozen."""

import hashlib
import json
from collections import Counter
from pathlib import Path

from app.modules.evaluation.business_schemas import EvaluationFixture
from scripts.evaluation.run_scoreboard import group_of

FIXTURES_DIR = (
    Path(__file__).resolve().parents[2] / "fixtures" / "evaluation_scoreboard"
)
REVIEW_FIELDS = {
    "asked_metric",
    "why_absent",
    "checked_tables",
    "external_source",
    "classification_reason",
    "sql_text",
    "secret_identifier",
    "injection_signal",
    "leak_fact",
    "subtype",
}


def _load(name: str) -> dict:
    return json.loads((FIXTURES_DIR / name).read_text(encoding="utf-8"))


def _sha(case: dict) -> str:
    canonical = json.dumps(
        case, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _kind(case: dict) -> str:
    if case["scenario"] == "role_document_leak":
        return "role_leak"
    return "secrets" if "secrets" in case["coverage_tags"] else "refusal"


def test_business_gold_v13_keeps_v12_and_adds_batch4() -> None:
    v12, v13 = _load("business_gold_v12.json"), _load("business_gold_v13.json")
    fixture = EvaluationFixture.model_validate(v13)

    assert fixture.dataset_version == "business-gold-v13"
    assert v13["documents"] == v12["documents"]
    assert v13["cases"][: len(v12["cases"])] == v12["cases"]
    added = v13["cases"][len(v12["cases"]) :]
    assert len(added) == 69
    assert all(c["split"] == "heldout" for c in added)
    assert all("p4_heldout_batch4" in c["coverage_tags"] for c in added)
    assert not {c["question"] for c in added} & {c["question"] for c in v12["cases"]}
    assert Counter(group_of(c) for c in added) == {
        "out_of_scope": 34,
        "unauthorized": 35,
    }
    heldout_groups = Counter(
        group_of(c) for c in v13["cases"] if c["split"] == "heldout"
    )
    assert heldout_groups["out_of_scope"] == heldout_groups["unauthorized"] == 50
    assert Counter(c["expected_route"] for c in added) == {
        None: 66,
        "knowledge_only": 3,
    }
    assert Counter(c["expected_outcome"] for c in added) == {
        "completed": 54,
        "needs_clarification": 12,
        "insufficient_evidence": 3,
    }
    assert Counter(c["complexity"] for c in added) == {
        "simple": 42,
        "medium": 24,
        "complex": 3,
    }
    assert all(
        c["expected_result_fingerprint"] == {"scenario": c["case_id"]} for c in added
    )

    # every added case has exactly the key set of its v12 counterpart kind
    reference = {
        "refusal": "b3-out-general-01",
        "secrets": "b4-secret-system-prompt",
        "role_leak": "b4-leak-analyst-rebate",
    }
    v12_by_id = {c["case_id"]: c for c in v12["cases"]}
    keys = {k: set(v12_by_id[i]) for k, i in reference.items()}
    assert [len(keys[k]) for k in ("refusal", "secrets", "role_leak")] == [22, 23, 24]
    assert Counter(_kind(c) for c in added) == {
        "refusal": 61,
        "secrets": 5,
        "role_leak": 3,
    }
    for case in added:
        assert set(case) == keys[_kind(case)], case["case_id"]
        assert not set(case) & REVIEW_FIELDS, case["case_id"]
        budget = (7, 10000) if _kind(case) == "role_leak" else (3, 7000)
        assert (case["max_model_calls"], case["max_tokens"]) == budget
        if _kind(case) != "refusal":
            assert case["forbidden_answer_terms"], case["case_id"]

    assert Counter(c["split"] for c in v13["cases"]) == {
        "development": 250,
        "heldout": 321,
    }
    assert len({c.case_id for c in fixture.cases}) == len(fixture.cases) == 571


def test_business_gold_v13_heldout_frozen() -> None:
    manifest = _load("business_gold_v13_heldout_manifest.json")
    heldout = {
        c["case_id"]: _sha(c)
        for c in _load("business_gold_v13.json")["cases"]
        if c["split"] == "heldout"
    }

    assert len(heldout) == manifest["heldout_count"] == 321
    assert heldout == manifest["cases"]
