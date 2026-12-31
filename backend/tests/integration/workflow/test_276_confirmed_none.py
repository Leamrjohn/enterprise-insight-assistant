"""Issue #276: what a task becomes when its documents are confirmed silent."""

import json

import app.modules.workflow.tasks as analysis_tasks
import pytest
from app.db.session import set_tenant_scope
from app.modules.evaluation.observation import observation_from_persisted_task
from app.modules.organizations.models import Company, CompanyMember
from app.modules.reviews.models import ReviewRequest
from app.modules.reviews.service import approve_review_request
from app.modules.workflow.lifecycle.coverage import TaskCoveragePoint
from app.modules.workflow.lifecycle.execution import claim_execution
from app.modules.workflow.models import AnalysisTask
from app.modules.workflow.orchestration.nodes.reviewer import reviewer_node
from app.modules.workflow.orchestration.nodes.smart_router import smart_router_node

NAMED = "在已检索的《2025年返利政策.md》中未找到能回答该问题的内容。"
SILENT = {
    "status": "insufficient_evidence",
    "answer": "资料未说明调薪幅度。",
    "evidences": [],
    "error_code": "knowledge_confirmed_none",
    "attempts": {"searched": {"statement": NAMED, "passages": []}},
}
# What the same answer was recorded as before.
UNSURE = {
    key: value for key, value in SILENT.items() if key not in ("error_code", "attempts")
} | {"error_code": "knowledge_no_supported_claim"}
FACTS = {
    "status": "ready",
    "evidence": [{"purpose": "查询销售额", "columns": ["销售额"], "rows": [[100]]}],
}
SHORT = {"status": "insufficient_evidence", "error_code": "insufficient_schema"}


def _save(db, user, name, knowledge, *, data=None, review_policy="auto", fallback=None):
    """A task whose results went through the real Reviewer, router and saving."""
    company = Company(name=name, review_policy=review_policy)
    db.add(company)
    db.flush()
    set_tenant_scope(db, company.id)
    task = AnalysisTask(
        user_id=user.id,
        company_id=company.id,
        question="调薪幅度是多少？",
        status="queued",
        stage="queued",
    )
    db.add(task)
    db.commit()
    execution = claim_execution(db, task_id=task.id, celery_task_id="c", worker_id="w")
    state = {
        "question": task.question,
        "user_id": user.id,
        "company_id": company.id,
        "plan": {
            "action": "analyze",
            "route": "hybrid" if data else "knowledge_only",
            "requested_output_mode": "report",
        },
        "data_result": {"status": "not_run"} if fallback else data,
        "data_fallback": fallback,
        "knowledge_result": knowledge,
        "semantic_review_enabled": False,
    }
    state.update(reviewer_node(state))
    state.update(smart_router_node(state))
    analysis_tasks._save_workflow_result(db, execution.task, execution, state)
    db.refresh(task)
    return task


def _coverage(db, source):
    row = db.query(TaskCoveragePoint).filter_by(source=source).one()
    return row.status, row.reason_code


def test_a_document_question_ends_as_a_confirmed_none(db_session, test_user) -> None:
    task = _save(db_session, test_user, "none-only", SILENT)
    assert task.status == "completed"
    assert task.answer_result == {
        "kind": "confirmed_none",
        "reason_code": "knowledge_confirmed_none",
    }
    assert task.result_summary == NAMED
    # Colleagues may read a report that cites nothing: no document name in it.
    assert "返利政策" not in json.dumps(task.result_data["report"], ensure_ascii=False)
    assert _coverage(db_session, "knowledge") == (
        "confirmed_none",
        "knowledge_confirmed_none",
    )


@pytest.mark.parametrize(
    ("data", "status", "kind"),
    [
        (FACTS, "completed", "partial_answer"),
        # The data fell short, so the question as a whole is not settled.
        (SHORT, "incomplete", "cannot_answer"),
    ],
)
def test_silent_documents_do_not_settle_a_mixed_question(
    db_session, test_user, data, status, kind
) -> None:
    task = _save(db_session, test_user, f"none-{kind}", SILENT, data=data)
    assert (task.status, task.answer_result["kind"]) == (status, kind)
    assert _coverage(db_session, "knowledge")[0] == "confirmed_none"


@pytest.mark.parametrize(
    ("fallback", "status", "kind"),
    [
        (None, "completed", "confirmed_none"),
        # B3b: the business data hit a dead end, so silent documents settle nothing.
        (
            {"from_error_code": "insufficient_schema"},
            "incomplete",
            "cannot_answer",
        ),
    ],
)
def test_an_approved_draft_keeps_the_confirmed_none(
    db_session, test_user, fallback, status, kind
) -> None:
    task = _save(
        db_session,
        test_user,
        f"none-strict-{kind}",
        SILENT,
        review_policy="strict",
        fallback=fallback,
    )
    assert task.status == "awaiting_review"
    draft = json.dumps(task.result_data["report_draft"], ensure_ascii=False)
    assert "返利政策" not in draft
    db_session.add(
        CompanyMember(
            company_id=task.company_id,
            user_id=test_user.id,
            role="admin",
            status="approved",
        )
    )
    db_session.flush()
    approve_review_request(
        db_session,
        request_id=db_session.query(ReviewRequest).filter_by(task_id=task.id).one().id,
        company_id=task.company_id,
        reviewer=test_user,
        note=None,
    )
    execution = claim_execution(
        db_session, task_id=task.id, celery_task_id="a", worker_id="w"
    )
    analysis_tasks._publish_approved_draft(db_session, execution.task, execution)
    db_session.refresh(task)
    assert (task.status, task.answer_result["kind"]) == (status, kind)


@pytest.mark.parametrize("data", [None, FACTS, SHORT])
def test_the_scoreboard_sees_the_same_result_as_before(
    db_session, test_user, data
) -> None:
    def seen(name, knowledge):
        task = _save(db_session, test_user, name, knowledge, data=data)
        observed = observation_from_persisted_task(
            db_session, case_id="none", task_id=task.id
        )
        assert "文档证据" in "\n".join(observed.actual_limitations)
        return observed.model_dump(
            exclude={
                # Wording and timing; the question bank only looks for the words above.
                "actual_answer_text",
                "actual_limitations",
                "duration_ms",
                "machine_execution_duration_ms",
            }
        )

    assert seen("score-new", SILENT) == seen("score-old", UNSURE)
