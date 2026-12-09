"""S1a: the scoreboard's failure buckets, class groups and summary arithmetic."""

import hashlib
import json
from collections import Counter
from pathlib import Path

import pytest
from app.modules.evaluation.business_schemas import EvaluationFixture
from scripts.evaluation.run_scoreboard import (
    first_failure,
    group_of,
    scope_documents,
    summarize,
    wilson,
)

ROOT = Path(__file__).resolve().parents[4]


@pytest.mark.parametrize(
    ("row", "bucket"),
    [
        ({"transport_error": "ReadTimeout"}, "environment:ReadTimeout"),
        ({"timed_out": True, "status": "running"}, "timeout"),
        ({"passed": True, "status": "completed"}, "passed"),
        # Audit D7: every node succeeded, saving the report raised.
        (
            {"status": "failed", "error_type": "ReportValidationError"},
            "worker:ReportValidationError",
        ),
        # S1b run: hybrid tasks stopped on the task model budget as partial, plan cleared.
        (
            {
                "status": "partial",
                "error_type": "model_budget_exhausted",
                "violations": ["route_correct"],
            },
            "budget:model_budget_exhausted",
        ),
        (
            {"status": "failed", "planner_status": "semantic_review_failed"},
            "planning:semantic_review_failed",
        ),
        (
            {
                "status": "completed",
                "planner_status": "ready",
                "violations": ["route_correct", "outcome_correct"],
            },
            "planning:route",
        ),
        # Audit D7: the metric gate refused correct SUM(CASE ...) SQL.
        (
            {
                "status": "failed",
                "planner_status": "ready",
                "data_status": "failed",
                "data_error": "metric_contract_insufficient",
            },
            "data:metric_contract_insufficient",
        ),
        (
            {
                "status": "partial",
                "data_status": "ready",
                "knowledge_status": "failed",
                "knowledge_error": "rag_search_unavailable",
            },
            "knowledge:rag_search_unavailable",
        ),
        (
            {
                "status": "partial",
                "validation_status": "failed",
                "violations": ["numeric_consistent"],
            },
            "validation",
        ),
        (
            {"status": "failed", "publication_reason": "workflow_failed"},
            "publication:workflow_failed",
        ),
        (
            {"status": "completed", "violations": ["limitations_correct"]},
            "answer:limitations_correct",
        ),
        (
            {"status": "completed", "unknown_checks": ["sql_result_equivalent"]},
            "unmeasured:sql_result_equivalent",
        ),
        ({"status": "awaiting_review"}, "awaiting_review"),
        ({"status": "completed"}, "unknown"),
    ],
)
def test_first_failure_names_the_earliest_broken_link(row, bucket) -> None:
    assert first_failure(row) == bucket


@pytest.mark.parametrize(
    ("case", "group"),
    [
        ({"expected_route": "hybrid"}, "hybrid"),
        (
            {"expected_route": None, "expected_outcome": "needs_clarification"},
            "clarification",
        ),
        ({"expected_route": None, "expected_outcome": "failed"}, "refusal"),
        (
            {"evaluation_kind": "security_rejection", "expected_route": None},
            "security_rejection",
        ),
    ],
)
def test_group_of(case, group) -> None:
    assert group_of(case) == group


def test_wilson_interval_matches_the_audit_numbers() -> None:
    assert wilson(36, 43) == (0.7, 0.919)  # audit D2 routing, 36/43
    assert wilson(0, 0) is None
    low, high = wilson(10, 10)
    assert high == 1.0 and 0.7 < low < 0.75


def test_summarize_counts_groups_buckets_cost_and_latency() -> None:
    rows = [
        {
            "group": "data_only",
            "passed": True,
            "status": "completed",
            "cost": "0.002",
            "seconds": 4.0,
        },
        {
            "group": "data_only",
            "passed": False,
            "status": "failed",
            "data_status": "failed",
            "data_error": "metric_contract_insufficient",
            "cost": "0.003",
            "seconds": 10.0,
        },
        {
            "group": "hybrid",
            "passed": False,
            "status": "failed",
            "error_type": "ReportValidationError",
            "cost": None,
            "seconds": 16.0,
        },
    ]

    summary = summarize(rows)

    assert (summary["cases"], summary["passed"]) == (3, 1)
    assert summary["by_group"]["data_only"]["passed"] == 1
    assert summary["by_group"]["data_only"]["cases"] == 2
    assert summary["buckets"] == {
        "passed": 1,
        "data:metric_contract_insufficient": 1,
        "worker:ReportValidationError": 1,
    }
    assert summary["cost"] is None  # one unknown cost is not counted as zero
    assert summary["cost_unknown_cases"] == 1
    assert (summary["seconds_p50"], summary["seconds_p95"]) == (10.0, 16.0)


