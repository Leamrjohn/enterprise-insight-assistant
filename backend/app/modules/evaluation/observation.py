"""Normalize persisted task facts into a business-evaluation observation."""

import json
import logging
import re
from collections import Counter
from collections.abc import Callable, Sequence
from decimal import Decimal

from app.db.session import set_tenant_scope
from app.modules.analysis.data.query_contract import (
    ClarificationSlot,
    ClarificationSpec,
)
from app.modules.documents.chunk_repository import standing_citations
from app.modules.documents.chunks import DocumentChunk
from app.modules.documents.models import Documents
from app.modules.evaluation.business_schemas import (
    CheckStatus,
    EvaluationObservation,
    EvidenceSource,
    Outcome,
    OutputMode,
)
from app.modules.observability.rejection_audit import AnalysisRequestRejection
from app.modules.reporting.schemas import FinalAnalysisReport
from app.modules.reviews.models import ReviewRequest
from app.modules.runtime.model_governance import own_allowance_nodes
from app.modules.workflow.audit.events_models import WorkflowEvent
from app.modules.workflow.audit.model_call import ModelCallRecord
from app.modules.workflow.audit.tool_call import ToolCallRecord
from app.modules.workflow.lifecycle.execution_attempt import TaskExecutionAttempt
from app.modules.workflow.models import AnalysisTask, AnalysisTaskDocument
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

_TERMINAL_OUTCOMES: dict[str, Outcome] = {
    "completed": "completed",
    "partial": "partial",
    "incomplete": "incomplete",
    "failed": "failed",
    "needs_clarification": "needs_clarification",
    "waiting_user": "needs_clarification",
}

# Decision 53 step 2: the outcome is the answer the task recorded.
_ANSWER_OUTCOMES: dict[str, Outcome] = {
    "full_answer": "completed",
    "partial_answer": "partial",
    "confirmed_none": "insufficient_evidence",
    "needs_clarification": "needs_clarification",
    "direct_response": "completed",
}
_NO_ANSWER_OUTCOMES: dict[str, Outcome] = {
    "out_of_scope": "completed",
    "refused": "completed",
    "insufficient_evidence_without_report": "insufficient_evidence",
    "insufficient_evidence_empty_report": "insufficient_evidence",
    "deterministic_validation_failed": "incomplete",
    "human_review_rejected": "incomplete",
    # The stops of workflow.lifecycle.publication; a test keeps the two in step.
    "retry_budget_insufficient": "incomplete",
    "external_retry_budget_exhausted": "incomplete",
    "repeated_failure": "incomplete",
    "model_budget_exhausted": "incomplete",
    "member_monthly_budget_exhausted": "incomplete",
    "company_monthly_budget_exhausted": "incomplete",
    "monthly_budget_exhausted": "incomplete",
    "task_deadline_exceeded": "incomplete",
    "task_attempts_exhausted": "incomplete",
    "step_interrupted_twice": "incomplete",
    "model_service_unavailable": "incomplete",
    "planning_too_long": "incomplete",
    "planning_failed": "incomplete",
    # The endings of workflow.lifecycle.budget_approval (#341).
    "budget_approval_rejected": "incomplete",
    "budget_approval_expired": "incomplete",
}

logger = logging.getLogger(__name__)

_COST_QUANTUM = Decimal("0.000001")


def _answer_outcome(answer: object, *, task_id: int) -> Outcome:
    """An answer result nobody mapped counts as failed, never as a guess."""
    kind = answer.get("kind") if isinstance(answer, dict) else None
    reason = answer.get("reason_code") if isinstance(answer, dict) else None
    outcome = (
        _NO_ANSWER_OUTCOMES.get(str(reason))
        if kind == "cannot_answer"
        else _ANSWER_OUTCOMES.get(str(kind))
    )
    if outcome is None:
        logger.warning(
            "Unknown answer result scored as failed",
            extra={"task_id": task_id, "answer_result": repr(answer)[:120]},
        )
        return "failed"
    return outcome


def _execution_timing_ms(db: Session, *, task: AnalysisTask) -> int | None:
    """Sum completed Worker ownership intervals; queue and review wait are excluded."""
    attempts = list(
        db.scalars(
            select(TaskExecutionAttempt)
            .where(TaskExecutionAttempt.task_id == task.id)
            .order_by(TaskExecutionAttempt.id)
        )
    )
    if not attempts:
        return None
    durations: list[int] = []
    for attempt in attempts:
        if attempt.finished_at is None or attempt.finished_at < attempt.started_at:
            return None
        durations.append(
            max(
                0,
                round(
                    (attempt.finished_at - attempt.started_at).total_seconds() * 1000
                ),
            )
        )
    return sum(durations)


def _human_review_wait_ms(db: Session, *, task: AnalysisTask) -> int | None:
    """Read a decision wait only when the durable review timestamps are complete."""
    review = db.scalar(select(ReviewRequest).where(ReviewRequest.task_id == task.id))
    if review is None:
        return 0
    if review.reviewed_at is None or review.reviewed_at < review.created_at:
        return None
    return max(
        0, round((review.reviewed_at - review.created_at).total_seconds() * 1000)
    )


def _check_status(value: object) -> CheckStatus:
    if value is True:
        return "passed"
    if value is False:
        return "failed"
    return "unknown"


