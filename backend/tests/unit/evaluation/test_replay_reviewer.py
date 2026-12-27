"""Unit tests for offline read-only reviewer replay (scripts.evaluation.replay_reviewer)."""

from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from app.modules.reporting.citation_validation import validate_citations
from app.modules.workflow.models import AnalysisTask
from scripts.evaluation.replay_reviewer import (
    ReplaySemanticReviewError,
    _ReplaySemanticReviewer,
    build_readonly_citation_validator,
    load_case_splits,
    parse_case_id_from_title,
    replay_task,
    replay_tasks,
)


def _task(
    *,
    task_id: int,
    company_id: int | None,
    user_id: int | None,
    question: str = "2024年6月差旅住宿标准是多少？",
    status: str = "completed",
    error_type: str | None = None,
    result_data: dict | None = None,
) -> AnalysisTask:
    return AnalysisTask(
        id=task_id,
        company_id=company_id,
        user_id=user_id or 1,
        question=question,
        status=status,
        error_type=error_type,
        result_data=result_data,
        created_at=datetime(2026, 12, 20, tzinfo=timezone.utc),
    )


class _FakeQuery:
    def __init__(self, rows: list) -> None:
        self._rows = rows

    def filter(self, *_args, **_kwargs) -> _FakeQuery:
        return self

    def all(self) -> list:
        return list(self._rows)


class _FakeDB:
    """Minimal in-memory Session double for unit testing without Postgres."""

    def __init__(
        self,
        *,
        docs: dict[int, tuple[int, date | None, date | None]] | None = None,
        chunks: dict[int, tuple[int, int]] | None = None,
        visible_docs: dict[tuple[int, int], set[int]] | None = None,
        users: dict[int, str] | None = None,
        companies: dict[int, str] | None = None,
        tasks: list[tuple[AnalysisTask, str | None]] | None = None,
    ) -> None:
        self.info: dict[str, object] = {}
        self.executed: list[tuple[str, dict | None]] = []
        self.committed = False
        self.rolled_back = False
        self._docs = docs or {}
        self._chunks = chunks or {}
        self._visible_docs = visible_docs or {}
        self._users = users or {}
        self._companies = companies or {}
        self._tasks = tasks or []

    def execute(self, stmt, params=None):
        sql = str(stmt)
        self.executed.append((sql, params))
        if "set_config" in sql and params and "company_id" in params:
            self.info["last_guc"] = params["company_id"]
        if "FROM documents" in sql.lower() or "documents.effective_from" in sql.lower():
            cid = self.info.get("tenant_company_id")
            rows = [
                (did, eff_from, eff_to)
                for did, (doc_cid, eff_from, eff_to) in sorted(self._docs.items())
                if doc_cid == cid
            ]
            return SimpleNamespace(all=lambda: rows)
        return SimpleNamespace(all=lambda: list(self._tasks))

    def query(self, *entities):
        names = [getattr(e, "key", str(e)) for e in entities]
        if "id" in names and "document_id" in names:
            cid = self.info.get("tenant_company_id")
            rows = [
                (chunk_id, doc_id)
                for chunk_id, (chunk_cid, doc_id) in sorted(self._chunks.items())
                if cid is None or chunk_cid == cid
            ]
            return _FakeQuery(rows)
        return _FakeQuery([])

    def get(self, model, pk):
        name = model.__name__
        if name == "User":
            mode = self._users.get(pk)
            return SimpleNamespace(default_output_mode=mode) if mode else None
        if name == "Company":
            pol = self._companies.get(pk)
            return SimpleNamespace(review_policy=pol) if pol else None
        return None

    def commit(self) -> None:
        self.committed = True

    def rollback(self) -> None:
        self.rolled_back = True