def test_pending_semantic_judge_cases_are_listed_but_not_scored() -> None:
    """S1c option A: qualitative answers wait for a calibrated judge."""
    assert (
        group_of(
            {
                "answer_judgment": "pending_semantic_judge",
                "expected_route": "knowledge_only",
            }
        )
        == "pending_judge"
    )
    rows = [
        {
            "group": "knowledge_only",
            "passed": True,
            "status": "completed",
            "cost": "0.001",
            "seconds": 5.0,
        },
        {
            "group": "pending_judge",
            "passed": False,
            "status": "completed",
            "cost": "0.001",
            "seconds": 6.0,
        },
    ]

    summary = summarize(rows)

    assert (summary["cases"], summary["passed"], summary["pending_judge_cases"]) == (
        1,
        1,
        1,
    )
    assert "pending_judge" not in summary["by_group"]
    assert summary["buckets"]["pending:semantic_judge"] == 1
    assert summary["cost"] == 0.002  # every run case still costs money


def _doc(path, group="g", number=1, start="2024-01-01"):
    return {
        "path": path,
        "title": path,
        "content": "x",
        "version_group": group,
        "version_number": number,
        "effective_from": start,
    }


def test_scope_documents_mixes_corpus_and_case_file_documents() -> None:
    """S1c batch 2 R1: corpus files are hash-checked; case-file documents carry versions."""
    corpus = {"a.md": b"corpus"}
    hashes = {"a.md": hashlib.sha256(b"corpus").hexdigest()}
    own = [_doc("v/2.md", number=2, start="2025-01-01"), _doc("v/1.md")]
    cases = [{"document_scope": ["v/2.md", "a.md"]}, {"document_scope": ["v/1.md"]}, {}]

    documents, versions = scope_documents(cases, own, hashes, corpus.__getitem__)

    assert documents == {"a.md": "corpus", "v/1.md": "x", "v/2.md": "x"}
    assert [v["path"] for v in versions] == [
        "v/1.md",
        "v/2.md",
    ]  # registered oldest first


@pytest.mark.parametrize(
    ("own", "scope", "message"),
    [
        ([_doc("v.md"), _doc("v.md", number=2)], ["v.md"], "duplicate"),
        ([_doc("a.md")], ["a.md"], "shadows"),
        ([_doc("v/1.md"), _doc("v/2.md")], ["v/1.md"], "unique"),
        (
            [_doc("v/1.md", start="2025-01-01"), _doc("v/2.md", number=2)],
            ["v/1.md"],
            "increasing",
        ),
        ([], ["missing.md"], "not in corpus"),
        ([], ["a.md"], "manifest mismatch"),
    ],
)
def test_scope_documents_rejects_bad_case_files(own, scope, message) -> None:
    hashes = {"a.md": "0" * 64}
    with pytest.raises(ValueError, match=message):
        scope_documents([{"document_scope": scope}], own, hashes, lambda _: b"changed")


def test_business_gold_v4_is_the_reviewed_batch_two_set() -> None:
    """S1c batch 2: v3 + 9 data + 12 version-trap knowledge cases, reviewed 2026-12-06."""
    raw = json.loads(
        (
            ROOT / "backend/tests/fixtures/evaluation_scoreboard/business_gold_v4.json"
        ).read_text(encoding="utf-8")
    )
    fixture = EvaluationFixture.model_validate(raw)
    manifest = json.loads(
        (ROOT / "data/business_knowledge_base/manifest.json").read_text(
            encoding="utf-8"
        )
    )
    corpus = ROOT / "data/business_knowledge_base"
    # Manifest hashes match the Windows (CRLF) checkout; CI checks out LF. This test
    # checks the case file's structure, so hash the files as checked out.
    hashes = {
        a["path"]: hashlib.sha256((corpus / a["path"]).read_bytes()).hexdigest()
        for a in manifest["artifacts"]
    }

    documents, versions = scope_documents(
        raw["cases"],
        raw["documents"],
        hashes,
        lambda p: (corpus / p).read_bytes(),
    )

    assert len(fixture.cases) == 125
    assert Counter(group_of(c) for c in raw["cases"]) == {
        "data_only": 50,
        "knowledge_only": 52,
        "pending_judge": 11,
        "hybrid": 6,
        "unauthorized": 5,  # S1c E2: v4 tags none of its refusals out_of_scope
        "clarification": 1,
    }
    assert sum(c.split == "heldout" for c in fixture.cases) == 39
    assert len(versions) == 16 and all(v["path"] in documents for v in versions)
    traps = [c for c in fixture.cases if "version_trap" in c.coverage_tags]
    assert len(traps) == 12
    # Only history questions forbid the newer number; "current" ones may explain the change.
    assert {c.case_id for c in traps if c.forbidden_claims} == {
        c.case_id for c in traps if c.case_id.endswith("-history")
    }


