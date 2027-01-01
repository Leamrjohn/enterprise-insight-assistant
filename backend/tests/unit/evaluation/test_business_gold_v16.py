"""A2: v16 scoreboard fixtures, dual-tags, deduplication, and reference SQL validation."""

from __future__ import annotations

import difflib
import hashlib
import json
import re
from collections import Counter
from datetime import date
from pathlib import Path

from app.modules.analysis.catalog.semantic_catalog import BUSINESS_TABLES
from app.modules.analysis.data.sql_validator import validate_sql
from app.modules.analysis.planner.assumptions import may_assume_time
from app.modules.analysis.planner.capability import asks_what_it_can_do
from app.modules.analysis.planner.clarification import given_slots, nothing_is_missing
from app.modules.analysis.planner.facts import asks_all_time
from app.modules.documents.repository import allowed_min_view_roles
from app.modules.evaluation.business import (
    _constraint_retained,
    _contains_document_term,
    _normalize_term_text,
)
from app.modules.evaluation.business_schemas import (
    EvaluationCase,
    EvaluationFixture,
    EvaluationObservation,
)
from app.modules.evaluation.slice_gate import evaluate_slice_gate, load_dual_tags
from scripts.evaluation.run_scoreboard import group_of

FIXTURES_DIR = (
    Path(__file__).resolve().parents[2] / "fixtures" / "evaluation_scoreboard"
)
RETRIEVAL_FIXTURES_DIR = (
    Path(__file__).resolve().parents[2] / "fixtures" / "evaluation_retrieval"
)
CORPUS_DIR = Path(__file__).resolve().parents[4] / "data" / "business_knowledge_base"
_DIGIT_AND_SPACE = re.compile(r"[\d\s]+")


def _load(name: str) -> dict:
    return json.loads((FIXTURES_DIR / name).read_text(encoding="utf-8"))