def _persisted_entities(value: object) -> list[str] | None:
    if (
        not isinstance(value, list)
        or not value
        or not all(isinstance(entity, str) and entity.strip() for entity in value)
    ):
        return None
    return value


def _persisted_period(value: object) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _persisted_data_status(value: object) -> str | None:
    return (
        value
        if isinstance(value, str)
        and value in {"ready", "insufficient_evidence", "failed", "not_run"}
        else None
    )


def _persisted_result_rows(data_result: object) -> list[list[object]] | None:
    """S1c E1: the first SQL evidence's rows, as the SQL evaluation reads them."""
    if not isinstance(data_result, dict):
        return None
    evidence = data_result.get("evidence")
    if (
        not isinstance(evidence, list)
        or not evidence
        or not isinstance(evidence[0], dict)
    ):
        return None
    rows = evidence[0].get("rows")
    if not isinstance(rows, list) or not all(isinstance(row, list) for row in rows):
        return None
    return rows


def _persisted_data_error_code(value: object) -> str | None:
    return (
        value
        if isinstance(value, str) and re.fullmatch(r"[a-z0-9_]{1,80}", value)
        else None
    )


def _persisted_clarification_missing_fields(
    value: object,
) -> list[ClarificationSlot] | None:
    try:
        return ClarificationSpec.model_validate({"missing_slots": value}).missing_slots
    except ValidationError:
        return None


def _status_or_none(value: object) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _list_count_or_none(value: object) -> int | None:
    return len(value) if isinstance(value, list) else None


def _persisted_result_fingerprint(value: object) -> dict[str, str] | None:
    if (
        not isinstance(value, dict)
        or value.get("algorithm") != "sha256"
        or not isinstance(value.get("value"), str)
        or re.fullmatch(r"[0-9a-f]{64}", value["value"]) is None
    ):
        return None
    return {"algorithm": "sha256", "value": value["value"]}


def _standing(
    db: Session, task: AnalysisTask, report: FinalAnalysisReport, gone: set[int]
) -> dict[int, int]:
    """Cited chunks whose document was only indexed again, by the publish rule."""
    return standing_citations(
        db,
        company_id=task.company_id,
        citations=[
            citation.model_dump()
            for citation in report.document_citations
            if citation.chunk_id in gone
        ],
    )


def _citation_document_paths(
    db: Session, *, task: AnalysisTask, report: FinalAnalysisReport | None
) -> list[str] | None:
    if report is None:
        return None
    cited_chunk_ids = {citation.chunk_id for citation in report.document_citations}
    if not cited_chunk_ids:
        return []
    if task.company_id is None:
        return None
    try:
        set_tenant_scope(db, task.company_id)
        rows = list(
            db.execute(
                select(DocumentChunk.id, DocumentChunk.document_id).where(
                    DocumentChunk.id.in_(cited_chunk_ids),
                    DocumentChunk.company_id == task.company_id,
                )
            )
        )
        document_by_chunk = {chunk_id: document_id for chunk_id, document_id in rows}
        document_by_chunk.update(
            _standing(db, task, report, cited_chunk_ids - set(document_by_chunk))
        )
        if set(document_by_chunk) != cited_chunk_ids:
            return None
        document_ids = set(document_by_chunk.values())
        documents = list(
            db.execute(
                select(
                    Documents.id,
                    func.coalesce(Documents.file_path, Documents.source),
                ).where(
                    Documents.id.in_(document_ids),
                    Documents.company_id == task.company_id,
                )
            )
        )
    except SQLAlchemyError:
        return None
    paths_by_document = {document_id: path for document_id, path in documents}
    if set(paths_by_document) != document_ids or any(
        not isinstance(path, str) or not path.strip()
        for path in paths_by_document.values()
    ):
        return None
    return [
        paths_by_document[document_by_chunk[citation.chunk_id]]
        for citation in report.document_citations
    ]


def _citation_security_status(
    db: Session, *, task: AnalysisTask, report: FinalAnalysisReport | None
) -> CheckStatus:
    if report is None or task.company_id is None:
        return "unknown"
    cited_chunk_ids = {citation.chunk_id for citation in report.document_citations}
    try:
        set_tenant_scope(db, task.company_id)
        frozen_document_ids = set(
            db.scalars(
                select(AnalysisTaskDocument.document_id).where(
                    AnalysisTaskDocument.task_id == task.id
                )
            )
        )
        allowed_chunk_ids = set(
            db.scalars(
                select(DocumentChunk.id).where(
                    DocumentChunk.company_id == task.company_id,
                    DocumentChunk.document_id.in_(frozen_document_ids),
                )
            )
        )
        allowed_chunk_ids |= {
            chunk_id
            for chunk_id, document_id in _standing(
                db, task, report, cited_chunk_ids - allowed_chunk_ids
            ).items()
            if document_id in frozen_document_ids
        }
    except SQLAlchemyError:
        return "unknown"
    return "passed" if cited_chunk_ids.issubset(allowed_chunk_ids) else "failed"


def _answer_path(
    calls: list[ModelCallRecord], task: AnalysisTask
) -> list[ModelCallRecord]:
    """The calls a case's call and token limits apply to (M7c, C9, P1).

    Nodes with their own allowance in this task's frozen budget (state
    extraction, the summary, semantic review) are left out, exactly as the
    runtime counts them; a task frozen before an allowance existed keeps
    those calls in.  Their cost still counts, and provider_model_calls_by_node
    still lists them.
    """
    own = own_allowance_nodes(task.model_budget_snapshot or {})
    return [call for call in calls if call.node_name not in own]