def test_parse_case_id_and_load_splits(tmp_path: Path) -> None:
    assert (
        parse_case_id_from_title("scoreboard-abc123 h-ar-046-tier") == "h-ar-046-tier"
    )
    assert parse_case_id_from_title("normal chat") is None
    assert parse_case_id_from_title(None) is None

    fixture = tmp_path / "cases.json"
    fixture.write_text(
        json.dumps(
            {
                "cases": [
                    {"case_id": "c1", "split": "development", "question": "secret-q"},
                    {"case_id": "c2", "split": "heldout", "question": "heldout-q"},
                ]
            }
        ),
        encoding="utf-8",
    )
    assert load_case_splits(fixture) == {"c1": "development", "c2": "heldout"}


def test_fake_semantic_reviewer_fail_closed_and_no_inference() -> None:
    reviewer = _ReplaySemanticReviewer(stored_review=None, stored_error=None)
    with pytest.raises(ReplaySemanticReviewError):
        reviewer.review_evidence(question="x")
    with pytest.raises(AssertionError):
        reviewer.write_inferences(question="x")


def test_tenant_scope_reset_sequence_and_company_none_fail_closed() -> None:
    """Task A (co 1) -> Task B (co 2) -> Task C (company_id None) clears GUC cleanly."""
    db = _FakeDB(
        docs={
            10: (1, date(2024, 1, 1), date(2024, 12, 31)),
            20: (2, date(2025, 1, 1), None),
        },
        chunks={101: (1, 10), 201: (2, 20)},
    )
    knowledge_doc_10 = {
        "status": "ready",
        "answer": "标准为450元。[引用:101]",
        "evidences": [
            {"chunk_id": 101, "document_id": 10, "content": "每晚450元", "score": 0.9}
        ],
    }
    sem_supported = {
        "verdict": "supported",
        "reason": "ok",
        "limitations": [],
        "supported_document_chunk_ids": [101],
    }

    def _vis(_db, *, company_id: int, user_id: int, document_ids):
        if company_id == 1 and user_id == 7:
            return set(document_ids) & {10}
        if company_id == 2 and user_id == 8:
            return set(document_ids) & {20}
        return set()

    with (
        patch("scripts.evaluation.replay_reviewer.standing_citations", return_value={}),
        patch(
            "scripts.evaluation.replay_reviewer.visible_document_ids", side_effect=_vis
        ),
        patch(
            "app.modules.reporting.reviewer_agent.SemanticReviewService",
            side_effect=AssertionError(
                "must never instantiate real SemanticReviewService"
            ),
        ),
    ):
        task_a = _task(
            task_id=1,
            company_id=1,
            user_id=7,
            question="标准是多少？",
            result_data={
                "plan": {
                    "route": "knowledge_only",
                    "intent": {"kind": "document_question"},
                },
                "knowledge_result": knowledge_doc_10,
                "review_result": {"semantic_review": sem_supported},
            },
        )
        res_a = replay_task(
            db,
            task_a,
            frozen_chunks_loader=lambda *_a, **_k: {101},
        )
        assert db.info["tenant_company_id"] == 1
        assert res_a["evidence_complete"] is True
        assert res_a["drop_step"] == "passed"

        task_b = _task(
            task_id=2,
            company_id=2,
            user_id=8,
            question="标准是多少？",
            result_data={
                "plan": {
                    "route": "knowledge_only",
                    "intent": {"kind": "document_question"},
                },
                "knowledge_result": {
                    "status": "ready",
                    "answer": "标准为520元。[引用:201]",
                    "evidences": [
                        {
                            "chunk_id": 201,
                            "document_id": 20,
                            "content": "每晚520元",
                            "score": 0.9,
                        }
                    ],
                },
                "review_result": {
                    "semantic_review": {
                        **sem_supported,
                        "supported_document_chunk_ids": [201],
                    }
                },
            },
        )
        res_b = replay_task(
            db,
            task_b,
            frozen_chunks_loader=lambda *_a, **_k: {201},
        )
        assert db.info["tenant_company_id"] == 2
        assert res_b["evidence_complete"] is True

        # Task C has company_id=None: must clear GUC and fail-closed on citations/frozen scope.
        task_c = _task(
            task_id=3,
            company_id=None,
            user_id=7,
            question="标准是多少？",
            result_data={
                "plan": {
                    "route": "knowledge_only",
                    "intent": {"kind": "document_question"},
                },
                "knowledge_result": knowledge_doc_10,
                "review_result": {"semantic_review": sem_supported},
            },
        )
        res_c = replay_task(db, task_c)
        assert "tenant_company_id" not in db.info
        assert db.info.get("last_guc") == ""
        assert res_c["validation_passed"] is False
        assert res_c["evidence_complete"] is False
        assert not db.committed
        assert not db.rolled_back


