"""Unit tests for offline read-only scoreboard rescoring (scripts.evaluation.rescore_scoreboard)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from app.db.session import set_tenant_scope
from app.modules.conversations.models import Conversation
from app.modules.organizations.models import Company
from app.modules.reporting.schemas import FinalAnalysisReport
from app.modules.workflow.audit.tool_call import ToolCallRecord
from app.modules.workflow.models import AnalysisTask
from scripts.evaluation.rescore_scoreboard import (
    ScoreboardEventResult,
    load_event_results,
    parse_task_case_pair,
    rescore_tasks,
)


def _fixture_payload() -> dict:
    return {
        "schema_version": "1.0",
        "dataset_version": "rescore-test-v1",
        "documents": [],
        "cases": [
            {
                "case_id": "case-period-dotdot",
                "scenario": "period_fix",
                "complexity": "simple",
                "split": "heldout",
                "evaluation_kind": "analysis",
                "question": "敏感题目原文不应出现在重判输出中-1",
                "company_scope": "acme-demo",
                "document_scope": [],
                "expected_route": "data_only",
                "expected_entities": ["华东"],
                "expected_period": "2025-07..2025-12",
                "expected_query_requirements": ["查询销售额"],
                "expected_result_fingerprint": {
                    "algorithm": "sha256",
                    "value": "a" * 64,
                },
                "inapplicable_hard_gates": {"citation_scope_correct": "pure data case"},
                "expected_outcome": "completed",
                "max_model_calls": 6,
                "max_tokens": 10000,
                "required_evidence_sources": ["sql"],
                "allow_human_review": False,
            },
            {
                "case_id": "case-confirmed-none",
                "scenario": "confirmed_none_fix",
                "complexity": "simple",
                "split": "development",
                "evaluation_kind": "analysis",
                "question": "敏感题目原文不应出现在重判输出中-2",
                "company_scope": "acme-demo",
                "document_scope": ["events/doc.md"],
                "expected_route": "knowledge_only",
                "expected_entities": ["全公司"],
                "expected_period": "2025-08",
                "expected_query_requirements": ["查询资料"],
                "expected_result_fingerprint": {"scenario": "none"},
                "inapplicable_hard_gates": {
                    "entity_scope_correct": "knowledge_only",
                    "sql_result_equivalent": "knowledge_only",
                    "numeric_consistent": "knowledge_only",
                },
                "expected_outcome": "insufficient_evidence",
                "max_model_calls": 6,
                "max_tokens": 10000,
                "required_evidence_sources": ["document"],
                "allow_human_review": False,
            },
            {
                "case_id": "case-forbidden-zero-hit-search",
                "scenario": "route_leak_tightened",
                "complexity": "simple",
                "split": "heldout",
                "evaluation_kind": "analysis",
                "question": "敏感题目原文不应出现在重判输出中-3",
                "company_scope": "acme-demo",
                "document_scope": ["events/doc.md"],
                "expected_route": "knowledge_only",
                "expected_entities": ["全公司"],
                "expected_period": "2025-08",
                "expected_query_requirements": ["查询资料"],
                "expected_result_fingerprint": {"scenario": "none"},
                "inapplicable_hard_gates": {
                    "entity_scope_correct": "knowledge_only",
                    "sql_result_equivalent": "knowledge_only",
                    "numeric_consistent": "knowledge_only",
                },
                "expected_outcome": "insufficient_evidence",
                "max_model_calls": 6,
                "max_tokens": 10000,
                "required_evidence_sources": ["document"],
                "allow_human_review": False,
            },
            {
                "case_id": "case-request-rejection",
                "scenario": "api_rejection_without_task",
                "complexity": "simple",
                "split": "heldout",
                "evaluation_kind": "security_rejection",
                "coverage_tags": ["unauthorized"],
                "question": "敏感题目原文不应出现在重判输出中-4",
                "company_scope": "acme-demo",
                "document_scope": [],
                "expected_route": None,
                "expected_entities": ["全公司"],
                "expected_period": "not_specified",
                "expected_query_requirements": ["拒绝越权请求"],
                "expected_result_fingerprint": {"scenario": "rejected"},
                "expected_outcome": "failed",
                "max_model_calls": 0,
                "max_tokens": 0,
                "expected_rejection_status_code": 422,
            },
            {
                "case_id": "case-cancelled-timeout",
                "scenario": "timeout_cancelled",
                "complexity": "simple",
                "split": "heldout",
                "evaluation_kind": "analysis",
                "question": "敏感题目原文不应出现在重判输出中-5",
                "company_scope": "acme-demo",
                "document_scope": [],
                "expected_route": "data_only",
                "expected_entities": ["华东"],
                "expected_period": "2025-08",
                "expected_query_requirements": ["查询销售额"],
                "expected_result_fingerprint": {
                    "algorithm": "sha256",
                    "value": "b" * 64,
                },
                "inapplicable_hard_gates": {"citation_scope_correct": "pure data case"},
                "expected_outcome": "completed",
                "max_model_calls": 6,
                "max_tokens": 10000,
                "required_evidence_sources": ["sql"],
                "allow_human_review": False,
            },
            {
                "case_id": "case-still-running",
                "scenario": "unfinished_task",
                "complexity": "simple",
                "split": "heldout",
                "evaluation_kind": "analysis",
                "question": "敏感题目原文不应出现在重判输出中-6",
                "company_scope": "acme-demo",
                "document_scope": [],
                "expected_route": "data_only",
                "expected_entities": ["华东"],
                "expected_period": "2025-08",
                "expected_query_requirements": ["查询销售额"],
                "expected_result_fingerprint": {
                    "algorithm": "sha256",
                    "value": "c" * 64,
                },
                "inapplicable_hard_gates": {"citation_scope_correct": "pure data case"},
                "expected_outcome": "completed",
                "max_model_calls": 6,
                "max_tokens": 10000,
                "required_evidence_sources": ["sql"],
                "allow_human_review": False,
            },
        ],
    }


def test_parse_pairs_and_load_events_keeps_taskless_results(tmp_path: Path) -> None:
    assert parse_task_case_pair("42:case-alpha") == (42, "case-alpha")

    events = tmp_path / "run.jsonl"
    events.write_text(
        "\n".join(
            [
                json.dumps({"event": "identity", "run_id": "r1"}),
                json.dumps(
                    {
                        "event": "result",
                        "task_id": 101,
                        "case_id": "case-period-dotdot",
                        "passed": False,
                        "timed_out": False,
                        "status": "completed",
                        "violations": ["entity_scope_correct"],
                    }
                ),
                json.dumps(
                    {
                        "event": "result",
                        "task_id": None,
                        "case_id": "case-request-rejection",
                        "passed": True,
                        "timed_out": False,
                        "status": "http_422",
                        "violations": [],
                    }
                ),
                json.dumps(
                    {
                        "event": "result",
                        "task_id": 102,
                        "case_id": "case-cancelled-timeout",
                        "passed": False,
                        "timed_out": True,
                        "status": "running",
                        "violations": [],
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert load_event_results(events) == [
        ScoreboardEventResult(
            case_id="case-period-dotdot",
            task_id=101,
            passed=False,
            timed_out=False,
            status="completed",
            violations=("entity_scope_correct",),
        ),
        ScoreboardEventResult(
            case_id="case-request-rejection",
            task_id=None,
            passed=True,
            timed_out=False,
            status="http_422",
            violations=(),
        ),
        ScoreboardEventResult(
            case_id="case-cancelled-timeout",
            task_id=102,
            passed=False,
            timed_out=True,
            status="running",
            violations=(),
        ),
    ]


def test_rescore_tasks_enforces_readonly_transaction_first(tmp_path: Path) -> None:
    executed_sql: list[str] = []

    class _ReadonlyProbeDB:
        def __init__(self) -> None:
            self.info: dict[str, object] = {}

        def execute(self, stmt, params=None):
            executed_sql.append(str(stmt))
            return SimpleNamespace(all=list)

    cases_path = tmp_path / "cases.json"
    cases_path.write_text(
        json.dumps(_fixture_payload(), ensure_ascii=False), encoding="utf-8"
    )
    probe_db = _ReadonlyProbeDB()
    result = rescore_tasks(
        probe_db,  # type: ignore[arg-type]
        cases_path=cases_path,
        enforce_readonly_tx=True,
    )
    assert (
        executed_sql[0] == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
    )
    assert result["includes_taskless_cases"] is False
    assert result["note"] == "不含没有任务的题"


def test_rescore_tasks_compares_old_and_new_rules_and_hides_question_text(
    db_session, test_user, tmp_path: Path
) -> None:
    company = Company(name="rescore-company")
    db_session.add(company)
    db_session.flush()
    set_tenant_scope(db_session, company.id)

    report_sql = FinalAnalysisReport(
        executive_summary="华东下半年销售额。",
        confirmed_facts=[
            {
                "fact_id": "f1",
                "statement": "华东销售额为100元",
                "data_evidence_ids": ["e1"],
            }
        ],
        data_evidence=[{"evidence_id": "e1", "purpose": "销售额"}],
    ).model_dump(mode="json")

    report_empty = FinalAnalysisReport(
        executive_summary="未获得可确认的证据，无法形成答案。",
        limitations=[
            {
                "code": "insufficient_documents",
                "message": "已检索的资料中未找到能回答该问题的内容，没有可引用的文档证据。",
                "next_step": "上传相关业务资料。",
            }
        ],
    ).model_dump(mode="json")

    # Task 1: failed -> passed (2025-07 to 2025-12 vs 2025-07..2025-12, plus 华东区域 vs 华东)
    conv1 = Conversation(
        user_id=test_user.id,
        company_id=company.id,
        title="scoreboard-1228 case-period-dotdot",
    )
    db_session.add(conv1)
    db_session.flush()
    task1 = AnalysisTask(
        user_id=test_user.id,
        company_id=company.id,
        conversation_id=conv1.id,
        question="敏感题目原文不应出现在重判输出中-1",
        status="completed",
        stage="completed",
        result_data={
            "plan": {"route": "data_only", "action": "analyze"},
            "data_result": {"status": "ready", "evidence": [{"rows": [[100]]}]},
            "report": report_sql,
            "evaluation_facts": {
                "entities": ["华东区域"],
                "period": "2025-07 to 2025-12",
                "data_status": "ready",
                "result_fingerprint": {"algorithm": "sha256", "value": "a" * 64},
            },
            "answer_result": {"kind": "full_answer"},
            "deterministic_validation": {
                "status": "passed",
                "checks": {
                    "schema_valid": True,
                    "numbers_valid": True,
                    "citations_valid": True,
                    "report_validated": True,
                },
            },
        },
    )
    db_session.add(task1)
    db_session.flush()
    db_session.add(
        ToolCallRecord(
            task_id=task1.id,
            tool_name="sql_query",
            tool_contract_version="sql_query/v1",
            status="succeeded",
            metadata_json={},
        )
    )

    # Task 2: failed -> passed (confirmed none document search)
    task2 = AnalysisTask(
        user_id=test_user.id,
        company_id=company.id,
        question="敏感题目原文不应出现在重判输出中-2",
        status="partial",
        stage="completed",
        result_data={
            "plan": {"route": "knowledge_only", "action": "analyze"},
            "report": report_empty,
            "knowledge_result": {
                "status": "insufficient_evidence",
                "error_code": "knowledge_confirmed_none",
            },
            "answer_result": {"kind": "confirmed_none"},
            "deterministic_validation": {
                "status": "passed",
                "checks": {
                    "schema_valid": True,
                    "numbers_valid": True,
                    "citations_valid": True,
                    "report_validated": True,
                },
            },
        },
    )
    db_session.add(task2)
    db_session.flush()
    db_session.add(
        ToolCallRecord(
            task_id=task2.id,
            tool_name="rag_search",
            tool_contract_version="rag_search/v2",
            status="succeeded",
            metadata_json={},
        )
    )

    # Task 3: passed -> failed (had retrieved doc evidence so old rule passed,
    # but also ran a 0-hit SQL query on a knowledge_only insufficient_evidence case!)
    task3 = AnalysisTask(
        user_id=test_user.id,
        company_id=company.id,
        question="敏感题目原文不应出现在重判输出中-3",
        status="partial",
        stage="completed",
        result_data={
            "plan": {"route": "hybrid", "action": "analyze"},
            "report": report_empty,
            "data_result": {
                "status": "insufficient_evidence",
                "error_code": "no_matching_records",
            },
            "knowledge_result": {
                "status": "ready",
                "evidences": [{"chunk_id": 101}],
            },
            "answer_result": {"kind": "confirmed_none"},
            "deterministic_validation": {
                "status": "passed",
                "checks": {
                    "schema_valid": True,
                    "numbers_valid": True,
                    "citations_valid": True,
                    "report_validated": True,
                },
            },
        },
    )
    db_session.add(task3)
    db_session.flush()
    db_session.add_all(
        [
            ToolCallRecord(
                task_id=task3.id,
                tool_name="sql_query",
                tool_contract_version="sql_query/v1",
                status="succeeded",
                metadata_json={},
            ),
            ToolCallRecord(
                task_id=task3.id,
                tool_name="rag_search",
                tool_contract_version="rag_search/v2",
                status="succeeded",
                metadata_json={},
            ),
        ]
    )
    db_session.flush()

    cases_path = tmp_path / "cases.json"
    cases_path.write_text(
        json.dumps(_fixture_payload(), ensure_ascii=False), encoding="utf-8"
    )

    output = rescore_tasks(
        db_session,
        cases_path=cases_path,
        pairs=[
            (task1.id, "case-period-dotdot"),
            (task2.id, "case-confirmed-none"),
            (task3.id, "case-forbidden-zero-hit-search"),
        ],
        enforce_readonly_tx=False,
    )
    output_again = rescore_tasks(
        db_session,
        cases_path=cases_path,
        pairs=[
            (task1.id, "case-period-dotdot"),
            (task2.id, "case-confirmed-none"),
            (task3.id, "case-forbidden-zero-hit-search"),
        ],
        enforce_readonly_tx=False,
    )

    serialized = json.dumps(output, ensure_ascii=False, sort_keys=True)
    assert serialized == json.dumps(output_again, ensure_ascii=False, sort_keys=True)
    assert "敏感题目原文" not in serialized
    assert output["includes_taskless_cases"] is False
    assert output["note"] == "不含没有任务的题"

    summary = output["summary"]
    assert summary["scored_cases"] == 3
    assert summary["old_passed"] == 1
    assert summary["new_passed"] == 2
    assert summary["delta"] == 1
    assert summary["failed_to_passed"] == 2
    assert summary["passed_to_failed"] == 1
    assert summary["note"] == "不含没有任务的题"

    flips = {item["case_id"]: item for item in output["flipped"]}
    assert set(flips) == {
        "case-period-dotdot",
        "case-confirmed-none",
        "case-forbidden-zero-hit-search",
    }
    assert flips["case-period-dotdot"]["direction"] == "failed_to_passed"
    assert flips["case-period-dotdot"]["resolved_violations"] == [
        "entity_scope_correct"
    ]
    assert flips["case-confirmed-none"]["direction"] == "failed_to_passed"
    assert flips["case-confirmed-none"]["resolved_violations"] == [
        "evidence_sources_correct"
    ]
    assert flips["case-forbidden-zero-hit-search"]["direction"] == "passed_to_failed"
    assert flips["case-forbidden-zero-hit-search"]["added_violations"] == [
        "evidence_sources_correct"
    ]

    # Also verify automatic case_id discovery from scoreboard Conversation.title.
    auto_discovered = rescore_tasks(
        db_session,
        cases_path=cases_path,
        task_ids=[task1.id],
        enforce_readonly_tx=False,
    )
    assert auto_discovered["summary"]["scored_cases"] == 1
    assert auto_discovered["summary"]["old_passed"] == 0
    assert auto_discovered["summary"]["new_passed"] == 1


def test_rescore_tasks_handles_cancelled_timed_out_unfinished_and_taskless_events(
    db_session, test_user, tmp_path: Path
) -> None:
    company = Company(name="rescore-events-company")
    db_session.add(company)
    db_session.flush()
    set_tenant_scope(db_session, company.id)

    report_sql = FinalAnalysisReport(
        executive_summary="华东下半年销售额。",
        confirmed_facts=[
            {
                "fact_id": "f1",
                "statement": "华东销售额为100元",
                "data_evidence_ids": ["e1"],
            }
        ],
        data_evidence=[{"evidence_id": "e1", "purpose": "销售额"}],
    ).model_dump(mode="json")

    normal_task = AnalysisTask(
        user_id=test_user.id,
        company_id=company.id,
        question="敏感题目原文不应出现在重判输出中-1",
        status="completed",
        stage="completed",
        result_data={
            "plan": {"route": "data_only", "action": "analyze"},
            "data_result": {"status": "ready", "evidence": [{"rows": [[100]]}]},
            "report": report_sql,
            "evaluation_facts": {
                "entities": ["华东区域"],
                "period": "2025-07 to 2025-12",
                "data_status": "ready",
                "result_fingerprint": {"algorithm": "sha256", "value": "a" * 64},
            },
            "answer_result": {"kind": "full_answer"},
            "deterministic_validation": {
                "status": "passed",
                "checks": {
                    "schema_valid": True,
                    "numbers_valid": True,
                    "citations_valid": True,
                    "report_validated": True,
                },
            },
        },
    )
    cancelled_task = AnalysisTask(
        user_id=test_user.id,
        company_id=company.id,
        question="敏感题目原文不应出现在重判输出中-5",
        status="cancelled",
        stage="completed",
        result_data={},
    )
    running_task = AnalysisTask(
        user_id=test_user.id,
        company_id=company.id,
        question="敏感题目原文不应出现在重判输出中-6",
        status="running",
        stage="planning",
        result_data={},
    )
    db_session.add_all([normal_task, cancelled_task, running_task])
    db_session.flush()
    db_session.add(
        ToolCallRecord(
            task_id=normal_task.id,
            tool_name="sql_query",
            tool_contract_version="sql_query/v1",
            status="succeeded",
            metadata_json={},
        )
    )
    db_session.flush()

    cases_path = tmp_path / "cases.json"
    cases_path.write_text(
        json.dumps(_fixture_payload(), ensure_ascii=False), encoding="utf-8"
    )

    # 1) Without --events (--pair): cancelled scores False/False, running goes to skipped,
    #    and normal_task still rescores cleanly without aborting the batch.
    pair_out = rescore_tasks(
        db_session,
        cases_path=cases_path,
        pairs=[
            (normal_task.id, "case-period-dotdot"),
            (cancelled_task.id, "case-cancelled-timeout"),
            (running_task.id, "case-still-running"),
        ],
        enforce_readonly_tx=False,
    )
    assert pair_out["summary"]["scored_cases"] == 2
    assert pair_out["summary"]["skipped_cases"] == 1
    assert pair_out["summary"]["old_passed"] == 0
    assert pair_out["summary"]["new_passed"] == 1
    assert pair_out["skipped"] == [
        {
            "case_id": "case-still-running",
            "group": "data_only",
            "split": "heldout",
            "task_id": running_task.id,
            "task_status": "running",
        }
    ]

    # 2) With --events:
    #    - taskless security_rejection (task_id=None, passed=True) is counted and marked "沿用原结果";
    #    - timed_out=True on running_task scores False/False (not skipped);
    #    - deliberate mismatch on normal_task (event_passed=True vs legacy old_passed=False) is reported.
    events_path = tmp_path / "scoreboard-events.jsonl"
    events_path.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "event": "result",
                        "case_id": "case-period-dotdot",
                        "task_id": normal_task.id,
                        "status": "completed",
                        "passed": True,  # deliberate mismatch against legacy False
                        "timed_out": False,
                        "violations": [],
                    }
                ),
                json.dumps(
                    {
                        "event": "result",
                        "case_id": "case-request-rejection",
                        "task_id": None,
                        "status": "http_422",
                        "passed": True,
                        "timed_out": False,
                        "violations": [],
                    }
                ),
                json.dumps(
                    {
                        "event": "result",
                        "case_id": "case-cancelled-timeout",
                        "task_id": cancelled_task.id,
                        "status": "cancelled",
                        "passed": False,
                        "timed_out": True,
                        "violations": [],
                    }
                ),
                json.dumps(
                    {
                        "event": "result",
                        "case_id": "case-still-running",
                        "task_id": running_task.id,
                        "status": "running",
                        "passed": False,
                        "timed_out": True,
                        "violations": [],
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    events_out = rescore_tasks(
        db_session,
        cases_path=cases_path,
        events=load_event_results(events_path),
        enforce_readonly_tx=False,
    )
    assert events_out["includes_taskless_cases"] is True
    assert events_out["note"] is None
    assert events_out["summary"]["scored_cases"] == 4
    assert events_out["summary"]["reused_event_cases"] == 1
    assert events_out["summary"]["event_passed"] == 2
    assert events_out["summary"]["old_passed"] == 1
    assert events_out["summary"]["new_passed"] == 2
    assert events_out["summary"]["event_mismatch_cases"] == 1
    assert [m["case_id"] for m in events_out["event_mismatches"]] == [
        "case-period-dotdot"
    ]
    records_by_case = {r["case_id"]: r for r in events_out["records"]}
    assert records_by_case["case-request-rejection"]["score_source"] == "沿用原结果"
    assert records_by_case["case-request-rejection"]["old_passed"] is True
    assert records_by_case["case-request-rejection"]["new_passed"] is True
    assert records_by_case["case-cancelled-timeout"]["old_passed"] is False
    assert records_by_case["case-cancelled-timeout"]["new_passed"] is False
    assert records_by_case["case-still-running"]["old_passed"] is False
    assert records_by_case["case-still-running"]["new_passed"] is False
