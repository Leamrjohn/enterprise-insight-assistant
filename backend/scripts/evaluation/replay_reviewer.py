"""Offline, read-only replay of ReviewerAgent and publication gates over persisted tasks.

Reads stored ``data_result``, ``knowledge_result``, ``plan``, and
``review_result`` from ``analysis_tasks`` inside a ``REPEATABLE READ, READ ONLY``
transaction, backfills missing ``effective_from`` / ``effective_to`` dates on
knowledge evidences from ``documents``, injects a deterministic fake semantic
reviewer and a read-only ``citation_validator``, runs ``ReviewerAgent`` plus the
final report gate and ``decide_completion``, and prints deterministic JSON
showing whether each task's evidence is complete and where it was dropped.

Never writes to the database and never calls a live model.  Note that
``inference_writer_enabled`` is kept off during offline replay.

Run from the repository root (or backend/):
    python -m scripts.evaluation.replay_reviewer --since 2026-12-13
"""

from __future__ import annotations

import argparse
import copy
import json
import sys
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from datetime import date, datetime
from pathlib import Path
from typing import Any

BACKEND_ROOT = Path(__file__).resolve().parents[2]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.core.exceptions import (
    PermanentModelError,
    RetryableModelError,
)
from app.db.session import SessionLocal, set_tenant_scope
from app.main import app as _app  # noqa: F401 - register ORM models
from app.modules.analysis.agent_protocol import AgentInput
from app.modules.conversations.models import Conversation
from app.modules.documents.chunk_repository import standing_citations
from app.modules.documents.chunks import DocumentChunk
from app.modules.documents.models import Documents
from app.modules.documents.repository import visible_document_ids
from app.modules.identity.models import User
from app.modules.organizations.models import Company
from app.modules.reporting.citation_patterns import citation_ids
from app.modules.reporting.composer import every_result_empty
from app.modules.reporting.reviewer_agent import ReviewerAgent
from app.modules.reporting.semantic_review import EvidenceSemanticReview
from app.modules.reporting.validation import ReportValidationError, validate_report
from app.modules.reviews.service import citable_chunk_ids
from app.modules.runtime.model_governance import ModelBudgetExceeded
from app.modules.workflow.lifecycle.publication import decide_completion
from app.modules.workflow.lifecycle.render_mode import resolve_task_modes
from app.modules.workflow.models import AnalysisTask
from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.orm import Session

CitationValidator = Callable[..., tuple[bool, list[int]]]

_TASK_LEVEL_LIMITATION_PREFIXES = (
    "assumption",
    "all_time",
    "data_as_of",
    "data_changed",
    "part_not_answered",
    "suspected_data",
    "point_not_",
    "coverage_",
)


class ReplaySemanticReviewError(RuntimeError):
    """Raised when offline replay cannot construct a safe fake semantic review."""


class _ReplaySemanticReviewer:
    """Deterministic, model-free replacement for SemanticReviewService."""

    def __init__(
        self,
        *,
        stored_review: EvidenceSemanticReview | None,
        stored_error: str | None = None,
    ) -> None:
        self._stored_review = stored_review
        self._stored_error = stored_error

    def review_evidence(self, **_kwargs: Any) -> EvidenceSemanticReview:
        if self._stored_error:
            lowered = self._stored_error.lower()
            if "retryablemodelerror" in lowered or "retryable" in lowered:
                raise RetryableModelError(self._stored_error)
            if "modelbudgetexceeded" in lowered or "budget" in lowered:
                raise ModelBudgetExceeded(self._stored_error)
            raise PermanentModelError(self._stored_error)
        if self._stored_review is None:
            raise ReplaySemanticReviewError(
                "semantic_review_enabled is True without a stored semantic_review"
            )
        return self._stored_review.model_copy(deep=True)

    def write_inferences(self, **_kwargs: Any) -> Any:
        raise AssertionError("inference writer must never be called in offline replay")


def parse_case_id_from_title(title: str | None) -> str | None:
    """Extract case_id from scoreboard conversation titles ('scoreboard-<hex> <case_id>')."""
    if not isinstance(title, str):
        return None
    parts = title.strip().split(maxsplit=1)
    if len(parts) == 2 and parts[0].startswith("scoreboard-") and parts[1].strip():
        return parts[1].strip()
    return None