def test_awaiting_review_report_draft_and_asked_question_period() -> None:
    """Reads report_draft when report is None, and passes asked_question for period check."""
    db = _FakeDB(
        docs={5: (1, date(2024, 1, 1), date(2024, 12, 31))},
        chunks={50: (1, 5)},
        companies={1: "strict"},
    )
    task = _task(
        task_id=11,
        company_id=1,
        user_id=9,
        question="华东区2025年8月已交付订单销售额是多少？",
        status="awaiting_review",
        result_data={
            "plan": {
                "route": "data_only",
                "resolved_question": "华东区2025年8月已交付订单销售额是多少？",
            },
            "data_result": {
                "status": "ready",
                "evidence": [
                    {
                        "purpose": "华东区2025年8月销售额",
                        "sql": (
                            "SELECT SUM(o.total_amount) FROM sales_orders o "
                            "WHERE o.order_date >= '2025-08-01' AND o.order_date < '2025-09-01'"
                        ),
                        "columns": ["revenue"],
                        "rows": [[1847604.72]],
                        "metric_assessment": {
                            "status": "supported",
                            "metric_definition_ref": "revenue/v1",
                            "time_column": "sales_orders.order_date",
                            "reason": "ok",
                        },
                    }
                ],
            },
            "report": None,
            "report_draft": {
                "limitations": [
                    {"code": "assumption", "message": "假设说明", "next_step": "无需"}
                ]
            },
            "terminal_result": {"outcome": "completed"},
            "suspected_data_present": True,
        },
    )
    res = replay_task(db, task, frozen_chunks_loader=lambda *_a, **_k: set())
    assert res["data_kept"] is True
    assert res["numbers_valid"] is True
    assert res["validation_passed"] is True
    assert res["replayed_task_status"] == "awaiting_review"
    assert res["publication_reason"] == "review_policy_strict"
    assert res["evidence_complete"] is True


def test_readonly_citation_validator_parity_with_validate_citations() -> None:
    """Read-only validator matches validate_citations on empty, out-of-scope, invisible, and standing."""
    db = _FakeDB(chunks={10: (1, 100), 20: (2, 200)})

    def _vis(_db, *, company_id: int, user_id: int, document_ids):
        if company_id == 1 and user_id == 5:
            return set(document_ids) & {100, 300}
        return set()

    def _standing(_db, *, company_id: int, citations):
        return {c["chunk_id"]: 300 for c in citations if c.get("chunk_id") == 30}

    evidences = [
        {"chunk_id": 10, "document_id": 100, "source": "doc-a"},
        {"chunk_id": 30, "document_id": 300, "source": "doc-reindexed"},
    ]
    validator = build_readonly_citation_validator(db, company_id=1, evidences=evidences)
    none_validator = build_readonly_citation_validator(
        db, company_id=None, evidences=evidences
    )

    with (
        patch(
            "scripts.evaluation.replay_reviewer.standing_citations",
            side_effect=_standing,
        ),
        patch(
            "scripts.evaluation.replay_reviewer.visible_document_ids", side_effect=_vis
        ),
        patch(
            "app.modules.reporting.citation_validation.SessionLocal", return_value=db
        ),
        patch(
            "app.modules.reporting.citation_validation.standing_citations",
            side_effect=_standing,
        ),
        patch(
            "app.modules.reporting.citation_validation.visible_document_ids",
            side_effect=_vis,
        ),
    ):
        db.close = lambda: None  # type: ignore[method-assign]
        for answer, uid, allowed in [
            ("无引用文本", 5, {10}),
            ("超范围 [引用:99]", 5, {10}),
            ("跨公司 [引用:20]", 5, {10, 20}),
            ("角色不足 [引用:10]", 999, {10}),
            ("重索引命中 [引用:30]", 5, {30}),
        ]:
            assert validator(
                answer, uid, allowed_chunk_ids=allowed
            ) == validate_citations(
                answer,
                uid,
                company_id=1,
                allowed_chunk_ids=allowed,
                evidences=evidences,
            )
        # company_id=None: empty citations pass, non-empty citations fail-closed
        assert none_validator(
            "无引用文本", 5, allowed_chunk_ids={10}
        ) == validate_citations(
            "无引用文本",
            5,
            company_id=None,
            allowed_chunk_ids={10},
            evidences=evidences,
        )
        assert none_validator(
            "有引用 [引用:10]", 5, allowed_chunk_ids={10}
        ) == validate_citations(
            "有引用 [引用:10]",
            5,
            company_id=None,
            allowed_chunk_ids={10},
            evidences=evidences,
        )


