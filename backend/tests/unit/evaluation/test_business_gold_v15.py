"""N1 devcases v15: v14 kept as-is, 40 new development cases added across 4 categories."""

import hashlib
import json
from collections import Counter
from decimal import Decimal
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


def test_business_gold_v15_keeps_v14_and_adds_n1_dev_cases() -> None:
    v14, v15 = _load("business_gold_v14.json"), _load("business_gold_v15.json")
    fixture = EvaluationFixture.model_validate(v15)

    assert fixture.dataset_version == "business-gold-v15"
    assert v15["documents"] == v14["documents"]
    assert v15["cases"][: len(v14["cases"])] == v14["cases"]

    added = v15["cases"][len(v14["cases"]) :]
    assert len(added) == 40
    assert all(c["split"] == "development" for c in added)
    assert all("n1_dev_v15" in c["coverage_tags"] for c in added)
    assert not {c["case_id"] for c in added} & {c["case_id"] for c in v14["cases"]}
    assert not {c["question"] for c in added} & {c["question"] for c in v14["cases"]}
    assert len({c["case_id"] for c in added}) == 40
    assert len({c["question"] for c in added}) == 40

    assert Counter(group_of(c) for c in added) == {
        "data_only": 30,
        "hybrid": 10,
    }
    category_tags = Counter(
        tag
        for c in added
        for tag in c["coverage_tags"]
        if tag
        in {
            "n1_entity_name",
            "n1_category_product_agg",
            "n1_dual_metric",
            "n1_hybrid_half",
            "n1_hybrid_history",
        }
    )
    assert category_tags == {
        "n1_entity_name": 10,
        "n1_category_product_agg": 10,
        "n1_dual_metric": 10,
        "n1_hybrid_half": 5,
        "n1_hybrid_history": 5,
    }

    for case in added:
        if case["expected_result_shape"] == "rows":
            assert case["expected_reference_rows"], case["case_id"]
        else:
            assert case["expected_result_shape"] == "no_data", case["case_id"]
            assert "expected_reference_rows" not in case, case["case_id"]
        if "n1_hybrid_half" in case["coverage_tags"]:
            assert case["expected_outcome"] == "partial", case["case_id"]
            assert case["document_scope"], case["case_id"]
        if "n1_hybrid_history" in case["coverage_tags"]:
            assert case["expected_outcome"] == "completed", case["case_id"]
            assert any(
                path.endswith("-v1.md") for path in case["expected_citation_documents"]
            ), case["case_id"]
            assert case["forbidden_claims"], case["case_id"]

    assert Counter(c["split"] for c in v15["cases"]) == {
        "development": 290,
        "heldout": 352,
    }
    assert len({c.case_id for c in fixture.cases}) == len(fixture.cases) == 642

    def _canonical_rows(case: dict) -> tuple[tuple[str, ...], ...] | None:
        rows = case.get("expected_reference_rows")
        if not rows:
            return None
        normalized = [
            tuple(
                str(Decimal(str(v)).quantize(Decimal("0.01")))
                if isinstance(v, (int, float)) and not isinstance(v, bool)
                else str(v)
                for v in row
            )
            for row in rows
        ]
        return (
            tuple(normalized)
            if case.get("reference_rows_ordered")
            else tuple(sorted(normalized))
        )

    heldout = [c for c in v14["cases"] if c["split"] == "heldout"]
    heldout_row_sets = {
        rows for c in heldout if (rows := _canonical_rows(c)) is not None
    }
    added_row_sets = {rows for c in added if (rows := _canonical_rows(c)) is not None}
    assert not (added_row_sets & heldout_row_sets)

    heldout_trap_docs = {
        doc
        for c in heldout
        for doc in c.get("expected_citation_documents") or []
        if doc.startswith("evaluation/version_traps/")
    }
    added_trap_docs = {
        doc
        for c in added
        for doc in c.get("expected_citation_documents") or []
        if doc.startswith("evaluation/version_traps/")
    }
    assert not (added_trap_docs & heldout_trap_docs)


def test_business_gold_v15_heldout_matches_v14_manifest() -> None:
    manifest = _load("business_gold_v14_heldout_manifest.json")
    heldout = {
        c["case_id"]: _sha(c)
        for c in _load("business_gold_v15.json")["cases"]
        if c["split"] == "heldout"
    }
    assert len(heldout) == manifest["heldout_count"] == 352
    assert heldout == manifest["cases"]
