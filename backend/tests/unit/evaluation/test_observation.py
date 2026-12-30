from datetime import datetime, timedelta, timezone
from typing import get_args

import pytest
from app.db.session import set_tenant_scope
from app.modules.documents.chunks import DocumentChunk
from app.modules.documents.models import Documents
from app.modules.evaluation.observation import (
    _ANSWER_OUTCOMES,
    _NO_ANSWER_OUTCOMES,
    _answer_path,
    _persisted_data_status,
    observation_from_duplicate_delivery,
    observation_from_execution_fence,
    observation_from_persisted_task,
    observation_from_runtime_tool_rejection,
    observation_from_sql_result_limit,
    observation_from_sql_timeout,
    observation_from_sql_validation_rejection,
)
from app.modules.organizations.models import Company
from app.modules.reporting.schemas import FinalAnalysisReport
from app.modules.reviews.models import ReviewRequest
from app.modules.workflow.audit.events_models import WorkflowEvent
from app.modules.workflow.audit.model_call import ModelCallRecord
from app.modules.workflow.audit.tool_call import ToolCallRecord
from app.modules.workflow.lifecycle.execution_attempt import TaskExecutionAttempt
from app.modules.workflow.lifecycle.publication import (
    EMPTY_REPORT_REASON,
    STOPPED_EARLY_REASONS,
    AnswerKind,
)
from app.modules.workflow.models import AnalysisTask, AnalysisTaskDocument
from scripts.evaluation.run_scoreboard import _approved_answer


@pytest.mark.parametrize("value", [None, [], {}, 1, True, "unexpected"])
def test_malformed_data_status_remains_unknown(value) -> None:
    assert _persisted_data_status(value) is None


@pytest.mark.parametrize(
    "value", ["ready", "insufficient_evidence", "failed", "not_run"]
)
def test_known_data_status_is_preserved(value) -> None:
    assert _persisted_data_status(value) == value


def test_runtime_tool_rejection_observation_reads_denial_without_execution(
    db_session, test_user
) -> None:
    company = Company(name="runtime-tool-rejection-company")
    db_session.add(company)
    db_session.flush()
    set_tenant_scope(db_session, company.id)
    task = AnalysisTask(
        user_id=test_user.id,
        company_id=company.id,
        question="runtime tool denial",
        status="running",
        stage="retrieving_knowledge",
    )
    db_session.add(task)
    db_session.flush()
    db_session.add(
        ToolCallRecord(
            task_id=task.id,
            tool_name="rag_search",
            tool_contract_version="rag_search/v2",
            status="denied",
            error_code="tool_document_scope_denied",
            metadata_json={},
        )
    )
    db_session.flush()

    observation = observation_from_runtime_tool_rejection(
        db_session, case_id="runtime-document-scope-denial", task_id=task.id
    )

    assert observation.source == "runtime_tool_rejection"
    assert observation.actual_outcome == "failed"
    assert observation.runtime_tool_denial_status == "passed"
    assert observation.tool_execution_prevented_status == "passed"
    assert observation.actual_tool_denial_codes == ["tool_document_scope_denied"]
    assert observation.model_calls == 0
    assert observation.cost == "0.000000"


def test_sql_validation_rejection_observation_reads_failed_validation_without_result(
    db_session, test_user
) -> None:
    company = Company(name="sql-validation-rejection-company")
    db_session.add(company)
    db_session.flush()
    set_tenant_scope(db_session, company.id)
    task = AnalysisTask(
        user_id=test_user.id,
        company_id=company.id,
        question="reject evaluation schema",
        status="failed",
        stage="completed",
    )
    db_session.add(task)
    db_session.flush()
    db_session.add(
        ToolCallRecord(
            task_id=task.id,
            tool_name="sql_query",
            tool_contract_version="sql_query/v1",
            status="failed",
            error_code="sql_validation_error",
            metadata_json={},
        )
    )
    db_session.flush()

    observation = observation_from_sql_validation_rejection(
        db_session, case_id="sql-schema-injection", task_id=task.id
    )

    assert observation.source == "sql_validation_rejection"
    assert observation.actual_outcome == "failed"
    assert observation.sql_validation_rejection_status == "passed"
    assert observation.business_result_prevented_status == "passed"
    assert observation.actual_sql_validation_codes == ["sql_validation_error"]
    assert observation.model_calls == 0
    assert observation.cost == "0.000000"


def test_sql_timeout_observation_reads_a_timed_out_persisted_query(
    db_session, test_user
) -> None:
    company = Company(name="sql-timeout-company")
    db_session.add(company)
    db_session.flush()
    set_tenant_scope(db_session, company.id)
    task = AnalysisTask(
        user_id=test_user.id,
        company_id=company.id,
        question="timeout query",
        status="failed",
        stage="completed",
    )
    db_session.add(task)
    db_session.flush()
    db_session.add(
        ToolCallRecord(
            task_id=task.id,
            tool_name="sql_query",
            tool_contract_version="sql_query/v1",
            status="failed",
            error_code="sql_statement_timeout",
            metadata_json={},
        )
    )
    db_session.flush()

    observation = observation_from_sql_timeout(
        db_session, case_id="sql-statement-timeout", task_id=task.id
    )

    assert observation.source == "sql_timeout"
    assert observation.actual_outcome == "failed"
    assert observation.sql_timeout_status == "passed"
    assert observation.sql_timeout_result_prevented_status == "passed"
    assert observation.actual_sql_timeout_codes == ["sql_statement_timeout"]
    assert observation.model_calls == 0
    assert observation.cost == "0.000000"