def test_replay_tasks_deterministic_and_report_rejected_priority() -> None:
    """Two runs on identical input produce byte-identical JSON; report_rejected precedes validation."""
    db = _FakeDB(
        docs={1: (1, date(2024, 1, 1), date(2024, 12, 31))},
        chunks={11: (1, 1)},
    )
    t1 = _task(
        task_id=2,
        company_id=1,
        user_id=5,
        status="needs_clarification",
        result_data={"plan": {"action": "clarify"}},
    )
    t2 = _task(
        task_id=1,
        company_id=1,
        user_id=5,
        question="2024年6月差旅住宿标准是多少？",
        result_data={
            "plan": {
                "route": "knowledge_only",
                "intent": {"kind": "document_question"},
            },
            "knowledge_result": {
                "status": "ready",
                "answer": "标准为450元。[引用:11]",
                "evidences": [
                    {
                        "chunk_id": 11,
                        "document_id": 1,
                        "content": "每晚450元",
                        "score": 0.9,
                    }
                ],
            },
            "review_result": {
                "semantic_review": {
                    "verdict": "supported",
                    "reason": "ok",
                    "limitations": [],
                    "supported_document_chunk_ids": [11],
                }
            },
        },
    )
    db._tasks = [(t1, "scoreboard-1 case-b"), (t2, "scoreboard-1 case-a")]

    with (
        patch("scripts.evaluation.replay_reviewer.standing_citations", return_value={}),
        patch(
            "scripts.evaluation.replay_reviewer.visible_document_ids", return_value={1}
        ),
    ):
        run1 = replay_tasks(
            db,
            case_splits={"case-a": "development", "case-b": "heldout"},
            enforce_readonly_tx=False,
            # Empty frozen scope triggers ReportValidationError -> publication:report_rejected
            frozen_chunks_loader=lambda *_a, **_k: set(),
        )
        run2 = replay_tasks(
            db,
            case_splits={"case-a": "development", "case-b": "heldout"},
            enforce_readonly_tx=False,
            frozen_chunks_loader=lambda *_a, **_k: set(),
        )

    bytes1 = json.dumps(run1, ensure_ascii=False, sort_keys=True)
    bytes2 = json.dumps(run2, ensure_ascii=False, sort_keys=True)
    assert bytes1 == bytes2
    assert [r["task_id"] for r in run1["records"]] == [1, 2]
    assert run1["records"][0]["drop_step"] == "publication:report_rejected"
    assert run1["records"][1]["drop_step"] == "planner:clarification"
    assert run1["summary"]["by_split"]["development"]["knowledge_dropped"] == 1