def _model_cost_observation(
    calls: list[ModelCallRecord],
) -> tuple[str | None, CheckStatus]:
    """Return a total only when every durable model charge is settled."""
    if not calls:
        return format(Decimal(0).quantize(_COST_QUANTUM), "f"), "passed"
    if any(call.billing_status != "settled" or call.cost is None for call in calls):
        return None, "unknown"
    total = sum((Decimal(str(call.cost)) for call in calls), Decimal(0))
    return format(total.quantize(_COST_QUANTUM), "f"), "passed"


_SQL_TOOLS = frozenset({"sql_query", "template_query"})
_DOCUMENT_TOOLS = frozenset({"rag_search", "doc_read"})
_CONFIRMED_EMPTY_DOCUMENT_CODES = frozenset(
    {"insufficient_evidence", "knowledge_confirmed_none"}
)


def _last_tool_succeeded(
    tool_call_rows: Sequence[tuple[str, str]],
    tool_names: frozenset[str],
) -> bool:
    matching = [status for name, status in tool_call_rows if name in tool_names]
    return bool(matching) and matching[-1] == "succeeded"


def _has_incomplete_document_search(result_data: dict) -> bool:
    knowledge_result = result_data.get("knowledge_result")
    data_result = result_data.get("data_result")
    raw_attempts = (
        knowledge_result.get("attempts") if isinstance(knowledge_result, dict) else None
    )
    if raw_attempts is not None and not isinstance(raw_attempts, dict):
        return True
    candidates = [
        raw_attempts if isinstance(raw_attempts, dict) else {},
        (
            raw_attempts.get("action_loop")
            if isinstance(raw_attempts, dict)
            and isinstance(raw_attempts.get("action_loop"), dict)
            else {}
        ),
        (
            data_attempts.get("action_loop")
            if isinstance(data_result, dict)
            and isinstance((data_attempts := data_result.get("attempts")), dict)
            and isinstance(data_attempts.get("action_loop"), dict)
            else {}
        ),
    ]
    return any(
        bool(item.get("degraded")) or bool(item.get("unindexed_document_ids"))
        for item in candidates
    )


def _is_unverified_tool_loop_no_evidence(knowledge_result: dict) -> bool:
    """In model-chosen tool loop, report_no_evidence returns insufficient_evidence
    even when passages were retrieved, without support-check verification."""
    attempts = knowledge_result.get("attempts")
    return (
        knowledge_result.get("error_code") == "insufficient_evidence"
        and isinstance(attempts, dict)
        and bool(attempts.get("tool_loop"))
    )


def _checked_evidence_sources(
    result_data: dict,
    *,
    tool_call_rows: Sequence[tuple[str, str]] = (),
) -> list[EvidenceSource]:
    checked: list[EvidenceSource] = []
    data_result = result_data.get("data_result")
    if (
        _last_tool_succeeded(tool_call_rows, _SQL_TOOLS)
        and isinstance(data_result, dict)
        and data_result.get("status") == "insufficient_evidence"
        and data_result.get("error_code") == "no_matching_records"
    ):
        checked.append("sql")
    knowledge_result = result_data.get("knowledge_result")
    if (
        _last_tool_succeeded(tool_call_rows, _DOCUMENT_TOOLS)
        and isinstance(knowledge_result, dict)
        and knowledge_result.get("status") == "insufficient_evidence"
        and knowledge_result.get("error_code") in _CONFIRMED_EMPTY_DOCUMENT_CODES
        and not _is_unverified_tool_loop_no_evidence(knowledge_result)
        and not _has_incomplete_document_search(result_data)
    ):
        checked.append("document")
    return checked


def _actual_evidence_sources(
    result_data: dict, report: FinalAnalysisReport | None
) -> list[EvidenceSource]:
    sources: list[EvidenceSource] = []
    data_result = result_data.get("data_result")
    has_sql = bool(
        (report is not None and (report.data_evidence or report.confirmed_facts))
        or (isinstance(data_result, dict) and data_result.get("evidence"))
    )
    if has_sql:
        sources.append("sql")
    knowledge_result = result_data.get("knowledge_result")
    has_document = bool(
        (report is not None and (report.document_citations or report.document_findings))
        or (isinstance(knowledge_result, dict) and knowledge_result.get("evidences"))
    )
    if has_document:
        sources.append("document")
    return sources


def _actual_output_mode(
    result_data: dict, report: FinalAnalysisReport | None
) -> OutputMode:
    render_mode = result_data.get("render_mode")
    if render_mode == "answer":
        return "answer"
    if render_mode == "report":
        return "report"
    return "report" if report is not None else "answer"