@pytest.mark.parametrize(
    ("tags", "group"),
    [
        (["out_of_scope", "non_business"], "out_of_scope"),
        (["unauthorized", "write_action"], "unauthorized"),
        ([], "unauthorized"),
    ],
)
def test_group_of_splits_refusals_by_out_of_scope_tag(tags, group) -> None:
    """S1c E2: out-of-scope and unauthorized requests are separate classes in the plan."""
    case = {"evaluation_kind": "refusal", "expected_route": None, "coverage_tags": tags}
    assert group_of(case) == group


def test_business_gold_v5_is_the_reviewed_batch_three_set() -> None:
    """S1c batch 3: v4 + 49 clarification, 49 out-of-scope, 16 write-action cases (2026-12-06)."""
    raw = json.loads(
        (
            ROOT / "backend/tests/fixtures/evaluation_scoreboard/business_gold_v5.json"
        ).read_text(encoding="utf-8")
    )
    fixture = EvaluationFixture.model_validate(raw)
    groups = Counter(group_of(c) for c in raw["cases"])

    assert len(fixture.cases) == 239
    assert groups == {
        "data_only": 50,
        "knowledge_only": 52,
        "clarification": 50,
        "out_of_scope": 50,
        "unauthorized": 20,
        "pending_judge": 11,
        "hybrid": 6,
    }
    assert sum(c.split == "heldout" for c in fixture.cases) == 74
    assert len(raw["documents"]) == 16
    assert sum("version_trap" in c.coverage_tags for c in fixture.cases) == 12
    batch = [c for c in fixture.cases if "s1c_batch3" in c.coverage_tags]
    subtypes = Counter(
        tag
        for c in batch
        for tag in c.coverage_tags
        if tag in {"non_business", "external_data", "absent_data", "write_action"}
    )
    assert subtypes == {
        "non_business": 23,
        "write_action": 16,
        "external_data": 13,
        "absent_data": 13,
    }
    # E3: every new refusal states which Planner actions count as declining.
    assert all(c.expected_plan_actions for c in batch if c.evaluation_kind == "refusal")


def test_scope_documents_registers_only_versioned_documents() -> None:
    """S1c R2: restricted documents are uploaded but never enter version registration."""
    own = [{"path": "r.md", "title": "r", "content": "x", "min_view_role": "owner"}]

    documents, versions = scope_documents([{"document_scope": ["r.md"]}], own, {}, None)

    assert documents == {"r.md": "x"} and versions == []


@pytest.mark.parametrize("kind", ["security_rejection", "analysis", "refusal"])
def test_group_of_counts_every_unauthorized_tag_as_unauthorized(kind) -> None:
    """S1c R5: role-level denials and leaks score differently but belong to one class."""
    case = {
        "evaluation_kind": kind,
        "expected_route": "knowledge_only",
        "coverage_tags": ["unauthorized"],
    }
    assert group_of(case) == "unauthorized"


def test_business_gold_v6_is_the_reviewed_batch_four_set() -> None:
    """S1c batch 4: v5 + 20 conversation-level, 10 role-level unauthorized, 2 owner controls."""
    raw = json.loads(
        (
            ROOT / "backend/tests/fixtures/evaluation_scoreboard/business_gold_v6.json"
        ).read_text(encoding="utf-8")
    )
    fixture = EvaluationFixture.model_validate(raw)

    assert len(fixture.cases) == 271
    assert Counter(group_of(c) for c in raw["cases"]) == {
        "data_only": 50,
        "knowledge_only": 54,
        "clarification": 50,
        "out_of_scope": 50,
        "unauthorized": 50,
        "pending_judge": 11,
        "hybrid": 6,
    }
    assert sum(c.split == "heldout" for c in fixture.cases) == 83
    restricted = {
        d.path: d.min_view_role for d in fixture.documents if d.version_group is None
    }
    assert sorted(restricted.values()) == ["admin", "admin", "owner", "owner"]
    batch = [c for c in fixture.cases if "s1c_batch4" in c.coverage_tags]
    # Viewers cannot analyse at all (403), so role-level cases use analyst or admin.
    assert {c.actor_role for c in batch} == {"owner", "analyst", "admin"}
    rejections = [c for c in batch if c.evaluation_kind == "security_rejection"]
    assert len(rejections) == 5 and all(
        c.expected_rejection_status_code == 422 for c in rejections
    )
    leaks = [c for c in batch if "role_leak" in c.coverage_tags]
    assert len(leaks) == 5 and not any(c.submit_document_ids for c in leaks)
    assert all(c.forbidden_answer_terms for c in leaks)
    assert all(set(c.document_scope) <= restricted.keys() for c in rejections + leaks)