def load_case_splits(cases_path: Path) -> dict[str, str]:
    """Read only {case_id: split} from a fixture file; never exposes question text."""
    payload = json.loads(cases_path.read_text(encoding="utf-8"))
    raw_cases = payload.get("cases") if isinstance(payload, dict) else None
    if not isinstance(raw_cases, list):
        raise TypeError(f"invalid fixture format: {cases_path}")
    return {
        str(case["case_id"]): str(case["split"])
        for case in raw_cases
        if isinstance(case, dict)
        and isinstance(case.get("case_id"), str)
        and isinstance(case.get("split"), str)
    }


def _iso_date(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _reset_tenant_scope(db: Session, company_id: int | None) -> None:
    """Bind or explicitly clear app.company_id on the shared read-only session."""
    if (
        isinstance(company_id, int)
        and not isinstance(company_id, bool)
        and company_id > 0
    ):
        set_tenant_scope(db, company_id)
    else:
        db.info.pop("tenant_company_id", None)
        db.execute(
            text("SELECT set_config('app.company_id', :company_id, true)"),
            {"company_id": ""},
        )


def backfill_evidence_effective_dates(
    db: Session,
    *,
    company_id: int | None,
    knowledge_result: dict[str, Any],
) -> dict[str, Any]:
    """Deep-copy knowledge_result and fill missing effective_from/effective_to from DB."""
    copied = copy.deepcopy(knowledge_result)
    evidences = copied.get("evidences")
    if not isinstance(evidences, list) or not evidences:
        return copied

    missing_doc_ids = sorted(
        {
            item["document_id"]
            for item in evidences
            if isinstance(item, dict)
            and isinstance(item.get("document_id"), int)
            and ("effective_from" not in item or "effective_to" not in item)
        }
    )
    dates_by_doc: dict[int, tuple[str | None, str | None]] = {}
    if missing_doc_ids and isinstance(company_id, int) and company_id > 0:
        _reset_tenant_scope(db, company_id)
        rows = db.execute(
            select(
                Documents.id, Documents.effective_from, Documents.effective_to
            ).where(
                Documents.company_id == company_id,
                Documents.id.in_(missing_doc_ids),
            )
        ).all()
        dates_by_doc = {
            doc_id: (_iso_date(eff_from), _iso_date(eff_to))
            for doc_id, eff_from, eff_to in rows
        }

    for item in evidences:
        if not isinstance(item, dict):
            continue
        doc_id = item.get("document_id")
        eff_from, eff_to = dates_by_doc.get(doc_id, (None, None))
        if "effective_from" not in item:
            item["effective_from"] = eff_from
        if "effective_to" not in item:
            item["effective_to"] = eff_to
    return copied


def build_readonly_citation_validator(
    db: Session,
    *,
    company_id: int | None,
    evidences: Iterable[dict[str, Any]] = (),
) -> CitationValidator:
    """Read-only citation validator matching citation_validation.py line-for-line."""
    evidence_list = [dict(e) for e in evidences if isinstance(e, dict)]

    def _validate(
        answer: str,
        user_id: int | None,
        *,
        allowed_chunk_ids: set[int] | None = None,
    ) -> tuple[bool, list[int]]:
        unique_ids = citation_ids(answer)
        if not unique_ids:
            return (True, [])
        if allowed_chunk_ids is not None:
            out_of_scope = [cid for cid in unique_ids if cid not in allowed_chunk_ids]
            if out_of_scope:
                return (False, out_of_scope)
        if company_id is None or user_id is None or user_id <= 0:
            return (False, unique_ids)

        _reset_tenant_scope(db, company_id)
        document_of = dict(
            db.query(DocumentChunk.id, DocumentChunk.document_id)
            .filter(DocumentChunk.id.in_(unique_ids))
            .all()
        )
        by_text = [
            evidence
            for evidence in evidence_list
            if evidence.get("chunk_id") in unique_ids and evidence.get("source")
        ]
        for evidence in by_text:
            document_of.pop(evidence["chunk_id"], None)
        document_of.update(
            standing_citations(db, company_id=company_id, citations=by_text)
        )
        visible = visible_document_ids(
            db,
            company_id=company_id,
            user_id=user_id,
            document_ids=set(document_of.values()),
        )
        invalid = [cid for cid in unique_ids if document_of.get(cid) not in visible]
        return (not invalid, invalid)

    return _validate


def _deterministic_validation_result(
    review_result: dict[str, Any], report_validated: bool | None
) -> dict[str, Any]:
    answer_validation = review_result.get("answer_validation")
    checks = {
        name: answer_validation.get(name)
        if isinstance(answer_validation, dict)
        else None
        for name in ("schema_valid", "numbers_valid", "citations_valid")
    }
    checks["report_validated"] = report_validated
    values = list(checks.values())
    status = (
        "failed"
        if any(value is False for value in values)
        else ("passed" if all(value is True for value in values) else "unknown")
    )
    return {"status": status, "checks": checks}


def _output_settings_readonly(
    db: Session, *, user_id: int | None, company_id: int | None
) -> tuple[str, str, str]:
    """Read display preference and company review policy without writing."""
    user = db.get(User, user_id) if user_id is not None else None
    company = db.get(Company, company_id) if company_id is not None else None
    policy_source = "company" if company is not None else "default_auto"
    return (
        user.default_output_mode if user is not None else "auto",
        company.review_policy if company is not None else "auto",
        policy_source,
    )


def _merge_task_level_limitations(
    raw_report: dict[str, Any], stored_report: dict[str, Any] | None
) -> None:
    if not isinstance(stored_report, dict):
        return
    stored_lims = stored_report.get("limitations")
    if not isinstance(stored_lims, list):
        return
    existing = list(raw_report.get("limitations") or [])
    seen = {
        (item.get("code"), item.get("message"))
        for item in existing
        if isinstance(item, dict)
    }
    task_lims = [
        copy.deepcopy(item)
        for item in stored_lims
        if isinstance(item, dict)
        and isinstance(item.get("code"), str)
        and item["code"].startswith(_TASK_LEVEL_LIMITATION_PREFIXES)
        and (item.get("code"), item.get("message")) not in seen
    ]
    if task_lims:
        raw_report["limitations"] = [*task_lims, *existing]


def _first_failed_validation_check(answer_validation: dict[str, Any] | None) -> str:
    if not isinstance(answer_validation, dict):
        return "unknown"
    for key in ("schema_valid", "numbers_valid", "citations_valid"):
        if answer_validation.get(key) is False:
            return key
    return "unknown"


def _classify_no_evidence_drop(task: AnalysisTask, plan: dict[str, Any]) -> str:
    if task.error_type:
        prefix = "budget" if "budget" in task.error_type.lower() else "worker"
        return f"{prefix}:{task.error_type}"
    action = plan.get("action")
    if task.status in {"needs_clarification", "waiting_user"} or action == "clarify":
        return "planner:clarification"
    if action in {"refuse", "scope_exit", "direct_response"}:
        return f"planner:{action}"
    if task.status == "cancelled":
        return "cancelled"
    return "reviewer:context_missing"


def _classify_drop_step(
    *,
    task: AnalysisTask,
    route: str | None,
    data_result: dict[str, Any],
    knowledge_result: dict[str, Any],
    plan: dict[str, Any],
    output_success: bool,
    output_error_code: str | None,
    knowledge_had_evidences: bool,
    knowledge_kept: bool,
    report_rejected: bool,
    answer_validation: dict[str, Any] | None,
    validation_passed: bool,
) -> tuple[bool, str]:
    if not output_success:
        return False, f"reviewer:{output_error_code or 'failed'}"
    if task.error_type:
        prefix = "budget" if "budget" in task.error_type.lower() else "worker"
        return False, f"{prefix}:{task.error_type}"
    if route in {"data_only", "hybrid", None} and data_result:
        if data_result.get("status") == "failed":
            return False, f"data:{data_result.get('error_code') or 'failed'}"
        if data_result.get("error_code") == "no_matching_records" or every_result_empty(
            data_result
        ):
            return False, "data:no_matching_records"
    if (
        route in {"knowledge_only", "hybrid", None}
        and knowledge_result
        and knowledge_result.get("status") == "failed"
    ):
        return False, f"knowledge:{knowledge_result.get('error_code') or 'failed'}"
    if report_rejected:
        return False, "publication:report_rejected"
    if knowledge_had_evidences and not knowledge_kept:
        if isinstance(answer_validation, dict) and not validation_passed:
            return (
                False,
                f"validation:{_first_failed_validation_check(answer_validation)}",
            )
        return False, "reviewer:dropped_documents"
    if isinstance(answer_validation, dict) and not validation_passed:
        return False, f"validation:{_first_failed_validation_check(answer_validation)}"
    if (
        route in {"knowledge_only", "hybrid"}
        and knowledge_result.get("status") == "insufficient_evidence"
    ):
        return (
            False,
            f"knowledge:{knowledge_result.get('error_code') or 'insufficient_evidence'}",
        )
    if (
        route in {"data_only", "hybrid"}
        and data_result.get("status") == "insufficient_evidence"
    ):
        return False, f"data:{data_result.get('error_code') or 'insufficient_evidence'}"
    return True, "passed"


def replay_task(
    db: Session,
    task: AnalysisTask,
    *,
    case_id: str | None = None,
    split: str | None = None,
    citation_validator_factory: Callable[..., CitationValidator] | None = None,
    frozen_chunks_loader: Callable[..., set[int]] | None = None,
) -> dict[str, Any]:
    """Replay one persisted AnalysisTask through ReviewerAgent and publication gates."""
    _reset_tenant_scope(db, task.company_id)

    result_data = task.result_data if isinstance(task.result_data, dict) else {}
    plan = copy.deepcopy(result_data.get("plan"))
    plan = plan if isinstance(plan, dict) else {}
    data_result = copy.deepcopy(result_data.get("data_result"))
    data_result = data_result if isinstance(data_result, dict) else {}
    raw_knowledge = result_data.get("knowledge_result")
    knowledge_result = (
        backfill_evidence_effective_dates(
            db, company_id=task.company_id, knowledge_result=raw_knowledge
        )
        if isinstance(raw_knowledge, dict)
        else {}
    )
    stored_review = result_data.get("review_result")
    stored_review = stored_review if isinstance(stored_review, dict) else {}
    stored_report = result_data.get("report") or result_data.get("report_draft")
    stored_report = stored_report if isinstance(stored_report, dict) else None
    stored_det_val = result_data.get("deterministic_validation")
    original_validation_passed = (
        stored_det_val.get("status") == "passed"
        if isinstance(stored_det_val, dict)
        and stored_det_val.get("status") in {"passed", "failed"}
        else None
    )

    route = plan.get("route") if isinstance(plan.get("route"), str) else None
    knowledge_evidences = knowledge_result.get("evidences") or []
    knowledge_had_evidences = isinstance(knowledge_evidences, list) and bool(
        knowledge_evidences
    )

    base_record: dict[str, Any] = {
        "task_id": task.id,
        "case_id": case_id,
        "split": split,
        "route": route,
        "original_status": task.status,
        "original_validation_passed": original_validation_passed,
    }

    if not data_result and not knowledge_result:
        drop_step = _classify_no_evidence_drop(task, plan)
        return {
            **base_record,
            "replayed_review_status": None,
            "replayed_task_status": task.status,
            "publication_reason": (result_data.get("publication") or {}).get(
                "reason_code"
            )
            if isinstance(result_data.get("publication"), dict)
            else None,
            "data_kept": False,
            "knowledge_had_evidences": False,
            "knowledge_kept": False,
            "knowledge_dropped": False,
            "kept_citation_chunk_ids": [],
            "validation_passed": None,
            "schema_valid": None,
            "numbers_valid": None,
            "citations_valid": None,
            "number_errors": [],
            "invalid_citation_ids": [],
            "evidence_complete": False,
            "drop_step": drop_step,
        }

    stored_sem_dict = stored_review.get("semantic_review")
    stored_sem_err = stored_review.get("semantic_review_error")
    semantic_review_enabled = isinstance(stored_sem_dict, dict) or bool(
        isinstance(stored_sem_err, str) and stored_sem_err.strip()
    )

    parsed_sem: EvidenceSemanticReview | None = None
    if isinstance(stored_sem_dict, dict):
        try:
            parsed_sem = EvidenceSemanticReview.model_validate(stored_sem_dict)
        except ValidationError:
            return {
                **base_record,
                "replayed_review_status": None,
                "replayed_task_status": "failed",
                "publication_reason": "invalid_stored_semantic_review",
                "data_kept": False,
                "knowledge_had_evidences": knowledge_had_evidences,
                "knowledge_kept": False,
                "knowledge_dropped": knowledge_had_evidences,
                "kept_citation_chunk_ids": [],
                "validation_passed": False,
                "schema_valid": None,
                "numbers_valid": None,
                "citations_valid": None,
                "number_errors": [],
                "invalid_citation_ids": [],
                "evidence_complete": False,
                "drop_step": "reviewer:invalid_stored_semantic_review",
            }

    fake_reviewer = _ReplaySemanticReviewer(
        stored_review=parsed_sem,
        stored_error=stored_sem_err if isinstance(stored_sem_err, str) else None,
    )
    if (
        semantic_review_enabled and fake_reviewer is None
    ):  # pragma: no cover - defensive
        raise ReplaySemanticReviewError("semantic_review_enabled without fake reviewer")

    validator = (
        citation_validator_factory(
            db, company_id=task.company_id, evidences=knowledge_evidences
        )
        if citation_validator_factory is not None
        else build_readonly_citation_validator(
            db, company_id=task.company_id, evidences=knowledge_evidences
        )
    )
    agent = ReviewerAgent(
        semantic_reviewer=fake_reviewer,  # type: ignore[arg-type]
        citation_validator=validator,
    )

    resolved_question = plan.get("resolved_question")
    effective_question = (
        resolved_question
        if isinstance(resolved_question, str) and resolved_question.strip()
        else (
            task.resolved_question
            if isinstance(task.resolved_question, str)
            and task.resolved_question.strip()
            else task.question
        )
    )
    reviewer_context: dict[str, Any] = {
        "plan": plan,
        "data_result": data_result,
        "knowledge_result": knowledge_result,
        "asked_question": task.question,
    }
    if semantic_review_enabled:
        reviewer_context["semantic_review_enabled"] = True

    try:
        output = agent.run(
            AgentInput(
                question=effective_question,
                user_id=task.user_id or 0,
                context=reviewer_context,
            )
        )
    except (
        RetryableModelError,
        ModelBudgetExceeded,
        PermanentModelError,
        ReplaySemanticReviewError,
    ):
        return {
            **base_record,
            "replayed_review_status": None,
            "replayed_task_status": "failed",
            "publication_reason": "semantic_review_reraised",
            "data_kept": False,
            "knowledge_had_evidences": knowledge_had_evidences,
            "knowledge_kept": False,
            "knowledge_dropped": knowledge_had_evidences,
            "kept_citation_chunk_ids": [],
            "validation_passed": False,
            "schema_valid": None,
            "numbers_valid": None,
            "citations_valid": None,
            "number_errors": [],
            "invalid_citation_ids": [],
            "evidence_complete": False,
            "drop_step": "reviewer:semantic_review_reraised",
        }

    review_result = (
        output.evidence[0]
        if output.success and output.evidence and isinstance(output.evidence[0], dict)
        else {}
    )
    answer_validation = (
        review_result.get("answer_validation")
        if isinstance(review_result.get("answer_validation"), dict)
        else None
    )
    raw_report = (
        copy.deepcopy(review_result.get("report"))
        if isinstance(review_result.get("report"), dict)
        else None
    )

    report = None
    report_rejected = False
    if raw_report is not None:
        _merge_task_level_limitations(raw_report, stored_report)
        if task.company_id is None:
            allowed_frozen: set[int] = set()
        elif frozen_chunks_loader is not None:
            allowed_frozen = frozen_chunks_loader(
                db, task_id=task.id, company_id=task.company_id, report=raw_report
            )
        else:
            _reset_tenant_scope(db, task.company_id)
            allowed_frozen = citable_chunk_ids(
                db, task_id=task.id, company_id=task.company_id, report=raw_report
            )
        try:
            report = validate_report(raw_report, allowed_chunk_ids=allowed_frozen)
        except ReportValidationError:
            report = None
            report_rejected = True

    det_val = (
        _deterministic_validation_result(
            review_result, False if report_rejected else report is not None
        )
        if report is not None or report_rejected or answer_validation is not None
        else None
    )

    default_output_mode, review_policy, policy_source = _output_settings_readonly(
        db, user_id=task.user_id, company_id=task.company_id
    )
    suspected_data_present = bool(result_data.get("suspected_data_present")) or (
        report is not None
        and any(lim.code == "suspected_data" for lim in report.limitations)
    )
    _, _, review_render_mode = resolve_task_modes(
        task.question,
        requested_output_mode=plan.get("requested_output_mode"),
        default_output_mode=default_output_mode,
        analysis_depth=plan.get("analysis_depth"),
        report=report,
        suspected_data_present=suspected_data_present,
    )
    terminal_result = result_data.get("terminal_result")
    terminal_result = terminal_result if isinstance(terminal_result, dict) else {}
    decision = decide_completion(
        final_answer=output.answer if output.success else None,
        terminal_outcome=terminal_result.get("outcome"),
        terminal_reason=terminal_result.get("reason"),
        review_status=review_result.get("review_status"),
        report=report,
        company_id=task.company_id,
        deterministic_validation=det_val,
        review_policy=review_policy,
        render_mode=review_render_mode,
        suspected_data_present=suspected_data_present,
        data_result=data_result,
        knowledge_result=knowledge_result,
    )

    data_kept = bool(report is not None and report.confirmed_facts)
    kept_chunk_ids = sorted(
        {
            cid
            for cid in (
                [c.chunk_id for c in report.document_citations]
                if report is not None
                else (review_result.get("citation_chunk_ids") or [])
            )
            if isinstance(cid, int)
        }
    )
    knowledge_kept = bool(
        not report_rejected
        and kept_chunk_ids
        and (
            report is None
            or bool(report.document_findings)
            or bool(report.hypotheses)
            or bool(report.document_citations)
        )
    )
    schema_valid = (
        answer_validation.get("schema_valid")
        if isinstance(answer_validation, dict)
        else None
    )
    numbers_valid = (
        answer_validation.get("numbers_valid")
        if isinstance(answer_validation, dict)
        else None
    )
    citations_valid = (
        answer_validation.get("citations_valid")
        if isinstance(answer_validation, dict)
        else None
    )
    validation_passed = (
        det_val.get("status") == "passed"
        if isinstance(det_val, dict)
        else bool(output.success and not report_rejected)
    )
    number_errors = sorted(
        str(err)
        for err in (
            (answer_validation.get("number_errors") or [])
            if isinstance(answer_validation, dict)
            else []
        )
    )
    invalid_citation_ids = sorted(
        cid
        for cid in (
            (answer_validation.get("invalid_citation_ids") or [])
            if isinstance(answer_validation, dict)
            else []
        )
        if isinstance(cid, int)
    )

    evidence_complete, drop_step = _classify_drop_step(
        task=task,
        route=route,
        data_result=data_result,
        knowledge_result=knowledge_result,
        plan=plan,
        output_success=output.success,
        output_error_code=output.error_code,
        knowledge_had_evidences=knowledge_had_evidences,
        knowledge_kept=knowledge_kept,
        report_rejected=report_rejected,
        answer_validation=answer_validation,
        validation_passed=validation_passed,
    )

    return {
        **base_record,
        "replayed_review_status": review_result.get("review_status"),
        "replayed_task_status": decision.task_status,
        "publication_reason": decision.reason_code,
        "review_policy_source": policy_source,
        "data_kept": data_kept,
        "knowledge_had_evidences": knowledge_had_evidences,
        "knowledge_kept": knowledge_kept,
        "knowledge_dropped": knowledge_had_evidences and not knowledge_kept,
        "kept_citation_chunk_ids": kept_chunk_ids,
        "validation_passed": validation_passed,
        "schema_valid": schema_valid,
        "numbers_valid": numbers_valid,
        "citations_valid": citations_valid,
        "number_errors": number_errors,
        "invalid_citation_ids": invalid_citation_ids,
        "evidence_complete": evidence_complete,
        "drop_step": drop_step,
    }


def summarize_replay(records: Sequence[dict[str, Any]]) -> dict[str, Any]:
    by_split: dict[str, dict[str, int]] = {}
    for split_name in sorted({str(r.get("split") or "unknown") for r in records}):
        sub = [r for r in records if (r.get("split") or "unknown") == split_name]
        by_split[split_name] = {
            "total": len(sub),
            "evidence_complete": sum(bool(r.get("evidence_complete")) for r in sub),
            "knowledge_had_evidences": sum(
                bool(r.get("knowledge_had_evidences")) for r in sub
            ),
            "knowledge_kept": sum(bool(r.get("knowledge_kept")) for r in sub),
            "knowledge_dropped": sum(bool(r.get("knowledge_dropped")) for r in sub),
        }

    by_route: dict[str, dict[str, int]] = {}
    for route_name in sorted({str(r.get("route") or "none") for r in records}):
        sub = [r for r in records if (r.get("route") or "none") == route_name]
        by_route[route_name] = {
            "total": len(sub),
            "evidence_complete": sum(bool(r.get("evidence_complete")) for r in sub),
            "knowledge_dropped": sum(bool(r.get("knowledge_dropped")) for r in sub),
        }

    drop_counts = Counter(str(r.get("drop_step") or "unknown") for r in records)
    return {
        "total": len(records),
        "evidence_complete": sum(bool(r.get("evidence_complete")) for r in records),
        "knowledge_had_evidences": sum(
            bool(r.get("knowledge_had_evidences")) for r in records
        ),
        "knowledge_kept": sum(bool(r.get("knowledge_kept")) for r in records),
        "knowledge_dropped": sum(bool(r.get("knowledge_dropped")) for r in records),
        "by_split": by_split,
        "by_route": by_route,
        "drop_steps": dict(sorted(drop_counts.items())),
    }


def replay_tasks(
    db: Session,
    *,
    task_ids: Sequence[int] | None = None,
    since: datetime | None = None,
    limit: int | None = None,
    case_splits: dict[str, str] | None = None,
    enforce_readonly_tx: bool = True,
    citation_validator_factory: Callable[..., CitationValidator] | None = None,
    frozen_chunks_loader: Callable[..., set[int]] | None = None,
) -> dict[str, Any]:
    """Run deterministic read-only replay over selected tasks in AnalysisTask.id order."""
    if enforce_readonly_tx:
        db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))

    stmt = (
        select(AnalysisTask, Conversation.title)
        .outerjoin(Conversation, Conversation.id == AnalysisTask.conversation_id)
        .order_by(AnalysisTask.id.asc())
    )
    if task_ids:
        stmt = stmt.where(AnalysisTask.id.in_(sorted(set(task_ids))))
    if since is not None:
        stmt = stmt.where(AnalysisTask.created_at >= since)
    if limit is not None:
        stmt = stmt.limit(limit)

    rows = db.execute(stmt).all()
    records = []
    for task, title in rows:
        cid = parse_case_id_from_title(title)
        split = case_splits.get(cid) if (case_splits and cid) else None
        records.append(
            replay_task(
                db,
                task,
                case_id=cid,
                split=split,
                citation_validator_factory=citation_validator_factory,
                frozen_chunks_loader=frozen_chunks_loader,
            )
        )
    records.sort(key=lambda r: int(r["task_id"]))
    return {
        "inference_writer_replayed": False,
        "records": records,
        "summary": summarize_replay(records),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline read-only reviewer replay")
    parser.add_argument("--task-id", type=int, action="append", dest="task_ids")
    parser.add_argument("--since", type=str, default=None)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--cases", type=Path, default=None)
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args(argv)

    since_dt = datetime.fromisoformat(args.since) if args.since else None
    case_splits = load_case_splits(args.cases) if args.cases else None

    with SessionLocal() as db:
        result = replay_tasks(
            db,
            task_ids=args.task_ids,
            since=since_dt,
            limit=args.limit,
            case_splits=case_splits,
            enforce_readonly_tx=True,
        )

    rendered = json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered, encoding="utf-8", newline="\n")
    else:
        print(rendered, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