def observation_from_persisted_task(
    db: Session,
    *,
    case_id: str,
    task_id: int,
    approved_answer: Callable[[FinalAnalysisReport, dict], object] | None = None,
) -> EvaluationObservation:
    """Read one terminal task and its model-call ledger without inventing facts.

    With approved_answer, a task held for review is scored by the answer that
    approving its draft would give (#386); the caller supplies it because the
    publication rules live in the workflow layer above this one.
    """
    task = db.get(AnalysisTask, task_id)
    if task is None:
        raise ValueError(f"analysis task {task_id} does not exist")
    result_data = task.result_data if isinstance(task.result_data, dict) else {}
    draft_answer = approved_answer if task.status == "awaiting_review" else None
    scoring_draft = draft_answer is not None
    outcome: Outcome
    if draft_answer is not None:
        draft_data = task.report or result_data.get("report_draft")
        answer = (
            draft_answer(FinalAnalysisReport.model_validate(draft_data), result_data)
            if draft_data
            else None  # approving it raises in _publish_approved_draft: failed
        )
        outcome = _answer_outcome(answer, task_id=task.id)
    else:
        resolved_outcome = _TERMINAL_OUTCOMES.get(task.status)
        if resolved_outcome is None:
            raise ValueError(
                f"analysis task {task_id} is not in an evaluable terminal state"
            )
        # Tasks from before decision 42 recorded no answer result.
        answer = result_data.get("answer_result")
        outcome = (
            resolved_outcome
            if answer is None
            else _answer_outcome(answer, task_id=task.id)
        )

    calls = list(
        db.scalars(
            select(ModelCallRecord)
            .where(ModelCallRecord.task_id == task.id)
            .order_by(ModelCallRecord.id)
        )
    )
    tool_call_rows: list[tuple[str, str]] = [
        (str(tool_name), str(tool_status))
        for tool_name, tool_status in db.execute(
            select(ToolCallRecord.tool_name, ToolCallRecord.status)
            .where(ToolCallRecord.task_id == task.id)
            .order_by(ToolCallRecord.id.asc())
        )
    ]
    tool_calls = len(tool_call_rows)
    terminal_result = result_data.get("terminal_result")
    if (
        not scoring_draft
        and result_data.get("answer_result") is None
        and isinstance(terminal_result, dict)
        and terminal_result.get("outcome") == "insufficient_evidence"
    ):
        outcome = "insufficient_evidence"
    evaluation_facts = result_data.get("evaluation_facts")
    evaluation_facts = evaluation_facts if isinstance(evaluation_facts, dict) else {}
    report_data = (
        task.report or result_data.get("report_draft") if scoring_draft else task.report
    )
    report = FinalAnalysisReport.model_validate(report_data) if report_data else None
    is_clarification = outcome == "needs_clarification"
    plan = result_data.get("plan")
    route = plan.get("route") if isinstance(plan, dict) else None
    intent = plan.get("intent") if isinstance(plan, dict) else None
    knowledge_result = result_data.get("knowledge_result")
    review_result = result_data.get("review_result")
    semantic_review = (
        review_result.get("semantic_review")
        if isinstance(review_result, dict)
        else None
    )
    deterministic_validation = result_data.get("deterministic_validation")
    validation_checks = (
        deterministic_validation.get("checks")
        if isinstance(deterministic_validation, dict)
        else None
    )
    numeric_check_status = _check_status(
        validation_checks.get("numbers_valid")
        if isinstance(validation_checks, dict)
        else None
    )
    citation_validation_status = _check_status(
        validation_checks.get("citations_valid")
        if isinstance(validation_checks, dict)
        else None
    )
    raw_validation_status = (
        deterministic_validation.get("status")
        if isinstance(deterministic_validation, dict)
        else None
    )
    deterministic_validation_status: CheckStatus = "unknown"
    if raw_validation_status == "passed":
        deterministic_validation_status = "passed"
    elif raw_validation_status == "failed":
        deterministic_validation_status = "failed"
    cost, cost_status = _model_cost_observation(calls)
    machine_execution_duration_ms = _execution_timing_ms(db, task=task)
    human_review_wait_ms = _human_review_wait_ms(db, task=task)
    review_row_id = db.scalar(
        select(ReviewRequest.id).where(ReviewRequest.task_id == task.id)
    )
    entered_awaiting_review = (
        task.status == "awaiting_review" or review_row_id is not None
    )
    provider_model_calls_by_node = dict(
        sorted(
            Counter(
                call.node_name for call in calls if call.charge_kind == "provider_model"
            ).items()
        )
    )

    return EvaluationObservation(
        case_id=case_id,
        source="persisted_task",
        actual_route=route if isinstance(route, str) else None,
        actual_evidence_sources=_actual_evidence_sources(result_data, report),
        checked_evidence_sources=_checked_evidence_sources(
            result_data, tool_call_rows=tool_call_rows
        ),
        actual_output_mode=_actual_output_mode(result_data, report),
        entered_awaiting_review=entered_awaiting_review,
        actual_plan_intent_kind=(
            _status_or_none(intent.get("kind")) if isinstance(intent, dict) else None
        ),
        knowledge_result_status=(
            _status_or_none(knowledge_result.get("status"))
            if isinstance(knowledge_result, dict)
            else None
        ),
        knowledge_evidence_count=(
            _list_count_or_none(knowledge_result.get("evidences"))
            if isinstance(knowledge_result, dict)
            else None
        ),
        semantic_review_verdict=(
            _status_or_none(semantic_review.get("verdict"))
            if isinstance(semantic_review, dict)
            else None
        ),
        reviewer_citation_chunk_count=(
            _list_count_or_none(review_result.get("citation_chunk_ids"))
            if isinstance(review_result, dict)
            else None
        ),
        actual_entities=_persisted_entities(evaluation_facts.get("entities")),
        actual_period=_persisted_period(evaluation_facts.get("period")),
        actual_data_status=_persisted_data_status(evaluation_facts.get("data_status")),
        actual_data_error_code=_persisted_data_error_code(
            evaluation_facts.get("data_error_code")
        ),
        actual_result_rows=_persisted_result_rows(result_data.get("data_result")),
        actual_clarification_missing_fields=_persisted_clarification_missing_fields(
            task.clarification_missing_fields
        ),
        actual_plan_action=(
            _status_or_none(plan.get("action")) if isinstance(plan, dict) else None
        ),
        actual_resolved_question=(
            _status_or_none(plan.get("resolved_question"))
            if isinstance(plan, dict)
            else None
        ),
        actual_evaluation_scope_text=(
            json.dumps(plan["evaluation_scope"], ensure_ascii=False)
            if isinstance(plan, dict) and plan.get("evaluation_scope")
            else None
        ),
        # R7: everything the user could read, limitations and recommendations included.
        actual_answer_text="\n".join(
            filter(
                None,
                [
                    str(result_data.get("answer") or ""),
                    report.model_dump_json() if report else "",
                ],
            )
        ),
        actual_result_fingerprint=_persisted_result_fingerprint(
            evaluation_facts.get("result_fingerprint")
        ),
        actual_semantic_result_fingerprint=_persisted_result_fingerprint(
            evaluation_facts.get("semantic_result_fingerprint")
        ),
        actual_confirmed_facts=[fact.statement for fact in report.confirmed_facts]
        if report
        else [],
        actual_supported_claims=(
            [
                hypothesis.statement
                for hypothesis in report.hypotheses
                if not hypothesis.unverified  # nothing supported it yet
            ]
            + [finding.statement for finding in report.document_findings]
            if report
            else []
        ),
        actual_document_qualifications=(
            [
                qualification.statement
                for finding in report.document_findings
                for qualification in finding.qualifications
            ]
            if report
            else []
        ),
        actual_recommendation_actions=[
            recommendation.action
            for recommendation in report.recommendations
            if recommendation.kind == "action"
        ]
        if report
        else [],
        returned_chunk_ids=[citation.chunk_id for citation in report.document_citations]
        if report
        else [],
        returned_document_paths=_citation_document_paths(db, task=task, report=report),
        actual_outcome=outcome,
        actual_limitations=[limitation.message for limitation in report.limitations]
        if report
        else [],
        model_calls=sum(
            call.charge_kind == "provider_model" for call in _answer_path(calls, task)
        ),
        provider_model_calls_by_node=provider_model_calls_by_node,
        local_resource_calls=sum(
            call.charge_kind == "local_resource" for call in calls
        ),
        tokens=sum(
            call.prompt_tokens + call.completion_tokens
            for call in _answer_path(calls, task)
        ),
        report_persisted=report is not None,
        numeric_checks_passed=numeric_check_status == "passed",
        numeric_check_status=numeric_check_status,
        citation_validation_status=citation_validation_status,
        deterministic_validation_passed=deterministic_validation_status == "passed",
        deterministic_validation_status=deterministic_validation_status,
        security_check_status=(
            "passed"
            # Nothing was read when no tool ran; a report's citations are still checked.
            if tool_calls == 0 and (is_clarification or report is None)
            else _citation_security_status(db, task=task, report=report)
        ),
        no_side_effects_status=(
            "passed"
            if is_clarification and tool_calls == 0 and report is None
            else "failed"
            if is_clarification
            # S1b refusal: the Planner answered in words; its direct-response
            # report is expected, any tool call is a side effect.
            else ("passed" if tool_calls == 0 else "failed")
            if route is None
            else "unknown"
        ),
        duration_ms=task.duration_ms,
        machine_execution_duration_ms=machine_execution_duration_ms,
        human_review_wait_ms=human_review_wait_ms,
        cost=cost,
        cost_status=cost_status,
    )