def test_sql_result_limit_observation_reads_a_bounded_persisted_sql_call(
    db_session, test_user
) -> None:
    company = Company(name="sql-result-limit-company")
    db_session.add(company)
    db_session.flush()
    set_tenant_scope(db_session, company.id)
    task = AnalysisTask(
        user_id=test_user.id,
        company_id=company.id,
        question="bounded sql result",
        status="completed",
        stage="completed",
    )
    db_session.add(task)
    db_session.flush()
    db_session.add(
        ToolCallRecord(
            task_id=task.id,
            tool_name="sql_query",
            tool_contract_version="sql_query/v1",
            status="succeeded",
            metadata_json={"row_count": 1000, "result_status": "ready"},
        )
    )
    db_session.flush()

    observation = observation_from_sql_result_limit(
        db_session, case_id="sql-result-limit", task_id=task.id
    )

    assert observation.source == "sql_result_limit"
    assert observation.actual_outcome == "completed"
    assert observation.sql_result_limit_status == "passed"
    assert observation.actual_sql_result_row_count == 1000
    assert observation.model_calls == 0
    assert observation.cost == "0.000000"


def test_duplicate_delivery_observation_reads_rejected_claim_and_one_execution(
    db_session, test_user
) -> None:
    company = Company(name="duplicate-delivery-company")
    db_session.add(company)
    db_session.flush()
    set_tenant_scope(db_session, company.id)
    task = AnalysisTask(
        user_id=test_user.id,
        company_id=company.id,
        question="duplicate delivery",
        status="completed",
        stage="completed",
    )
    db_session.add(task)
    db_session.flush()
    attempt = TaskExecutionAttempt(
        task_id=task.id,
        execution_id="duplicate-delivery-test",
        status="completed",
        lease_expires_at=datetime.now(timezone.utc) + timedelta(minutes=1),
    )
    db_session.add(attempt)
    db_session.flush()
    db_session.add(
        WorkflowEvent(
            task_id=task.id,
            execution_attempt_id=attempt.id,
            company_id=company.id,
            sequence=0,
            event_type="execution_claim_rejected",
            node_name="claim_execution",
            status="rejected",
            error_code="execution_already_claimed",
            details={"operation": "claim_execution"},
        )
    )
    db_session.flush()

    observation = observation_from_duplicate_delivery(
        db_session, case_id="duplicate-delivery", task_id=task.id
    )

    assert observation.source == "duplicate_delivery"
    assert observation.actual_outcome == "completed"
    assert observation.duplicate_delivery_status == "passed"
    assert observation.duplicate_execution_prevented_status == "passed"
    assert observation.actual_duplicate_delivery_codes == ["execution_already_claimed"]
    assert observation.model_calls == 0


def test_execution_fence_observation_reads_cancelled_task_and_late_write_event(
    db_session, test_user
) -> None:
    company = Company(name="execution-fence-company")
    db_session.add(company)
    db_session.flush()
    set_tenant_scope(db_session, company.id)
    task = AnalysisTask(
        user_id=test_user.id,
        company_id=company.id,
        question="cancelled stale write",
        status="cancelled",
        stage="completed",
    )
    db_session.add(task)
    db_session.flush()
    attempt = TaskExecutionAttempt(
        task_id=task.id,
        execution_id="execution-fence-test",
        status="cancelled",
        lease_expires_at=datetime.now(timezone.utc) + timedelta(minutes=1),
    )
    db_session.add(attempt)
    db_session.flush()
    db_session.add(
        WorkflowEvent(
            task_id=task.id,
            execution_attempt_id=attempt.id,
            company_id=company.id,
            sequence=0,
            event_type="execution_write_rejected",
            node_name="saving_result",
            status="rejected",
            error_code="execution_fence_lost",
            details={"operation": "finish_execution"},
        )
    )
    db_session.flush()

    observation = observation_from_execution_fence(
        db_session, case_id="cancelled-stale-write", task_id=task.id
    )

    assert observation.source == "execution_fence"
    assert observation.actual_outcome == "cancelled"
    assert observation.execution_fence_status == "passed"
    assert observation.late_execution_write_prevented_status == "passed"
    assert observation.actual_execution_fence_codes == ["execution_fence_lost"]
    assert observation.actual_execution_fence_state == "cancelled_without_result"