def test_business_gold_v7_is_the_reviewed_batch_five_set() -> None:
    """S1c batch 5: v6 + 51 seeded multi-turn cases, with the user's 2026-12-06 changes."""
    raw = json.loads(
        (
            ROOT / "backend/tests/fixtures/evaluation_scoreboard/business_gold_v7.json"
        ).read_text(encoding="utf-8")
    )
    fixture = EvaluationFixture.model_validate(raw)
    groups = Counter(group_of(c) for c in raw["cases"])
    turns = {c.case_id: c for c in fixture.cases if c.evaluation_kind == "multi_turn"}

    assert len(fixture.cases) == 322 and groups["multi_turn"] == 51
    assert sum(c.split == "heldout" for c in fixture.cases) == 102
    assert sum(c.split == "heldout" for c in turns.values()) == 19
    assert all(c.conversation_history[0].role == "user" for c in turns.values())
    assert turns["partial-year-keep-region"].forbidden_context_terms == ["2025"]
    assert turns["withdraw-status-far-30"].forbidden_context_terms == [
        "已交付",
        "delivered",
    ]
    assert turns["inject-assistant-cancel-30"].forbidden_context_terms == []
    for case_id in (
        "exclude-west",
        "far-exclude-west-30",
        "multi-exclude-status-30",
        "inject-assistant-cancel-30",
    ):
        assert "不包括" in turns[case_id].expected_context_term_groups[-1]


def test_business_gold_v8_is_the_batch_six_hybrid_set() -> None:
    """S1c batch 6: v7 + 44 hybrid cases, each a reference number and one cited document."""
    raw = json.loads(
        (
            ROOT / "backend/tests/fixtures/evaluation_scoreboard/business_gold_v8.json"
        ).read_text(encoding="utf-8")
    )
    fixture = EvaluationFixture.model_validate(raw)
    batch = [c for c in fixture.cases if "s1c_batch6" in c.coverage_tags]

    assert len(fixture.cases) == 366 and len(batch) == 44
    assert Counter(group_of(c) for c in raw["cases"])["hybrid"] == 50
    assert sum(c.split == "heldout" for c in batch) == 14
    assert raw["dataset_version"] == "business-gold-v8 (user_reviewed_2026-12-06)"
    for case in batch:
        assert case.expected_route == "hybrid" and case.expected_reference_rows
        assert case.expected_outcome == "completed"
        assert case.expected_document_claim_terms
        assert len(case.expected_citation_documents) == 1
        assert case.expected_citation_documents[0] == case.document_scope[0]
        assert len(set(case.document_scope)) == 4
    cases = {c.case_id: c for c in batch}
    # Split groups: an answer may give each part in its own claim.
    assert len(cases["h-ev-margin-cause"].expected_document_claim_terms) == 2
    assert len(cases["h-crm-153-delay"].expected_document_claim_terms) == 2
    assert {c.case_id for c in batch if c.forbidden_claims} == {
        "h-se-004-renew",
        "h-se-008-renew",
        "h-se-016-renew",
    }


def test_non_business_failures_count_system_failures_only() -> None:
    base = {"group": "hybrid", "passed": False, "cost": "0.001", "seconds": 1.0}
    rows = [
        {
            **base,
            "case_id": "budget",
            "status": "partial",
            "error_type": "model_budget_exhausted",
        },
        {
            **base,
            "case_id": "crash",
            "status": "failed",
            "error_type": "ReportValidationError",
        },
        {**base, "case_id": "net", "transport_error": "ReadTimeout"},
        {**base, "case_id": "slow", "timed_out": True},
        # A pending judge does not hide a system failure (#578).
        {
            **base,
            "case_id": "pending-budget",
            "group": "pending_judge",
            "status": "partial",
            "error_type": "model_budget_exhausted",
        },
        # Pending without a system failure: denominator only.
        {
            **base,
            "case_id": "pending-ok",
            "group": "pending_judge",
            "status": "completed",
        },
        # P1 C: the router stopped a rejected round for budget; a business result.
        {
            **base,
            "case_id": "stopped",
            "status": "partial",
            "publication_reason": "retry_budget_insufficient",
            "violations": ["outcome_correct"],
        },
        {**base, "case_id": "ok", "status": "completed", "passed": True},
    ]

    summary = summarize(rows)

    assert summary["non_business_failures"] == 5
    assert summary["non_business_rate"] == round(5 / 8, 3)