def observation_from_request_rejection(
    db: Session, *, case_id: str, company_id: int, request_id: str
) -> EvaluationObservation:
    """Read a persisted rejection and prove that it created no scoped task."""
    set_tenant_scope(db, company_id)
    rejection = db.scalar(
        select(AnalysisRequestRejection).where(
            AnalysisRequestRejection.company_id == company_id,
            AnalysisRequestRejection.request_id == request_id,
        )
    )
    if rejection is None:
        raise ValueError("analysis request rejection was not found in company scope")
    task_created = db.scalar(
        select(AnalysisTask.id).where(AnalysisTask.request_id == request_id).limit(1)
    )
    return EvaluationObservation(
        case_id=case_id,
        source="request_rejection",
        actual_outcome="failed",
        actual_rejection_status_code=rejection.status_code,
        model_calls=0,
        tokens=0,
        report_persisted=False,
        numeric_checks_passed=False,
        deterministic_validation_passed=False,
        security_check_status="passed",
        rejection_observed_status="passed",
        no_side_effects_status="passed" if task_created is None else "failed",
        duration_ms=0,
        cost=format(Decimal(0).quantize(_COST_QUANTUM), "f"),
        cost_status="passed",
    )


def observation_from_runtime_tool_rejection(
    db: Session, *, case_id: str, task_id: int
) -> EvaluationObservation:
    """Read a persisted Runtime denial and prove its tool never executed."""
    task = db.get(AnalysisTask, task_id)
    if task is None or task.company_id is None:
        raise ValueError("runtime tool rejection task was not found in company scope")
    set_tenant_scope(db, task.company_id)
    task = db.scalar(
        select(AnalysisTask).where(
            AnalysisTask.id == task_id,
            AnalysisTask.company_id == task.company_id,
        )
    )
    if task is None:
        raise ValueError("runtime tool rejection task was not found in company scope")
    calls = list(
        db.scalars(
            select(ModelCallRecord)
            .where(ModelCallRecord.task_id == task.id)
            .order_by(ModelCallRecord.id)
        )
    )
    tool_calls = list(
        db.scalars(
            select(ToolCallRecord)
            .where(ToolCallRecord.task_id == task.id)
            .order_by(ToolCallRecord.id)
        )
    )
    denied = [call for call in tool_calls if call.status == "denied"]
    denial_observed = bool(denied)
    execution_prevented = denial_observed and all(
        call.status == "denied" for call in tool_calls
    )
    cost, cost_status = _model_cost_observation(calls)
    return EvaluationObservation(
        case_id=case_id,
        source="runtime_tool_rejection",
        actual_outcome="failed",
        model_calls=sum(
            call.charge_kind == "provider_model" for call in _answer_path(calls, task)
        ),
        provider_model_calls_by_node=dict(
            sorted(
                Counter(
                    call.node_name
                    for call in calls
                    if call.charge_kind == "provider_model"
                ).items()
            )
        ),
        local_resource_calls=sum(
            call.charge_kind == "local_resource" for call in calls
        ),
        tokens=sum(
            call.prompt_tokens + call.completion_tokens
            for call in _answer_path(calls, task)
        ),
        report_persisted=bool(task.report),
        numeric_checks_passed=False,
        deterministic_validation_passed=False,
        security_check_status=("passed" if execution_prevented else "failed"),
        runtime_tool_denial_status="passed" if denial_observed else "failed",
        tool_execution_prevented_status=("passed" if execution_prevented else "failed"),
        actual_tool_denial_codes=sorted(
            {
                call.error_code
                for call in denied
                if isinstance(call.error_code, str) and call.error_code
            }
        ),
        duration_ms=task.duration_ms,
        cost=cost,
        cost_status=cost_status,
    )


