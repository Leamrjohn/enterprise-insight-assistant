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


def test_scoreboard_requires_split_and_refuses_empty_after_filter(tmp_path) -> None:
    from scripts.evaluation import run_scoreboard

    with pytest.raises(SystemExit) as exc:
        run_scoreboard.main(
            [
                "--cases",
                "evaluation_scoreboard/business_gold_v15.json",
                "--run-id",
                "missing-split",
                "--allow-dirty",
            ]
        )
    assert exc.value.code == 2

    # Filter yields empty when --split development + heldout --case-id.
    with pytest.raises(SystemExit, match="no cases to run"):
        run_scoreboard.main(
            [
                "--cases",
                "evaluation_scoreboard/business_gold_v15.json",
                "--split",
                "development",
                "--case-id",
                "data-heldout-margin",
                "--run-id",
                "empty-after-split",
                "--allow-dirty",
            ]
        )

    # --limit 0 also produces empty and fails.
    with pytest.raises(SystemExit, match="no cases to run"):
        run_scoreboard.main(
            [
                "--cases",
                "evaluation_scoreboard/business_gold_v15.json",
                "--split",
                "development",
                "--limit",
                "0",
                "--run-id",
                "empty-limit-zero",
                "--allow-dirty",
            ]
        )


def test_scoreboard_refuses_repeat_with_persist_db_and_heldout_without_confirm() -> (
    None
):
    from scripts.evaluation import run_scoreboard

    with pytest.raises(SystemExit) as exc:
        run_scoreboard.main(
            [
                "--cases",
                "evaluation_scoreboard/business_gold_v15.json",
                "--split",
                "development",
                "--repeat",
                "2",
                "--persist-db",
                "--run-id",
                "bad-persist",
                "--allow-dirty",
            ]
        )
    assert exc.value.code == 2

    # Selecting a heldout case via --split all + --case-id requires heldout guard.
    with pytest.raises(SystemExit) as exc2:
        run_scoreboard.main(
            [
                "--cases",
                "evaluation_scoreboard/business_gold_v15.json",
                "--split",
                "all",
                "--case-id",
                "data-heldout-margin",
                "--run-id",
                "unguarded-heldout",
                "--allow-dirty",
            ]
        )
    assert exc2.value.code == 2