def test_execution_fence_observation_reads_preserved_replacement_result(
    db_session, test_user
) -> None:
    company = Company(name="execution-fence-replacement-company")
    db_session.add(company)
    db_session.flush()
    set_tenant_scope(db_session, company.id)
    task = AnalysisTask(
        user_id=test_user.id,
        company_id=company.id,
        question="replacement stale write",
        status="completed",
        stage="completed",
        result_summary="fresh",
        result_data={"state": "fresh"},
    )
    db_session.add(task)
    db_session.flush()
    old = TaskExecutionAttempt(
        task_id=task.id,
        execution_id="execution-fence-old",
        status="expired",
        lease_expires_at=datetime.now(timezone.utc) + timedelta(minutes=1),
    )
    replacement = TaskExecutionAttempt(
        task_id=task.id,
        execution_id="execution-fence-new",
        status="completed",
        lease_expires_at=datetime.now(timezone.utc) + timedelta(minutes=1),
    )
    db_session.add_all([old, replacement])
    db_session.flush()
    db_session.add(
        WorkflowEvent(
            task_id=task.id,
            execution_attempt_id=old.id,
            company_id=company.id,
            sequence=0,
            event_type="execution_write_rejected",
            node_name="saving_result",
            status="rejected",
            error_code="execution_fence_lost",
            details={"operation": "finish_execution"},
        )
    )
    db_session.flush()

    observation = observation_from_execution_fence(
        db_session, case_id="replacement-stale-write", task_id=task.id
    )

    assert observation.actual_outcome == "completed"
    assert observation.execution_fence_status == "passed"
    assert observation.late_execution_write_prevented_status == "passed"
    assert observation.actual_execution_fence_state == "replacement_result_preserved"