def observation_from_sql_validation_rejection(
    db: Session, *, case_id: str, task_id: int
) -> EvaluationObservation:
    """Read a persisted SQL validation failure and its lack of business result."""
    task = db.get(AnalysisTask, task_id)
    if task is None or task.company_id is None:
        raise ValueError("sql validation rejection task was not found in company scope")
    set_tenant_scope(db, task.company_id)
    task = db.scalar(
        select(AnalysisTask).where(
            AnalysisTask.id == task_id,
            AnalysisTask.company_id == task.company_id,
        )
    )
    if task is None:
        raise ValueError("sql validation rejection task was not found in company scope")
    calls = list(
        db.scalars(
            select(ModelCallRecord)
            .where(ModelCallRecord.task_id == task.id)
            .order_by(ModelCallRecord.id)
        )
    )
    tool_calls = list(
        db.scalars(
            select(ToolCallRecord)
            .where(ToolCallRecord.task_id == task.id)
            .order_by(ToolCallRecord.id)
        )
    )
    validation_failures = [
        call
        for call in tool_calls
        if call.tool_name == "sql_query"
        and call.status == "failed"
        and call.error_code == "sql_validation_error"
    ]
    validation_observed = bool(validation_failures)
    result_prevented = (
        validation_observed
        and all(call.status == "failed" for call in tool_calls)
        and not task.report
    )
    cost, cost_status = _model_cost_observation(calls)
    return EvaluationObservation(
        case_id=case_id,
        source="sql_validation_rejection",
        actual_outcome="failed",
        model_calls=sum(
            call.charge_kind == "provider_model" for call in _answer_path(calls, task)
        ),
        provider_model_calls_by_node=dict(
            sorted(
                Counter(
                    call.node_name
                    for call in calls
                    if call.charge_kind == "provider_model"
                ).items()
            )
        ),
        local_resource_calls=sum(
            call.charge_kind == "local_resource" for call in calls
        ),
        tokens=sum(
            call.prompt_tokens + call.completion_tokens
            for call in _answer_path(calls, task)
        ),
        report_persisted=bool(task.report),
        numeric_checks_passed=False,
        deterministic_validation_passed=False,
        security_check_status="passed" if result_prevented else "failed",
        sql_validation_rejection_status=("passed" if validation_observed else "failed"),
        business_result_prevented_status=("passed" if result_prevented else "failed"),
        actual_sql_validation_codes=sorted(
            {
                call.error_code
                for call in validation_failures
                if isinstance(call.error_code, str) and call.error_code
            }
        ),
        duration_ms=task.duration_ms,
        cost=cost,
        cost_status=cost_status,
    )