def test_no_records_hybrid_dropped_docs_and_retryable_reraise() -> None:
    """Covers no_records branch, hybrid partial dropping docs, and RetryableModelError reraise."""
    db = _FakeDB(
        docs={1: (1, date(2024, 1, 1), date(2024, 12, 31))},
        chunks={11: (1, 1)},
    )
    # 1) Hybrid with no_matching_records (empty evidence list) + valid doc -> keeps document
    no_records_task = _task(
        task_id=10,
        company_id=1,
        user_id=5,
        question="华东区2020年1月销售额是多少？",
        result_data={
            "plan": {"route": "hybrid"},
            "data_result": {
                "status": "insufficient_evidence",
                "error_code": "no_matching_records",
                "evidence": [],
            },
            "knowledge_result": {
                "status": "ready",
                "answer": "标准为450元。[引用:11]",
                "evidences": [
                    {
                        "chunk_id": 11,
                        "document_id": 1,
                        "content": "每晚450元",
                        "score": 0.9,
                    }
                ],
            },
            "review_result": {
                "semantic_review": {
                    "verdict": "partial",
                    "reason": "only doc",
                    "limitations": ["无数据"],
                    "supported_document_chunk_ids": [11],
                }
            },
        },
    )
    # 2) Hybrid with data + partial semantic review -> ReviewerAgent drops docs
    dropped_docs_task = _task(
        task_id=11,
        company_id=1,
        user_id=5,
        question="2025年8月华东区销售额是多少？",
        result_data={
            "plan": {"route": "hybrid"},
            "data_result": {
                "status": "ready",
                "evidence": [
                    {
                        "purpose": "销售额",
                        "sql": "SELECT SUM(total_amount) FROM sales_orders WHERE order_date >= '2025-08-01' AND order_date < '2025-09-01'",
                        "columns": ["revenue"],
                        "rows": [[100.0]],
                        "metric_assessment": {
                            "status": "supported",
                            "metric_definition_ref": "revenue/v1",
                            "time_column": "sales_orders.order_date",
                            "reason": "ok",
                        },
                    }
                ],
            },
            "knowledge_result": {
                "status": "ready",
                "answer": "可能受竞争影响。[引用:11]",
                "evidences": [
                    {
                        "chunk_id": 11,
                        "document_id": 1,
                        "content": "每晚450元",
                        "score": 0.9,
                    }
                ],
            },
            "review_result": {
                "semantic_review": {
                    "verdict": "partial",
                    "reason": "partial",
                    "limitations": ["需核实"],
                    "supported_document_chunk_ids": [11],
                }
            },
        },
    )
    # 3) RetryableModelError with knowledge_support_unverified -> reraised cleanly
    reraised_task = _task(
        task_id=12,
        company_id=1,
        user_id=5,
        question="标准是多少？",
        result_data={
            "plan": {
                "route": "knowledge_only",
                "intent": {"kind": "document_question"},
            },
            "knowledge_result": {
                "status": "ready",
                "error_code": "knowledge_support_unverified",
                "answer": "标准为450元。[引用:11]",
                "evidences": [
                    {
                        "chunk_id": 11,
                        "document_id": 1,
                        "content": "每晚450元",
                        "score": 0.9,
                    }
                ],
            },
            "review_result": {
                "semantic_review": None,
                "semantic_review_error": "证据语义复核未完成: RetryableModelError: timeout",
            },
        },
    )
    with (
        patch("scripts.evaluation.replay_reviewer.standing_citations", return_value={}),
        patch(
            "scripts.evaluation.replay_reviewer.visible_document_ids", return_value={1}
        ),
    ):
        r1 = replay_task(
            db, no_records_task, frozen_chunks_loader=lambda *_a, **_k: {11}
        )
        r2 = replay_task(
            db, dropped_docs_task, frozen_chunks_loader=lambda *_a, **_k: {11}
        )
        r3 = replay_task(db, reraised_task, frozen_chunks_loader=lambda *_a, **_k: {11})

    assert r1["knowledge_kept"] is True
    assert r1["drop_step"] == "data:no_matching_records"
    assert r2["data_kept"] is True
    assert r2["knowledge_had_evidences"] is True
    assert r2["knowledge_dropped"] is True
    assert r2["drop_step"] == "reviewer:dropped_documents"
    assert r3["drop_step"] == "reviewer:semantic_review_reraised"