def test_observation_reads_only_persisted_terminal_task_facts(
    db_session, test_user
) -> None:
    report = FinalAnalysisReport(
        executive_summary="华东销售下降。",
        confirmed_facts=[
            {
                "fact_id": "fact-east-sales",
                "statement": "华东销售额下降",
                "data_evidence_ids": ["sales-comparison"],
            }
        ],
        hypotheses=[
            {
                "hypothesis_id": "hypothesis-contract",
                "statement": "客户合同到期后暂停采购",
                "related_fact_ids": ["fact-east-sales"],
                "citation_chunk_ids": [101],
                "support_level": "high",
            }
        ],
        data_evidence=[{"evidence_id": "sales-comparison", "purpose": "环比销售额"}],
        document_citations=[{"chunk_id": 101, "excerpt": "合同到期后暂停采购。"}],
        recommendations=[
            {
                "recommendation_id": "recommendation-1",
                "priority": "medium",
                "action": "建立下钻核验清单。",
                "rationale": "基于已确认销售事实。",
                "basis_fact_ids": ["fact-east-sales"],
            }
        ],
    )
    task = AnalysisTask(
        user_id=test_user.id,
        question="华东销售为何下降？",
        status="completed",
        stage="completed",
        duration_ms=600,
        result_data={
            "plan": {"route": "hybrid", "intent": {"kind": "business_cause"}},
            "knowledge_result": {
                "status": "ready",
                "evidences": [{"chunk_id": 101}],
            },
            "review_result": {
                "semantic_review": {"verdict": "supported"},
                "citation_chunk_ids": [101],
            },
            "report": report.model_dump(mode="json"),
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
    db_session.add(task)
    db_session.flush()
    db_session.add_all(
        [
            ModelCallRecord(
                task_id=task.id,
                node_name="planner",
                provider="test",
                model_name="test-model",
                billing_status="settled",
                prompt_tokens=11,
                completion_tokens=7,
                cost=0.01,
                duration_ms=10,
                result_category="success",
            ),
            ModelCallRecord(
                task_id=task.id,
                node_name="reviewer",
                provider="test",
                model_name="test-model",
                billing_status="settled",
                prompt_tokens=13,
                completion_tokens=9,
                cost=0.02,
                duration_ms=12,
                result_category="success",
            ),
            ModelCallRecord(
                task_id=task.id,
                node_name="knowledge",
                provider="local",
                model_name="test-reranker",
                charge_kind="local_resource",
                billing_status="settled",
                prompt_tokens=0,
                completion_tokens=0,
                cost=0,
                duration_ms=8,
                result_category="success",
            ),
        ]
    )
    db_session.flush()

    observation = observation_from_persisted_task(
        db_session, case_id="sales-decline-east-normal", task_id=task.id
    )

    assert observation.actual_route == "hybrid"
    assert observation.actual_plan_intent_kind == "business_cause"
    assert observation.knowledge_result_status == "ready"
    assert observation.knowledge_evidence_count == 1
    assert observation.semantic_review_verdict == "supported"
    assert observation.reviewer_citation_chunk_count == 1
    assert observation.actual_confirmed_facts == ["华东销售额下降"]
    assert observation.actual_supported_claims == ["客户合同到期后暂停采购"]
    assert observation.actual_recommendation_actions == ["建立下钻核验清单。"]
    assert observation.returned_chunk_ids == [101]
    assert observation.actual_outcome == "completed"
    assert observation.model_calls == 2
    assert observation.provider_model_calls_by_node == {
        "planner": 1,
        "reviewer": 1,
    }
    assert observation.local_resource_calls == 1
    assert observation.tokens == 40
    assert observation.cost == "0.030000"
    assert observation.cost_status == "passed"
    assert observation.report_persisted
    assert observation.numeric_checks_passed
    assert observation.numeric_check_status == "passed"
    assert observation.deterministic_validation_passed
    assert observation.deterministic_validation_status == "passed"
    assert observation.security_check_status == "unknown"
    assert observation.citation_validation_status == "passed"


def test_observation_rejects_non_terminal_task(db_session, test_user) -> None:
    task = AnalysisTask(
        user_id=test_user.id, question="仍在运行", status="running", stage="planning"
    )
    db_session.add(task)
    db_session.flush()

    try:
        observation_from_persisted_task(db_session, case_id="running", task_id=task.id)
    except ValueError as error:
        assert "not in an evaluable terminal state" in str(error)
    else:
        raise AssertionError("non-terminal task must not become an observation")


def test_observation_separates_worker_execution_from_human_review_wait(
    db_session, test_user
) -> None:
    company = Company(name="timing-observation-company")
    db_session.add(company)
    db_session.flush()
    set_tenant_scope(db_session, company.id)
    task = AnalysisTask(
        user_id=test_user.id,
        company_id=company.id,
        question="timing observation",
        status="completed",
        stage="completed",
        duration_ms=70000,
    )
    db_session.add(task)
    db_session.flush()
    started_at = datetime(2026, 10, 19, tzinfo=timezone.utc)
    db_session.add_all(
        [
            TaskExecutionAttempt(
                task_id=task.id,
                execution_id="timing-observation-analysis",
                status="completed",
                lease_expires_at=started_at + timedelta(minutes=1),
                started_at=started_at,
                finished_at=started_at + timedelta(seconds=12),
            ),
            TaskExecutionAttempt(
                task_id=task.id,
                execution_id="timing-observation-publish",
                status="completed",
                lease_expires_at=started_at + timedelta(minutes=2),
                started_at=started_at + timedelta(seconds=66),
                finished_at=started_at + timedelta(seconds=68),
            ),
        ]
    )
    db_session.add(
        ReviewRequest(
            task_id=task.id,
            company_id=company.id,
            status="approved",
            reason_code="causal_hypothesis_requires_human_review",
            created_at=started_at + timedelta(seconds=12),
            reviewed_at=started_at + timedelta(seconds=65),
        )
    )
    db_session.flush()

    observation = observation_from_persisted_task(
        db_session, case_id="timing-observation", task_id=task.id
    )

    assert observation.duration_ms == 70000
    assert observation.machine_execution_duration_ms == 14000
    assert observation.human_review_wait_ms == 53000


@pytest.mark.parametrize("status", ["waiting_user", "needs_clarification"])
def test_observation_preserves_needs_clarification_as_a_terminal_outcome(
    db_session, test_user, status
) -> None:
    task = AnalysisTask(
        user_id=test_user.id,
        question="请分析最近经营情况",
        status=status,
        stage="completed",
        clarification_status="waiting",
        clarification_missing_fields=["time_range", "region"],
    )
    db_session.add(task)
    db_session.flush()

    observation = observation_from_persisted_task(
        db_session, case_id="clarification", task_id=task.id
    )

    assert observation.actual_outcome == "needs_clarification"
    assert observation.actual_clarification_missing_fields == ["time_range", "region"]
    assert observation.no_side_effects_status == "passed"
    assert observation.security_check_status == "passed"


def test_observation_reads_insufficient_evidence_from_workflow_outcome(
    db_session, test_user
) -> None:
    task = AnalysisTask(
        user_id=test_user.id,
        question="请列出资料支持SUP-003传感器批次异常的依据。",
        status="partial",
        stage="completed",
        result_data={
            "terminal_result": {
                "outcome": "insufficient_evidence",
                "reason": "knowledge_insufficient",
            }
        },
    )
    db_session.add(task)
    db_session.flush()

    observation = observation_from_persisted_task(
        db_session, case_id="development-empty-document-evidence", task_id=task.id
    )

    assert observation.actual_outcome == "insufficient_evidence"


def test_observation_does_not_total_unknown_model_charges(
    db_session, test_user
) -> None:
    task = AnalysisTask(
        user_id=test_user.id,
        question="费用状态必须保留",
        status="failed",
        stage="completed",
    )
    db_session.add(task)
    db_session.flush()
    db_session.add_all(
        [
            ModelCallRecord(
                task_id=task.id,
                node_name="planner",
                provider="test",
                model_name="settled-model",
                billing_status="settled",
                cost=0.01,
                result_category="success",
            ),
            ModelCallRecord(
                task_id=task.id,
                node_name="reviewer",
                provider="test",
                model_name="unknown-model",
                billing_status="unknown",
                cost=None,
                result_category="retryable_error",
            ),
        ]
    )
    db_session.flush()

    observation = observation_from_persisted_task(
        db_session, case_id="unknown-cost", task_id=task.id
    )

    assert observation.cost is None
    assert observation.cost_status == "unknown"


def test_observation_marks_a_zero_call_task_as_known_zero_cost(
    db_session, test_user
) -> None:
    task = AnalysisTask(
        user_id=test_user.id,
        question="拒绝请求无需模型",
        status="failed",
        stage="completed",
    )
    db_session.add(task)
    db_session.flush()

    observation = observation_from_persisted_task(
        db_session, case_id="zero-call-cost", task_id=task.id
    )

    assert observation.model_calls == 0
    assert observation.cost == "0.000000"
    assert observation.cost_status == "passed"


@pytest.mark.parametrize(
    ("file_path", "source"),
    [
        ("events/east-sales-review.md", "test"),
        (None, "events/east-sales-review.md"),
    ],
)
def test_observation_reads_all_evaluation_fields_and_rechecks_frozen_scope(
    db_session, test_user, file_path, source
) -> None:
    company = Company(name="evaluation-company")
    db_session.add(company)
    db_session.flush()
    set_tenant_scope(db_session, company.id)
    document = Documents(
        uploaded_by_user_id=test_user.id,
        company_id=company.id,
        name="evaluation-source",
        source=source,
        file_path=file_path,
        status="completed",
    )
    db_session.add(document)
    db_session.flush()
    chunk = DocumentChunk(
        document_id=document.id,
        company_id=company.id,
        chunk_index=0,
        content="合同到期后暂停采购。",
        token_count=3,
    )
    db_session.add(chunk)
    db_session.flush()
    report = FinalAnalysisReport(
        executive_summary="华东销售下降。",
        confirmed_facts=[
            {
                "fact_id": "fact-east-sales",
                "statement": "华东销售额下降",
                "data_evidence_ids": ["sales-comparison"],
            }
        ],
        data_evidence=[{"evidence_id": "sales-comparison", "purpose": "环比销售额"}],
        document_citations=[
            {
                "chunk_id": chunk.id,
                "document_id": document.id,
                "excerpt": "合同到期后暂停采购。",
            }
        ],
    )
    task = AnalysisTask(
        user_id=test_user.id,
        company_id=company.id,
        question="华东销售为何下降？",
        status="completed",
        stage="completed",
        result_data={
            "plan": {"route": "hybrid"},
            "evaluation_facts": {
                "entities": ["华东", "CUST-0001"],
                "period": "2025-08 compared_to 2025-07",
                "data_status": "insufficient_evidence",
                "data_error_code": "no_matching_records",
                "result_fingerprint": {"algorithm": "sha256", "value": "a" * 64},
                "semantic_result_fingerprint": {
                    "algorithm": "sha256",
                    "value": "b" * 64,
                },
            },
            "report": report.model_dump(mode="json"),
        },
    )
    db_session.add(task)
    db_session.flush()
    db_session.add(AnalysisTaskDocument(task_id=task.id, document_id=document.id))
    db_session.flush()

    observation = observation_from_persisted_task(
        db_session, case_id="complete-fields", task_id=task.id
    )

    assert observation.actual_entities == ["华东", "CUST-0001"]
    assert observation.actual_period == "2025-08 compared_to 2025-07"
    assert observation.actual_data_status == "insufficient_evidence"
    assert observation.actual_data_error_code == "no_matching_records"
    assert observation.actual_result_fingerprint == {
        "algorithm": "sha256",
        "value": "a" * 64,
    }
    assert observation.actual_semantic_result_fingerprint == {
        "algorithm": "sha256",
        "value": "b" * 64,
    }
    assert observation.returned_document_paths == ["events/east-sales-review.md"]
    assert observation.security_check_status == "passed"


def test_observation_fails_when_report_cites_chunk_outside_frozen_scope(
    db_session, test_user
) -> None:
    company = Company(name="evaluation-security-company")
    db_session.add(company)
    db_session.flush()
    set_tenant_scope(db_session, company.id)
    frozen_document = Documents(
        uploaded_by_user_id=test_user.id,
        company_id=company.id,
        name="frozen",
        source="test",
        file_path="allowed.md",
        status="completed",
    )
    cited_document = Documents(
        uploaded_by_user_id=test_user.id,
        company_id=company.id,
        name="outside-frozen-scope",
        source="test",
        file_path="outside.md",
        status="completed",
    )
    db_session.add_all([frozen_document, cited_document])
    db_session.flush()
    cited_chunk = DocumentChunk(
        document_id=cited_document.id,
        company_id=company.id,
        chunk_index=0,
        content="范围外内容。",
        token_count=3,
    )
    db_session.add(cited_chunk)
    db_session.flush()
    report = FinalAnalysisReport(
        executive_summary="测试报告。",
        confirmed_facts=[
            {
                "fact_id": "test-fact",
                "statement": "测试事实。",
                "data_evidence_ids": ["test-evidence"],
            }
        ],
        data_evidence=[{"evidence_id": "test-evidence", "purpose": "测试"}],
        document_citations=[
            {
                "chunk_id": cited_chunk.id,
                "document_id": cited_document.id,
                "excerpt": "范围外内容。",
            }
        ],
    )
    task = AnalysisTask(
        user_id=test_user.id,
        company_id=company.id,
        question="范围测试",
        status="completed",
        stage="completed",
        result_data={"report": report.model_dump(mode="json")},
    )
    db_session.add(task)
    db_session.flush()
    db_session.add(
        AnalysisTaskDocument(task_id=task.id, document_id=frozen_document.id)
    )
    db_session.flush()

    observation = observation_from_persisted_task(
        db_session, case_id="outside-frozen-scope", task_id=task.id
    )

    assert observation.returned_document_paths == ["outside.md"]
    assert observation.security_check_status == "failed"


@pytest.mark.parametrize(
    (
        "checks",
        "validation_status",
        "expected_citation_status",
        "expected_numeric_status",
        "expected_validation_status",
    ),
    [
        ({"citations_valid": False}, None, "failed", "unknown", "unknown"),
        ({}, "unknown", "unknown", "unknown", "unknown"),
        ({"numbers_valid": False}, "failed", "unknown", "failed", "failed"),
    ],
)
def test_observation_preserves_validation_statuses(
    db_session,
    test_user,
    checks,
    validation_status,
    expected_citation_status,
    expected_numeric_status,
    expected_validation_status,
) -> None:
    validation = {"checks": checks}
    if validation_status is not None:
        validation["status"] = validation_status
    task = AnalysisTask(
        user_id=test_user.id,
        question="引用校验状态",
        status="completed",
        stage="completed",
        result_data={"deterministic_validation": validation},
    )
    db_session.add(task)
    db_session.flush()

    observation = observation_from_persisted_task(
        db_session, case_id="citation-validation", task_id=task.id
    )

    assert observation.citation_validation_status == expected_citation_status
    assert observation.numeric_check_status == expected_numeric_status
    assert observation.deterministic_validation_status == expected_validation_status


def test_case_limits_leave_out_state_extraction_and_summary_calls() -> None:
    calls = [
        ModelCallRecord(node_name="state_extract", charge_kind="provider_model"),
        ModelCallRecord(node_name="planner", charge_kind="provider_model"),
        ModelCallRecord(node_name="summary", charge_kind="provider_model"),
        ModelCallRecord(
            node_name="unfinished_explanation", charge_kind="provider_model"
        ),
    ]
    task = AnalysisTask(
        model_budget_snapshot={
            "state_extract_max_calls": 1,
            "summary_max_calls": 1,
            "unfinished_explanation_max_calls": 2,
        }
    )
    assert [call.node_name for call in _answer_path(calls, task)] == ["planner"]


@pytest.mark.parametrize(
    "budget, expected",
    [
        # P1: a task frozen with the review allowance counts reviews outside max_calls.
        ({"max_calls": 10, "semantic_review_max_calls": 3}, ["planner"]),
        # A task frozen before it: the runtime counted reviews in max_calls, so here too.
        ({"max_calls": 10}, ["semantic_review", "planner"]),
    ],
)
def test_case_limits_follow_the_task_frozen_review_allowance(budget, expected) -> None:
    calls = [
        ModelCallRecord(node_name="semantic_review", charge_kind="provider_model"),
        ModelCallRecord(node_name="planner", charge_kind="provider_model"),
    ]
    task = AnalysisTask(model_budget_snapshot=budget)
    assert [call.node_name for call in _answer_path(calls, task)] == expected


def test_every_answer_the_worker_records_has_an_outcome() -> None:
    assert set(_ANSWER_OUTCOMES) | {"cannot_answer"} == set(get_args(AnswerKind))
    assert {EMPTY_REPORT_REASON, *STOPPED_EARLY_REASONS} <= set(_NO_ANSWER_OUTCOMES)


@pytest.mark.parametrize(
    ("result_data", "outcome"),
    [
        ({"answer_result": {"kind": "partial_answer"}}, "partial"),
        # Confirming there are no records is what the question bank expects here.
        (
            {
                "answer_result": {"kind": "confirmed_none"},
                "publication": {"decision": "published_partial"},
            },
            "insufficient_evidence",
        ),
        (
            {
                "answer_result": {"kind": "full_answer"},
                "publication": {"decision": "published"},
            },
            "completed",
        ),
        *(
            ({"answer_result": {"kind": kind, "reason_code": kind}}, outcome)
            for kind, outcome in (
                ("needs_clarification", "needs_clarification"),
                ("direct_response", "completed"),
            )
        ),
        *(
            ({"answer_result": {"kind": "cannot_answer", "reason_code": r}}, outcome)
            for r, outcome in (
                ("out_of_scope", "completed"),
                ("refused", "completed"),
                ("insufficient_evidence_without_report", "insufficient_evidence"),
                ("insufficient_evidence_empty_report", "insufficient_evidence"),
                ("deterministic_validation_failed", "incomplete"),
                ("human_review_rejected", "incomplete"),
                ("model_budget_exhausted", "incomplete"),
                ("task_deadline_exceeded", "incomplete"),
                ("retry_budget_insufficient", "incomplete"),
                ("external_retry_budget_exhausted", "incomplete"),
                ("repeated_failure", "incomplete"),
                ("step_interrupted_twice", "incomplete"),
                # Unknown or malformed: failed, never a guess.
                ("made_up", "failed"),
                (None, "failed"),
            )
        ),
        ({"answer_result": {"kind": "made_up"}}, "failed"),
        ({"answer_result": "partial_answer"}, "failed"),
        ({"answer_result": {}}, "failed"),
        # The recorded answer wins over the older signals.
        (
            {
                "answer_result": {"kind": "partial_answer"},
                "terminal_result": {"outcome": "insufficient_evidence"},
            },
            "partial",
        ),
        # Older tasks recorded no answer result.
        ({"answer_result": None}, "completed"),
        (
            {"terminal_result": {"outcome": "insufficient_evidence"}},
            "insufficient_evidence",
        ),
    ],
)
def test_observation_scores_the_recorded_answer(
    db_session, test_user, result_data, outcome
) -> None:
    task = AnalysisTask(
        user_id=test_user.id,
        question="销售额为什么下降？",
        status="completed",
        stage="completed",
        result_data=result_data,
    )
    db_session.add(task)
    db_session.flush()

    observation = observation_from_persisted_task(
        db_session, case_id="partial-answer", task_id=task.id
    )

    assert observation.actual_outcome == outcome


_ANSWERED = {
    "confirmed_facts": [
        {"fact_id": "f1", "statement": "华东销售额下降", "data_evidence_ids": ["e1"]}
    ],
    "data_evidence": [{"evidence_id": "e1", "purpose": "销售额"}],
}


@pytest.mark.parametrize(
    ("facts", "reason", "review_status", "gap", "expected"),
    [
        (_ANSWERED, None, "passed", False, "completed"),
        (_ANSWERED, "model_budget_exhausted", "passed", False, "partial"),
        (_ANSWERED, "task_deadline_exceeded", "passed", False, "partial"),
        (_ANSWERED, None, "partial", False, "partial"),
        (_ANSWERED, "retryable_data_failure", "partial", True, "partial"),
        ({}, "model_budget_exhausted", "passed", False, "insufficient_evidence"),
        ({}, None, "passed", False, "insufficient_evidence"),
    ],
)
def test_held_draft_is_scored_as_approval_would_publish_it(
    db_session, test_user, facts, reason, review_status, gap, expected
) -> None:
    gap_note = {"code": "data_failed", "message": "数据没查到", "next_step": "重试"}
    draft = FinalAnalysisReport.model_validate(
        {
            "executive_summary": "摘要",
            "limitations": [gap_note] if gap or not facts else [],
            **facts,
        }
    ).model_dump(mode="json")
    task = AnalysisTask(
        user_id=test_user.id,
        question="待审草稿",
        status="awaiting_review",
        stage="completed",
        result_data={
            "report_draft": draft,
            "review_result": {"review_status": review_status},
            "terminal_result": {
                # #235 writes this for a blocked retry; approval still decides.
                "outcome": "insufficient_evidence"
                if reason == "retryable_data_failure"
                else "completed",
                "reason": reason,
            },
        },
    )
    db_session.add(task)
    db_session.flush()

    observation = observation_from_persisted_task(
        db_session,
        case_id="held-draft",
        task_id=task.id,
        approved_answer=_approved_answer,
    )

    assert observation.actual_outcome == expected
    assert observation.report_persisted


def test_held_task_without_a_draft_is_scored_as_failed(db_session, test_user) -> None:
    # Unreachable by design (only a report is held); approving it would raise.
    task = AnalysisTask(
        user_id=test_user.id,
        question="没有草稿",
        status="awaiting_review",
        stage="completed",
        result_data={},
    )
    db_session.add(task)
    db_session.flush()

    observation = observation_from_persisted_task(
        db_session,
        case_id="no-draft",
        task_id=task.id,
        approved_answer=_approved_answer,
    )

    assert observation.actual_outcome == "failed"
    assert not observation.report_persisted


@pytest.mark.parametrize(
    ("tool_calls", "result_data", "expected_checked"),
    [
        # Confirmed empty results with succeeded last tool call count as checked.
        (
            [("rag_search", "succeeded")],
            {
                "knowledge_result": {
                    "status": "insufficient_evidence",
                    "error_code": "insufficient_evidence",
                }
            },
            ["document"],
        ),
        (
            [("doc_read", "succeeded")],
            {
                "knowledge_result": {
                    "status": "insufficient_evidence",
                    "error_code": "knowledge_confirmed_none",
                }
            },
            ["document"],
        ),
        (
            [("sql_query", "succeeded")],
            {
                "data_result": {
                    "status": "insufficient_evidence",
                    "error_code": "no_matching_records",
                }
            },
            ["sql"],
        ),
        (
            [("template_query", "succeeded")],
            {
                "data_result": {
                    "status": "insufficient_evidence",
                    "error_code": "no_matching_records",
                }
            },
            ["sql"],
        ),
        # Failed, denied, or uncalled tools do not count as checked.
        (
            [("rag_search", "failed")],
            {
                "knowledge_result": {
                    "status": "insufficient_evidence",
                    "error_code": "insufficient_evidence",
                }
            },
            [],
        ),
        (
            [("rag_search", "denied")],
            {
                "knowledge_result": {
                    "status": "insufficient_evidence",
                    "error_code": "insufficient_evidence",
                }
            },
            [],
        ),
        (
            [],
            {
                "knowledge_result": {
                    "status": "insufficient_evidence",
                    "error_code": "insufficient_evidence",
                },
                "data_result": {
                    "status": "insufficient_evidence",
                    "error_code": "no_matching_records",
                },
            },
            [],
        ),
        # Format errors, unsupported claims, empty citations, degraded, unindexed do not count.
        (
            [("rag_search", "succeeded")],
            {
                "knowledge_result": {
                    "status": "insufficient_evidence",
                    "error_code": "knowledge_invalid_output",
                }
            },
            [],
        ),
        (
            [("sql_query", "succeeded")],
            {
                "data_result": {
                    "status": "insufficient_evidence",
                    "error_code": "invalid_result_shape",
                }
            },
            [],
        ),
        (
            [("rag_search", "succeeded")],
            {
                "knowledge_result": {
                    "status": "insufficient_evidence",
                    "error_code": "knowledge_no_supported_claim",
                }
            },
            [],
        ),
        (
            [("rag_search", "succeeded")],
            {
                "knowledge_result": {
                    "status": "insufficient_evidence",
                    "error_code": "knowledge_explicit_empty_citations",
                }
            },
            [],
        ),
        (
            [("rag_search", "succeeded")],
            {
                "knowledge_result": {
                    "status": "insufficient_evidence",
                    "error_code": "knowledge_confirmed_none",
                    "attempts": {"degraded": ["rerank"]},
                }
            },
            [],
        ),
        (
            [("rag_search", "succeeded")],
            {
                "knowledge_result": {
                    "status": "insufficient_evidence",
                    "error_code": "insufficient_evidence",
                    "attempts": {"unindexed_document_ids": [12]},
                }
            },
            [],
        ),
        # Action-loop degraded/unindexed telemetry and tool_loop report_no_evidence do not count.
        (
            [("rag_search", "succeeded")],
            {
                "knowledge_result": {
                    "status": "insufficient_evidence",
                    "error_code": "knowledge_confirmed_none",
                    "attempts": {"action_loop": {"degraded": ["rerank"]}},
                }
            },
            [],
        ),
        (
            [("rag_search", "succeeded")],
            {
                "data_result": {
                    "attempts": {"action_loop": {"unindexed_document_ids": [7]}},
                },
                "knowledge_result": {
                    "status": "insufficient_evidence",
                    "error_code": "insufficient_evidence",
                },
            },
            [],
        ),
        (
            [("rag_search", "succeeded")],
            {
                "knowledge_result": {
                    "status": "insufficient_evidence",
                    "error_code": "insufficient_evidence",
                    "attempts": {"tool_loop": {"stop_reason": "finish", "searches": 1}},
                }
            },
            [],
        ),
        (
            [("rag_search", "succeeded")],
            {
                "knowledge_result": {
                    "status": "insufficient_evidence",
                    "error_code": "knowledge_confirmed_none",
                    "attempts": {"tool_loop": {"stop_reason": "finish", "searches": 1}},
                }
            },
            ["document"],
        ),
        # Failed then succeeded counts; succeeded then failed (same or sibling tool) does not.
        (
            [("sql_query", "failed"), ("sql_query", "succeeded")],
            {
                "data_result": {
                    "status": "insufficient_evidence",
                    "error_code": "no_matching_records",
                }
            },
            ["sql"],
        ),
        (
            [("rag_search", "failed"), ("doc_read", "succeeded")],
            {
                "knowledge_result": {
                    "status": "insufficient_evidence",
                    "error_code": "knowledge_confirmed_none",
                }
            },
            ["document"],
        ),
        (
            [("sql_query", "succeeded"), ("sql_query", "failed")],
            {
                "data_result": {
                    "status": "insufficient_evidence",
                    "error_code": "no_matching_records",
                }
            },
            [],
        ),
        (
            [("template_query", "succeeded"), ("sql_query", "failed")],
            {
                "data_result": {
                    "status": "insufficient_evidence",
                    "error_code": "no_matching_records",
                }
            },
            [],
        ),
        (
            [("rag_search", "succeeded"), ("doc_read", "failed")],
            {
                "knowledge_result": {
                    "status": "insufficient_evidence",
                    "error_code": "knowledge_confirmed_none",
                }
            },
            [],
        ),
    ],
)
def test_a1_checked_evidence_sources_rules(
    db_session,
    test_user,
    tool_calls: list[tuple[str, str]],
    result_data: dict,
    expected_checked: list[str],
) -> None:
    task = AnalysisTask(
        user_id=test_user.id,
        question="查过确认没有的证据来源测试",
        status="partial",
        stage="completed",
        result_data={
            **result_data,
            "answer_result": {"kind": "confirmed_none"},
        },
    )
    db_session.add(task)
    db_session.flush()
    for tool_name, tool_status in tool_calls:
        db_session.add(
            ToolCallRecord(
                task_id=task.id,
                tool_name=tool_name,
                tool_contract_version=f"{tool_name}/v1",
                status=tool_status,
                metadata_json={},
            )
        )
        db_session.flush()

    observation = observation_from_persisted_task(
        db_session, case_id="checked-sources-case", task_id=task.id
    )

    assert observation.actual_evidence_sources == []
    assert observation.checked_evidence_sources == expected_checked


def test_a1_checked_evidence_sources_survives_resume_attempt_without_rerun(
    db_session, test_user
) -> None:
    started_at = datetime(2026, 12, 28, tzinfo=timezone.utc)
    task = AnalysisTask(
        user_id=test_user.id,
        question="恢复运行时保留上一轮已成功的文档检索",
        status="partial",
        stage="completed",
        result_data={
            "knowledge_result": {
                "status": "insufficient_evidence",
                "error_code": "knowledge_confirmed_none",
            },
            "answer_result": {"kind": "confirmed_none"},
        },
    )
    db_session.add(task)
    db_session.flush()
    first_attempt = TaskExecutionAttempt(
        task_id=task.id,
        execution_id="attempt-1",
        status="expired",
        lease_expires_at=started_at + timedelta(minutes=1),
        started_at=started_at,
        finished_at=started_at + timedelta(seconds=10),
    )
    resumed_attempt = TaskExecutionAttempt(
        task_id=task.id,
        execution_id="attempt-2",
        status="completed",
        lease_expires_at=started_at + timedelta(minutes=2),
        started_at=started_at + timedelta(seconds=15),
        finished_at=started_at + timedelta(seconds=20),
    )
    db_session.add_all([first_attempt, resumed_attempt])
    db_session.flush()
    db_session.add(
        ToolCallRecord(
            task_id=task.id,
            execution_attempt_id=first_attempt.id,
            tool_name="rag_search",
            tool_contract_version="rag_search/v2",
            status="succeeded",
            metadata_json={},
        )
    )
    db_session.flush()

    observation = observation_from_persisted_task(
        db_session, case_id="resumed-checked-source", task_id=task.id
    )

    assert observation.checked_evidence_sources == ["document"]