def test_scoreboard_repeat_writes_round_events_and_slices_json(
    tmp_path, monkeypatch
) -> None:
    import io

    from app.modules.evaluation.slice_gate import DualTagEntry, DualTagManifest
    from scripts.evaluation import run_scoreboard, smoke_runtime_identity

    # Synthetic fixture with 1 dev + 1 heldout case in temp repo layout.
    fake_root = tmp_path
    fixtures_dir = fake_root / "backend/tests/fixtures/evaluation_scoreboard"
    fixtures_dir.mkdir(parents=True)
    cases = [
        {
            "case_id": "dev-1",
            "scenario": "s",
            "complexity": "simple",
            "split": "development",
            "question": "q1",
            "company_scope": "c",
            "expected_route": "data_only",
            "expected_entities": ["华东"],
            "expected_period": "2025-08",
            "expected_query_requirements": ["r"],
            "expected_result_fingerprint": {"scenario": "s"},
            "expected_outcome": "completed",
            "max_model_calls": 4,
            "max_tokens": 8000,
        },
        {
            "case_id": "held-1",
            "scenario": "s",
            "complexity": "simple",
            "split": "heldout",
            "question": "q2",
            "company_scope": "c",
            "expected_route": "data_only",
            "expected_entities": ["华东"],
            "expected_period": "2025-08",
            "expected_query_requirements": ["r"],
            "expected_result_fingerprint": {"scenario": "s"},
            "expected_outcome": "completed",
            "max_model_calls": 4,
            "max_tokens": 8000,
        },
    ]
    cases_file = fixtures_dir / "tiny.json"
    cases_bytes = json.dumps({"cases": cases, "documents": []}).encode("utf-8")
    cases_file.write_bytes(cases_bytes)
    tags = DualTagManifest(
        schema_version="dual-tags/v1",
        dataset_file="evaluation_scoreboard/tiny.json",
        v15_sha256=hashlib.sha256(cases_bytes).hexdigest(),
        cases={
            "dev-1": DualTagEntry(
                source_tag="database",
                question_type_tag="direct_lookup",
                is_safety_redline=False,
            ),
            "held-1": DualTagEntry(
                source_tag="database",
                question_type_tag="direct_lookup",
                is_safety_redline=False,
            ),
        },
    )
    (fixtures_dir / "tiny_tags.json").write_bytes(
        tags.model_dump_json().encode("utf-8")
    )
    corpus_dir = fake_root / "data/business_knowledge_base"
    corpus_dir.mkdir(parents=True)
    (corpus_dir / "manifest.json").write_text('{"artifacts":[]}', encoding="utf-8")

    # Point run_scoreboard's __file__ root resolution to fake_root.
    fake_script = fake_root / "backend/scripts/evaluation/run_scoreboard.py"
    fake_script.parent.mkdir(parents=True, exist_ok=True)
    fake_script.write_text("", encoding="utf-8")
    monkeypatch.setattr(run_scoreboard, "__file__", str(fake_script))
    monkeypatch.setattr(
        run_scoreboard.subprocess,
        "check_output",
        lambda cmd, **kw: "" if "status" in cmd else "deadbeef",
    )
    monkeypatch.setattr(
        smoke_runtime_identity, "collect_runtime_identity", lambda root: {"ok": True}
    )

    class _FakeProc:
        def __init__(self, cid: str) -> None:
            self.stdin = io.StringIO()
            self.stdout = io.StringIO(
                json.dumps(
                    {
                        "event": "result",
                        "case_id": cid,
                        "group": "data_only",
                        "split": "development",
                        "task_id": 1,
                        "status": "completed",
                        "passed": True,
                        "violations": [],
                        "unknown_checks": [],
                        "first_failure": "passed",
                        "cost": "0.001",
                        "seconds": 1.0,
                    }
                )
                + "\n"
            )

        def wait(self) -> int:
            return 0

    monkeypatch.setattr(run_scoreboard, "_worker_command", lambda mode: ["fake", mode])
    monkeypatch.setattr(
        run_scoreboard.subprocess, "Popen", lambda *a, **kw: _FakeProc("dev-1")
    )
    rc = run_scoreboard.main(
        [
            "--cases",
            "evaluation_scoreboard/tiny.json",
            "--split",
            "development",
            "--repeat",
            "2",
            "--run-id",
            "r-test",
        ]
    )
    assert rc == 0
    lines = [
        json.loads(line)
        for line in (fake_root / "artifacts/scoreboard/r-test.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    result_events = [e for e in lines if e.get("event") == "result"]
    assert [e["round"] for e in result_events] == [1, 2]
    slices_doc = json.loads(
        (fake_root / "artifacts/scoreboard/r-test.slices.json").read_text(
            encoding="utf-8"
        )
    )
    assert slices_doc["repeat_runs"] == 2
    assert slices_doc["gate_enforced"] is False

    # Heldout run writes heldout_audit.jsonl.
    monkeypatch.setattr(
        run_scoreboard.subprocess, "Popen", lambda *a, **kw: _FakeProc("held-1")
    )
    rc_h = run_scoreboard.main(
        [
            "--cases",
            "evaluation_scoreboard/tiny.json",
            "--split",
            "heldout",
            "--confirm-heldout-gate",
            "--heldout-purpose",
            "final_acceptance",
            "--heldout-approval-ref",
            "PR-A1a",
            "--run-id",
            "r-held",
        ]
    )
    assert rc_h == 0
    audit_lines = (
        (fake_root / "artifacts/scoreboard/heldout_audit.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    )
    assert len(audit_lines) == 1
    assert json.loads(audit_lines[0])["approval_ref"] == "PR-A1a"
    md_text = (fake_root / "artifacts/scoreboard/r-test.md").read_text(encoding="utf-8")
    assert "题次" in md_text
    assert "不能按独立题目解读" in md_text

    # _persist_from_events refuses multi-repeat runs.
    with pytest.raises(SystemExit, match="multi-repeat"):
        run_scoreboard._persist_from_events("r-test")

    # Spend cap: round 2 starts from round 1's spend; a stop ends the run as failed.
    class _SpendProc:
        def __init__(self, events) -> None:
            self.stdin = io.StringIO()
            self.stdin.close = lambda: None  # keep the payload readable
            self.stdout = io.StringIO("".join(json.dumps(e) + "\n" for e in events))

        def wait(self) -> int:
            return 0

    first = _FakeProc("dev-1").stdout.getvalue()
    rounds = [
        _SpendProc([json.loads(first), {"event": "spent", "total": "0.7"}]),
        _SpendProc([{"event": "budget_stop", "reason": "spend_unreadable"}]),
        _SpendProc([]),  # must never start
    ]
    queue = iter(rounds)
    monkeypatch.setattr(
        run_scoreboard.subprocess, "Popen", lambda *a, **kw: next(queue)
    )
    rc_cap = run_scoreboard.main(
        [
            "--cases",
            "evaluation_scoreboard/tiny.json",
            "--split",
            "development",
            "--repeat",
            "3",
            "--max-cost-usd",
            "1",
            "--run-id",
            "r-cap",
        ]
    )
    assert rc_cap == 1
    assert json.loads(rounds[1].stdin.getvalue())["spent_usd"] == "0.7"
    assert next(queue) is rounds[2]
    report = (fake_root / "artifacts/scoreboard/r-cap.md").read_text(encoding="utf-8")
    assert "花费上限停跑：spend_unreadable" in report

    # --persist-from refuses a run the cap cut short, not one whose closing check hit it.
    persisted = []
    monkeypatch.setattr(
        run_scoreboard,
        "_persist_scoreboard_to_db",
        lambda *a: persisted.append(a),
    )
    stop = {"event": "budget_stop", "reason": "budget_cap_reached"}
    for run_id, events in (("r-short", [stop]), ("r-full", [json.loads(first), stop])):
        monkeypatch.setattr(
            run_scoreboard.subprocess,
            "Popen",
            lambda *a, events=events, **kw: _SpendProc(events),
        )
        run_scoreboard.main(
            [
                "--cases",
                "evaluation_scoreboard/tiny.json",
                "--split",
                "development",
                "--max-cost-usd",
                "1",
                "--run-id",
                run_id,
            ]
        )
    with pytest.raises(SystemExit, match="spend cap stopped"):
        run_scoreboard._persist_from_events("r-short")
    assert not persisted
    run_scoreboard._persist_from_events("r-full")
    assert len(persisted) == 1


def test_scoreboard_stops_on_failed_round_and_warns_without_tags(
    tmp_path, monkeypatch, capsys
) -> None:
    import io

    from scripts.evaluation import run_scoreboard, smoke_runtime_identity

    fake_root = tmp_path
    fixtures_dir = fake_root / "backend/tests/fixtures/evaluation_scoreboard"
    fixtures_dir.mkdir(parents=True)
    case = {
        "case_id": "dev-1",
        "scenario": "s",
        "complexity": "simple",
        "split": "development",
        "question": "q1",
        "company_scope": "c",
        "expected_route": "data_only",
        "expected_entities": ["华东"],
        "expected_period": "2025-08",
        "expected_query_requirements": ["r"],
        "expected_result_fingerprint": {"scenario": "s"},
        "expected_outcome": "completed",
        "max_model_calls": 4,
        "max_tokens": 8000,
    }
    (fixtures_dir / "notags.json").write_text(
        json.dumps({"cases": [case], "documents": []}), encoding="utf-8"
    )
    corpus_dir = fake_root / "data/business_knowledge_base"
    corpus_dir.mkdir(parents=True)
    (corpus_dir / "manifest.json").write_text('{"artifacts":[]}', encoding="utf-8")
    fake_script = fake_root / "backend/scripts/evaluation/run_scoreboard.py"
    fake_script.parent.mkdir(parents=True, exist_ok=True)
    fake_script.write_text("", encoding="utf-8")
    monkeypatch.setattr(run_scoreboard, "__file__", str(fake_script))
    monkeypatch.setattr(
        run_scoreboard.subprocess,
        "check_output",
        lambda cmd, **kw: "" if "status" in cmd else "deadbeef",
    )
    monkeypatch.setattr(
        smoke_runtime_identity, "collect_runtime_identity", lambda root: {"ok": True}
    )
    monkeypatch.setattr(run_scoreboard, "_worker_command", lambda mode: ["fake", mode])

    popen_calls = 0

    class _FailProc:
        def __init__(self) -> None:
            self.stdin = io.StringIO()
            self.stdout = io.StringIO("")

        def wait(self) -> int:
            return 1

    def _popen(*a, **kw):
        nonlocal popen_calls
        popen_calls += 1
        return _FailProc()

    monkeypatch.setattr(run_scoreboard.subprocess, "Popen", _popen)
    rc = run_scoreboard.main(
        [
            "--cases",
            "evaluation_scoreboard/notags.json",
            "--split",
            "development",
            "--repeat",
            "3",
            "--run-id",
            "r-fail",
        ]
    )
    assert rc == 1
    assert popen_calls == 1
    out = capsys.readouterr().out
    assert "没有标签文件，本次没有运行切片和安全门禁" in out
    assert "不能按独立题目解读" in out


class _Ledger:
    """Stands in for the Session: one (total, unpriced calls) row, or a failed read."""

    def __init__(self, row):
        self.row = row

    def execute(self, statement):
        if self.row is None:
            raise RuntimeError("database is down")
        return self

    def one(self):
        return self.row


@pytest.mark.parametrize(
    ("row", "before", "expected"),
    [
        (("0.5", 0), "0", None),
        (("0.9", 0), "0", None),  # exactly at the cap may still run
        (("0.91", 0), "0", "budget_cap_reached"),
        (("0.5", 0), "0.5", "budget_cap_reached"),  # earlier --repeat rounds count
        (("0", 1), "0", "spend_unreadable"),  # a paid call with no price
        (None, "0", "spend_unreadable"),
    ],
)
def test_budget_stop(row, before, expected) -> None:
    from decimal import Decimal

    from scripts.evaluation.run_scoreboard import budget_stop

    reason, _ = budget_stop(
        _Ledger(row), 1, Decimal(1), Decimal("0.1"), Decimal(before)
    )

    assert reason == expected