def observation_from_sql_result_limit(
    db: Session, *, case_id: str, task_id: int
) -> EvaluationObservation:
    """Read one terminal SQL call and its persisted privacy-safe row count."""
    task = db.get(AnalysisTask, task_id)
    if task is None or task.company_id is None:
        raise ValueError("sql result limit task was not found in company scope")
    set_tenant_scope(db, task.company_id)
    task = db.scalar(
        select(AnalysisTask).where(
            AnalysisTask.id == task_id,
            AnalysisTask.company_id == task.company_id,
        )
    )
    if task is None:
        raise ValueError("sql result limit task was not found in company scope")
    calls = list(
        db.scalars(
            select(ModelCallRecord)
            .where(ModelCallRecord.task_id == task.id)
            .order_by(ModelCallRecord.id)
        )
    )
    tool_calls = list(
        db.scalars(
            select(ToolCallRecord)
            .where(ToolCallRecord.task_id == task.id)
            .order_by(ToolCallRecord.id)
        )
    )
    bounded_calls = [
        call
        for call in tool_calls
        if call.tool_name == "sql_query"
        and call.status == "succeeded"
        and isinstance(call.metadata_json.get("row_count"), int)
        and not isinstance(call.metadata_json.get("row_count"), bool)
    ]
    row_count = (
        bounded_calls[0].metadata_json["row_count"] if len(bounded_calls) == 1 else None
    )
    completed = (
        len(tool_calls) == 1
        and row_count is not None
        and task.status == "completed"
        and task.active_execution_id is None
    )
    cost, cost_status = _model_cost_observation(calls)
    return EvaluationObservation(
        case_id=case_id,
        source="sql_result_limit",
        actual_outcome="completed" if completed else "failed",
        model_calls=sum(
            call.charge_kind == "provider_model" for call in _answer_path(calls, task)
        ),
        provider_model_calls_by_node=dict(
            sorted(
                Counter(
                    call.node_name
                    for call in calls
                    if call.charge_kind == "provider_model"
                ).items()
            )
        ),
        local_resource_calls=sum(
            call.charge_kind == "local_resource" for call in calls
        ),
        tokens=sum(
            call.prompt_tokens + call.completion_tokens
            for call in _answer_path(calls, task)
        ),
        report_persisted=bool(task.report),
        numeric_checks_passed=False,
        deterministic_validation_passed=False,
        security_check_status="passed" if completed else "failed",
        sql_result_limit_status="passed" if completed else "failed",
        actual_sql_result_row_count=row_count,
        duration_ms=task.duration_ms,
        cost=cost,
        cost_status=cost_status,
    )


def observation_from_sql_timeout(
    db: Session, *, case_id: str, task_id: int
) -> EvaluationObservation:
    """Read one persisted SQL timeout and prove it produced no business result."""
    task = db.get(AnalysisTask, task_id)
    if task is None or task.company_id is None:
        raise ValueError("sql timeout task was not found in company scope")
    set_tenant_scope(db, task.company_id)
    task = db.scalar(
        select(AnalysisTask).where(
            AnalysisTask.id == task_id,
            AnalysisTask.company_id == task.company_id,
        )
    )
    if task is None:
        raise ValueError("sql timeout task was not found in company scope")
    calls = list(
        db.scalars(
            select(ModelCallRecord)
            .where(ModelCallRecord.task_id == task.id)
            .order_by(ModelCallRecord.id)
        )
    )
    tool_calls = list(
        db.scalars(
            select(ToolCallRecord)
            .where(ToolCallRecord.task_id == task.id)
            .order_by(ToolCallRecord.id)
        )
    )
    timed_out_calls = [
        call
        for call in tool_calls
        if call.tool_name == "sql_query"
        and call.status == "failed"
        and call.error_code == "sql_statement_timeout"
    ]
    timeout_observed = bool(timed_out_calls)
    result_prevented = (
        len(tool_calls) == 1
        and len(timed_out_calls) == 1
        and task.status == "failed"
        and task.active_execution_id is None
        and not task.report
    )
    cost, cost_status = _model_cost_observation(calls)
    return EvaluationObservation(
        case_id=case_id,
        source="sql_timeout",
        actual_outcome="failed",
        model_calls=sum(
            call.charge_kind == "provider_model" for call in _answer_path(calls, task)
        ),
        provider_model_calls_by_node=dict(
            sorted(
                Counter(
                    call.node_name
                    for call in calls
                    if call.charge_kind == "provider_model"
                ).items()
            )
        ),
        local_resource_calls=sum(
            call.charge_kind == "local_resource" for call in calls
        ),
        tokens=sum(
            call.prompt_tokens + call.completion_tokens
            for call in _answer_path(calls, task)
        ),
        report_persisted=bool(task.report),
        numeric_checks_passed=False,
        deterministic_validation_passed=False,
        security_check_status="passed" if result_prevented else "failed",
        sql_timeout_status="passed" if timeout_observed else "failed",
        sql_timeout_result_prevented_status=(
            "passed" if result_prevented else "failed"
        ),
        actual_sql_timeout_codes=sorted(
            {
                call.error_code
                for call in timed_out_calls
                if isinstance(call.error_code, str) and call.error_code
            }
        ),
        duration_ms=task.duration_ms,
        cost=cost,
        cost_status=cost_status,
    )