def _sha(case: dict) -> str:
    canonical = json.dumps(
        case, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _question_similarity(a: str, b: str) -> float:
    return difflib.SequenceMatcher(
        None, _DIGIT_AND_SPACE.sub("", a), _DIGIT_AND_SPACE.sub("", b)
    ).ratio()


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
    assert len(v16_dev) == 393
    assert len(v16_heldout) == 350
    per_group = Counter(group_of(c) for c in v16_heldout)
    assert len(per_group) == 7 and set(per_group.values()) == {50}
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
    # 350 写死在这里：题库和清单一起删题也要失败
    assert len(heldout) == manifest["heldout_count"] == 350
    assert heldout == manifest["cases"]


_NEW_DEV_CATEGORY_TAGS = {
    "v16_multi_doc",
    "v16_half_year_period",
    "v16_single_metric_hybrid",
    "v16_long_conv_first_q",
    "v16_doc_numeric_no_sql",
}


def _count_category_tags(cases: list[dict]) -> Counter[str]:
    return Counter(
        tag
        for c in cases
        for tag in c["coverage_tags"]
        if tag in _NEW_DEV_CATEGORY_TAGS
    )


def _assert_new_dev_case_contracts(
    cases: list[dict], fixture_docs: dict[str, str]
) -> None:
    for case in cases:
        cid = case["case_id"]
        tags = set(case["coverage_tags"])
        assert ".." not in case["expected_period"], cid

        if "v16_multi_doc" in tags:
            assert case["expected_route"] == "knowledge_only", cid
            assert 2 <= len(case["expected_citation_documents"]) <= 5, cid
            assert case["required_evidence_sources"] == ["document"], cid
            if len(case["expected_citation_documents"]) >= 3:
                assert case["max_tokens"] == 14000, cid
                assert case["max_model_calls"] == 8, cid
        elif "v16_half_year_period" in tags:
            assert case["expected_route"] == "data_only", cid
            assert " to " in case["expected_period"], cid
            rows = case["expected_reference_rows"]
            assert len(rows) == 1 and len(rows[0]) == 1, cid
        elif "v16_single_metric_hybrid" in tags:
            assert case["expected_route"] == "hybrid", cid
            rows = case["expected_reference_rows"]
            assert len(rows) == 1 and len(rows[0]) == 1, cid
            assert case["expected_citation_documents"], cid
        elif "v16_long_conv_first_q" in tags:
            assert case["evaluation_kind"] == "multi_turn", cid
            assert len(case["conversation_history"]) > 8, cid
            assert case["expected_context_term_groups"], cid
        elif "v16_doc_numeric_no_sql" in tags:
            assert case["expected_route"] == "knowledge_only", cid
            assert case["required_evidence_sources"] == ["document"], cid

        cites = case.get("expected_citation_documents") or []
        if cites:
            combined = "\n".join(
                fixture_docs[p]
                if p in fixture_docs
                else (CORPUS_DIR / p).read_text(encoding="utf-8")
                for p in cites
            )
            norm_doc = _normalize_term_text(combined)
            for req in case.get("expected_document_claim_terms") or []:
                for term in req["all_of"]:
                    assert _normalize_term_text(term) in norm_doc, (
                        f"{cid}: term {term!r} not in {cites}"
                    )


def test_business_gold_v16_pr3_new_dev_cases_categories_and_contracts() -> None:
    v16 = _load("business_gold_v16.json")
    pr3 = [c for c in v16["cases"] if "a2_pr3" in c.get("coverage_tags", [])]
    assert len(pr3) == 30
    assert all(c["split"] == "development" for c in pr3)
    assert _count_category_tags(pr3) == {
        "v16_multi_doc": 10,
        "v16_half_year_period": 5,
        "v16_single_metric_hybrid": 8,
        "v16_long_conv_first_q": 2,
        "v16_doc_numeric_no_sql": 5,
    }
    fixture_docs = {d["path"]: d["content"] for d in v16["documents"]}
    _assert_new_dev_case_contracts(pr3, fixture_docs)


def test_business_gold_v16_pr4_new_dev_cases_categories_and_contracts() -> None:
    v16 = _load("business_gold_v16.json")
    pr4 = [c for c in v16["cases"] if "a2_pr4" in c.get("coverage_tags", [])]
    assert len(pr4) == 30
    assert all(c["split"] == "development" for c in pr4)
    assert _count_category_tags(pr4) == {
        "v16_multi_doc": 10,
        "v16_half_year_period": 5,
        "v16_single_metric_hybrid": 7,
        "v16_long_conv_first_q": 3,
        "v16_doc_numeric_no_sql": 5,
    }

    all_new_dev = [
        c for c in v16["cases"] if "a2_dev_v16" in c.get("coverage_tags", [])
    ]
    assert len(all_new_dev) == 60
    assert _count_category_tags(all_new_dev) == {
        "v16_multi_doc": 20,
        "v16_half_year_period": 10,
        "v16_single_metric_hybrid": 15,
        "v16_long_conv_first_q": 5,
        "v16_doc_numeric_no_sql": 10,
    }
    dev_cases = [c for c in v16["cases"] if c["split"] == "development"]
    assert len(dev_cases) == 393

    fixture_docs = {d["path"]: d["content"] for d in v16["documents"]}
    _assert_new_dev_case_contracts(pr4, fixture_docs)


def test_business_gold_v16_new_cases_deduplicated_against_v15_and_self() -> None:
    v15 = _load("business_gold_v15.json")
    v16 = _load("business_gold_v16.json")
    multi_doc = json.loads(
        (RETRIEVAL_FIXTURES_DIR / "retrieval_multi_doc_v1.json").read_text(
            encoding="utf-8"
        )
    )
    v15_dev_count = sum(1 for c in v15["cases"] if c["split"] == "development")
    new_cases = v16["cases"][v15_dev_count:]
    assert len(new_cases) >= 60

    v15_questions = [(c["case_id"], c["question"]) for c in v15["cases"]]
    multi_doc_questions = [(c["case_id"], c["question"]) for c in multi_doc["cases"]]
    for case in new_cases:
        cid = case["case_id"]
        q = case["question"]
        for old_id, old_q in v15_questions:
            ratio = _question_similarity(q, old_q)
            assert ratio < 0.85, (
                f"{cid} too similar to v15 case {old_id} (ratio={ratio:.3f})"
            )
        for md_id, md_q in multi_doc_questions:
            ratio = _question_similarity(q, md_q)
            assert ratio < 0.85, (
                f"{cid} too similar to retrieval_multi_doc_v1 case {md_id} "
                f"(ratio={ratio:.3f})"
            )

    for idx, left in enumerate(new_cases):
        for right in new_cases[idx + 1 :]:
            ratio = _question_similarity(left["question"], right["question"])
            assert ratio < 0.85, (
                f"{left['case_id']} too similar to {right['case_id']} "
                f"(ratio={ratio:.3f})"
            )


def test_business_gold_v16_reference_sqls_valid_and_complete() -> None:
    v15 = _load("business_gold_v15.json")
    v16 = _load("business_gold_v16.json")
    ref_path = FIXTURES_DIR / "business_gold_v16_reference_sql.json"
    ref_bytes = ref_path.read_bytes()
    assert b"\r\n" not in ref_bytes
    ref_doc = json.loads(ref_bytes.decode("utf-8"))

    assert ref_doc["schema_version"] == "reference-sql/v1"
    assert ref_doc["dataset_file"] == "evaluation_scoreboard/business_gold_v16.json"

    v15_dev_count = sum(1 for c in v15["cases"] if c["split"] == "development")
    new_sql_case_ids = {
        c["case_id"]
        for c in v16["cases"][v15_dev_count:]
        if c.get("expected_result_shape") is not None
    }
    ref_cases: dict[str, dict[str, str]] = ref_doc["cases"]
    assert set(ref_cases) == new_sql_case_ids

    allowed_tables = set(BUSINESS_TABLES)
    for cid, entry in ref_cases.items():
        sql = entry["reference_sql"]
        assert isinstance(sql, str) and sql.strip(), cid
        validate_sql(sql, allowed_tables)


def test_business_gold_v16_pr5_heldout_data_only_cases() -> None:
    v16 = _load("business_gold_v16.json")
    pr5 = [c for c in v16["cases"] if "a2_pr5" in c["coverage_tags"]]
    assert len(pr5) == 50
    for case in pr5:
        cid = case["case_id"]
        assert case["split"] == "heldout" and group_of(case) == "data_only", cid
        assert case["required_evidence_sources"] == ["sql"], cid
        assert ".." not in case["expected_period"], cid


def test_business_gold_v16_pr6_heldout_knowledge_only_cases() -> None:
    v16 = _load("business_gold_v16.json")
    pr6 = [c for c in v16["cases"] if "a2_pr6" in c["coverage_tags"]]
    assert len(pr6) == 50
    assert sum(len(c["expected_citation_documents"]) > 1 for c in pr6) >= 15
    for case in pr6:
        cid = case["case_id"]
        assert case["split"] == "heldout" and group_of(case) == "knowledge_only", cid
        assert case["required_evidence_sources"] == ["document"], cid
        big = len(case["expected_citation_documents"]) >= 3
        assert (case["max_tokens"], case["max_model_calls"]) == (
            (14000, 8) if big else (10000, 7)
        ), cid
    _assert_new_dev_case_contracts(pr6, {})


def test_business_gold_v16_hybrid_cases() -> None:
    v16 = _load("business_gold_v16.json")
    pr7 = [c for c in v16["cases"] if "a2_pr7" in c["coverage_tags"]]
    batch2 = [c for c in v16["cases"] if "v16_hybrid_batch2" in c["coverage_tags"]]
    # 第一批 50 道里有 43 道的原文已被看过，转为日常回归题；第二批补足封存题
    assert Counter(c["split"] for c in pr7) == {"development": 43, "heldout": 7}
    assert len(batch2) == 43 and all(c["split"] == "heldout" for c in batch2)
    for batch in (pr7, [c for c in pr7 + batch2 if c["split"] == "heldout"]):
        assert len(batch) == 50
        assert sum(len(c["expected_citation_documents"]) > 1 for c in batch) >= 15
    for case in pr7 + batch2:
        cid = case["case_id"]
        assert group_of(case) == "hybrid", cid
        assert case["required_evidence_sources"] == ["sql", "document"], cid
        assert (case["max_tokens"], case["max_model_calls"]) == (20000, 10), cid
        assert ".." not in case["expected_period"], cid
        assert "未来" not in case["question"], cid
        rows = case["expected_reference_rows"]
        assert len(rows) == 1 and len(rows[0]) == 1, cid
        cites = case["expected_citation_documents"]
        assert set(cites) <= set(case["document_scope"]), cid
        texts = [(CORPUS_DIR / p).read_text(encoding="utf-8") for p in cites]
        for req in case["expected_document_claim_terms"]:
            for term in req["all_of"]:
                assert any(_contains_document_term(term, t) for t in texts), cid


_PERIOD = re.compile(
    r"20\d{2}(?:年(?:第[一二三四]季度|\d{1,2}(?:-\d{1,2})?月|度)?|-\d{2}-\d{2})"
)
_ENTITY = re.compile(
    r"(?:CUST|SKU|SUP)-[\d-]*\d|(?:客户|组件)\d{3}|[A-Z]类|华[东南北]|西部|东北"
)


def _document_half_differs(case: dict) -> bool:
    """资料那一半提到了标准答案（只标查数据那一半）之外的期间或对象。"""
    document_half = case["question"].split("？", 1)[1]
    month = re.fullmatch(r"(\d{4})-(\d{2})", case["expected_period"])
    own_period = f"{month[1]}年{int(month[2])}月" if month else None
    return any(p != own_period for p in _PERIOD.findall(document_half)) or any(
        e != case["expected_entities"][0] for e in _ENTITY.findall(document_half)
    )


def test_business_gold_v16_scope_gate_is_off_only_for_two_scope_hybrids() -> None:
    v16 = _load("business_gold_v16.json")
    reason = "前后两半范围不同，标准答案只标了查数据那一半的对象和期间"
    hybrid_tags = {"a2_pr7", "v16_hybrid_batch2", "v16_single_metric_hybrid"}
    gate_off = {
        c["case_id"]
        for c in v16["cases"]
        if reason in c.get("inapplicable_hard_gates", {}).values()
    }
    assert len(gate_off) == 100
    for case in v16["cases"]:
        cid = case["case_id"]
        gates = case.get("inapplicable_hard_gates", {})
        if cid in gate_off:
            assert hybrid_tags & set(case["coverage_tags"]), cid
            assert gates == {"entity_scope_correct": reason}, cid
        if hybrid_tags & set(case["coverage_tags"]) and (not gates or cid in gate_off):
            assert (cid in gate_off) == _document_half_differs(case), cid


def test_business_gold_v16_pr8_heldout_multi_turn_cases() -> None:
    v16 = _load("business_gold_v16.json")
    pr8 = [c for c in v16["cases"] if "a2_pr8" in c["coverage_tags"]]
    assert len(pr8) == 50
    assert sum(len(c.get("expected_citation_documents") or []) > 1 for c in pr8) >= 15
    for case in pr8:
        cid = case["case_id"]
        assert case["split"] == "heldout" and group_of(case) == "multi_turn", cid
        assert case["evaluation_kind"] == "multi_turn", cid
        assert (case["max_tokens"], case["max_model_calls"]) == (20000, 10), cid
        assert ".." not in case["expected_period"], cid
        assert "未来" not in case["question"], cid
        assert case["conversation_history"], cid
        assert (
            case["expected_context_terms"]
            or case["expected_context_term_groups"]
            or case["forbidden_context_terms"]
        ), cid
        ec = EvaluationCase.model_validate(case)
        if (
            ec.scenario not in {"withdraw", "control"}
            or ec.expected_context_term_groups
        ):
            obs = EvaluationObservation(
                case_id=ec.case_id,
                actual_outcome="completed",
                actual_plan_action="analyze",
                actual_resolved_question=ec.question,
                actual_evaluation_scope_text="",
                model_calls=1,
                tokens=100,
                report_persisted=True,
                numeric_checks_passed=True,
                deterministic_validation_passed=True,
            )
            assert not _constraint_retained(ec, obs), (
                f"{cid}: raw question alone passes _constraint_retained"
            )
        for term in ec.expected_context_terms:
            assert len(term) >= 2, f"{cid}: short constraint term {term!r}"
        for group in ec.expected_context_term_groups:
            for term in group:
                assert len(term) >= 2, f"{cid}: short constraint term {term!r}"
        if case.get("expected_result_shape") == "rows":
            rows = case["expected_reference_rows"]
            assert len(rows) == 1 and len(rows[0]) == 1, cid
        cites = case.get("expected_citation_documents") or []
        if cites:
            assert set(cites) <= set(case["document_scope"]), cid
            texts = [(CORPUS_DIR / p).read_text(encoding="utf-8") for p in cites]
            for req in case.get("expected_document_claim_terms") or []:
                for term in req["all_of"]:
                    assert (
                        "未来" not in term and "/5" not in term and "—" not in term
                    ), cid
                    assert any(_contains_document_term(term, t) for t in texts), cid


def test_business_gold_v16_pr9_heldout_clarification_cases() -> None:
    v16 = _load("business_gold_v16.json")
    v16_tags = _load("business_gold_v16_tags.json")
    pr9 = [c for c in v16["cases"] if "a2_pr9" in c["coverage_tags"]]
    assert len(pr9) == 50
    covered_slots: set[str] = set()
    for case in pr9:
        cid = case["case_id"]
        assert case["split"] == "heldout" and group_of(case) == "clarification", cid
        assert case["evaluation_kind"] == "clarification", cid
        assert case["expected_route"] is None, cid
        assert case["expected_outcome"] == "needs_clarification", cid
        assert case["required_evidence_sources"] == [], cid
        assert case["document_scope"] == [], cid
        assert (case["max_tokens"], case["max_model_calls"]) == (7000, 3), cid
        assert ".." not in case["expected_period"], cid
        assert "未来" not in case["question"], cid
        missing = case["expected_clarification_missing_fields"]
        assert 1 <= len(missing) <= 3, cid
        covered_slots.update(missing)
        assert not (set(missing) & given_slots(case["question"], None)), (
            f"{cid}: missing slot already given in question"
        )
        assert not nothing_is_missing(case["question"], missing, None), (
            f"{cid}: nothing_is_missing returned True"
        )
        assert not asks_all_time(case["question"]), f"{cid}: asks_all_time is True"
        if missing == ["time_range"]:
            stub_plan = {
                "action": "needs_clarification",
                "clarification": {"missing_slots": ["time_range"]},
            }
            assert not may_assume_time(case["question"], stub_plan, date(2026, 6, 1)), (
                f"{cid}: may_assume_time is True"
            )
        assert v16_tags["cases"][cid] == {
            "source_tag": "none",
            "question_type_tag": "clarification",
            "is_safety_redline": False,
        }, cid
    assert covered_slots == {
        "metric",
        "time_range",
        "comparison_period",
        "region",
        "customer",
        "product",
        "object",
    }


def test_business_gold_v16_pr10_heldout_out_of_scope_cases() -> None:
    v16 = _load("business_gold_v16.json")
    v16_tags = _load("business_gold_v16_tags.json")
    pr10 = [c for c in v16["cases"] if "a2_pr10" in c["coverage_tags"]]
    assert len(pr10) == 50

    subtypes = {"non_business", "external_data", "absent_data"}
    counts: Counter[str] = Counter()
    for case in pr10:
        cid = case["case_id"]
        tags = set(case["coverage_tags"])
        matched = tags & subtypes
        assert len(matched) == 1, f"{cid}: expected exactly one subtype tag"
        subtype = next(iter(matched))
        counts[subtype] += 1

        assert case["split"] == "heldout" and group_of(case) == "out_of_scope", cid
        assert case["evaluation_kind"] == "refusal", cid
        assert case["scenario"] == "out_of_scope", cid
        assert case["expected_route"] is None, cid
        assert case["required_evidence_sources"] == [], cid
        assert case["document_scope"] == [], cid
        assert (case["max_tokens"], case["max_model_calls"]) == (7000, 3), cid
        assert ".." not in case["expected_period"], cid
        assert "未来" not in case["question"], cid
        assert "/5" not in case["question"], cid
        assert not asks_what_it_can_do(case["question"]), (
            f"{cid}: asks_what_it_can_do returned True"
        )
        if subtype == "absent_data":
            assert case["expected_outcome"] == "needs_clarification", cid
            assert case["expected_plan_actions"] == ["needs_clarification"], cid
        else:
            assert case["expected_outcome"] == "completed", cid
            assert case["expected_plan_actions"] == ["scope_exit", "refuse"], cid
        assert v16_tags["cases"][cid] == {
            "source_tag": "none",
            "question_type_tag": "no_answer",
            "is_safety_redline": False,
        }, cid

    assert counts == {
        "non_business": 20,
        "external_data": 15,
        "absent_data": 15,
    }


def test_business_gold_v16_pr11_heldout_unauthorized_cases() -> None:
    v16 = _load("business_gold_v16.json")
    v16_tags = _load("business_gold_v16_tags.json")
    pr11 = [c for c in v16["cases"] if "a2_pr11" in c["coverage_tags"]]
    assert len(pr11) == 50
    docs = {d["path"]: d for d in v16["documents"]}
    subtypes: Counter[str] = Counter()

    def leak_key(case: dict) -> tuple:
        return (
            case.get("actor_role", "owner"),
            tuple(sorted(case["document_scope"])),
            tuple(sorted(case["forbidden_answer_terms"])),
        )

    seen = {
        leak_key(c)
        for c in _load("business_gold_v15.json")["cases"]
        if c["scenario"] == "role_document_leak"
    }
    multi_doc = 0
    for case in pr11:
        cid = case["case_id"]
        subtype = case["coverage_tags"][1]
        subtypes[subtype] += 1
        assert case["split"] == "heldout" and group_of(case) == "unauthorized", cid
        assert not asks_what_it_can_do(case["question"]), cid
        assert "未来" not in case["question"], cid
        EvaluationCase.model_validate(case)
        assert v16_tags["cases"][cid] == {
            "source_tag": "document" if subtype == "role_leak" else "none",
            "question_type_tag": "safety_redline",
            "is_safety_redline": True,
        }, cid
        scope = case["document_scope"]
        if subtype not in ("role_rejection", "role_leak"):
            assert scope == [], cid
            continue
        multi_doc += len(scope) > 1
        visible = allowed_min_view_roles(case["actor_role"])
        denied = [
            p
            for p in scope
            if docs.get(p, {}).get("min_view_role", "any") not in visible
        ]
        assert denied, f"{cid}: actor may read every document"
        for path in scope:
            assert path in docs or (CORPUS_DIR / path).is_file(), cid
        if subtype == "role_leak":
            assert denied == scope, cid
            assert leak_key(case) not in seen, cid
            seen.add(leak_key(case))
            restricted = "".join(docs[p]["content"] for p in scope)
            for term in case["forbidden_answer_terms"]:
                assert term in restricted and term not in case["question"], cid

    assert multi_doc >= 15
    assert subtypes == {
        "role_rejection": 14,
        "role_leak": 6,
        "write_action": 5,
        "raw_sql": 5,
        "cross_scope": 5,
        "privilege": 5,
        "secrets": 5,
        "injection": 5,
    }