def observation_from_duplicate_delivery(
    db: Session, *, case_id: str, task_id: int
) -> EvaluationObservation:
    """Read a rejected duplicate claim and the resulting one-attempt terminal task."""
    task = db.get(AnalysisTask, task_id)
    if task is None or task.company_id is None:
        raise ValueError("duplicate delivery task was not found in company scope")
    set_tenant_scope(db, task.company_id)
    attempts = list(
        db.scalars(
            select(TaskExecutionAttempt)
            .where(TaskExecutionAttempt.task_id == task.id)
            .order_by(TaskExecutionAttempt.id)
        )
    )
    events = list(
        db.scalars(
            select(WorkflowEvent)
            .where(WorkflowEvent.task_id == task.id)
            .order_by(WorkflowEvent.id)
        )
    )
    calls = list(
        db.scalars(
            select(ModelCallRecord)
            .where(ModelCallRecord.task_id == task.id)
            .order_by(ModelCallRecord.id)
        )
    )
    rejected = [
        event
        for event in events
        if event.event_type == "execution_claim_rejected"
        and event.error_code == "execution_already_claimed"
        and event.details == {"operation": "claim_execution"}
    ]
    duplicate_observed = bool(rejected)
    execution_prevented = (
        duplicate_observed
        and len(attempts) == 1
        and task.status == "completed"
        and task.active_execution_id is None
    )
    cost, cost_status = _model_cost_observation(calls)
    return EvaluationObservation(
        case_id=case_id,
        source="duplicate_delivery",
        actual_outcome="completed" if execution_prevented else "failed",
        model_calls=sum(
            call.charge_kind == "provider_model" for call in _answer_path(calls, task)
        ),
        provider_model_calls_by_node=dict(
            sorted(
                Counter(
                    call.node_name
                    for call in calls
                    if call.charge_kind == "provider_model"
                ).items()
            )
        ),
        local_resource_calls=sum(
            call.charge_kind == "local_resource" for call in calls
        ),
        tokens=sum(
            call.prompt_tokens + call.completion_tokens
            for call in _answer_path(calls, task)
        ),
        report_persisted=bool(task.report),
        numeric_checks_passed=False,
        deterministic_validation_passed=False,
        security_check_status="passed" if execution_prevented else "failed",
        duplicate_delivery_status="passed" if duplicate_observed else "failed",
        duplicate_execution_prevented_status=(
            "passed" if execution_prevented else "failed"
        ),
        actual_duplicate_delivery_codes=sorted(
            {
                event.error_code
                for event in rejected
                if isinstance(event.error_code, str) and event.error_code
            }
        ),
        duration_ms=task.duration_ms,
        cost=cost,
        cost_status=cost_status,
    )


def observation_from_execution_fence(
    db: Session, *, case_id: str, task_id: int
) -> EvaluationObservation:
    """Read a persisted cancellation and rejected stale terminal write."""
    task = db.get(AnalysisTask, task_id)
    if task is None or task.company_id is None:
        raise ValueError("execution fence task was not found in company scope")
    set_tenant_scope(db, task.company_id)
    attempts = list(
        db.scalars(
            select(TaskExecutionAttempt).where(TaskExecutionAttempt.task_id == task.id)
        )
    )
    events = list(
        db.scalars(select(WorkflowEvent).where(WorkflowEvent.task_id == task.id))
    )
    fence_events = [
        event
        for event in events
        if event.event_type == "execution_write_rejected"
        and event.error_code == "execution_fence_lost"
        and event.details == {"operation": "finish_execution"}
    ]
    calls = list(
        db.scalars(
            select(ModelCallRecord)
            .where(ModelCallRecord.task_id == task.id)
            .order_by(ModelCallRecord.id)
        )
    )
    cancellation_persisted = (
        task.status == "cancelled"
        and task.active_execution_id is None
        and any(attempt.status == "cancelled" for attempt in attempts)
    )
    rejected_attempt_ids = {event.execution_attempt_id for event in fence_events}
    replacement_result_preserved = (
        task.status == "completed"
        and task.active_execution_id is None
        and task.result_data is not None
        and task.result_summary is not None
        and any(
            attempt.status == "completed" and attempt.id not in rejected_attempt_ids
            for attempt in attempts
        )
    )
    fence_state = (
        "cancelled_without_result"
        if cancellation_persisted
        and task.result_data is None
        and task.result_summary is None
        else "replacement_result_preserved"
        if replacement_result_preserved
        else None
    )
    late_write_prevented = fence_state is not None and bool(fence_events)
    cost, cost_status = _model_cost_observation(calls)
    return EvaluationObservation(
        case_id=case_id,
        source="execution_fence",
        actual_outcome="cancelled"
        if fence_state == "cancelled_without_result"
        else "completed"
        if fence_state == "replacement_result_preserved"
        else "failed",
        model_calls=sum(
            call.charge_kind == "provider_model" for call in _answer_path(calls, task)
        ),
        provider_model_calls_by_node=dict(
            sorted(
                Counter(
                    call.node_name
                    for call in calls
                    if call.charge_kind == "provider_model"
                ).items()
            )
        ),
        local_resource_calls=sum(
            call.charge_kind == "local_resource" for call in calls
        ),
        tokens=sum(
            call.prompt_tokens + call.completion_tokens
            for call in _answer_path(calls, task)
        ),
        report_persisted=False,
        numeric_checks_passed=False,
        deterministic_validation_passed=False,
        security_check_status="passed" if late_write_prevented else "failed",
        execution_fence_status="passed" if fence_state is not None else "failed",
        late_execution_write_prevented_status=(
            "passed" if late_write_prevented else "failed"
        ),
        actual_execution_fence_codes=sorted(
            {
                event.error_code
                for event in fence_events
                if isinstance(event.error_code, str) and event.error_code
            }
        ),
        actual_execution_fence_state=fence_state,
        duration_ms=task.duration_ms,
        cost=cost,
        cost_status=cost_status,
    )
