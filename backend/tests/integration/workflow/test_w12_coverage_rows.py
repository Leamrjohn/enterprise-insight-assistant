"""W1-2a: coverage rows are saved with the result and stay in their company."""

import app.modules.workflow.tasks as analysis_tasks
import pytest
from app.db.session import set_tenant_scope
from app.modules.organizations.models import Company, CompanyMember
from app.modules.reviews.models import ReviewRequest
from app.modules.reviews.service import approve_review_request, reject_review_request
from app.modules.workflow.lifecycle.coverage import TaskCoveragePoint
from app.modules.workflow.lifecycle.execution import claim_execution
from app.modules.workflow.models import AnalysisTask
from app.modules.workflow.orchestration.node_outcome import NodeOutcome
from app.modules.workflow.orchestration.nodes.reviewer import reviewer_node
from app.modules.workflow.orchestration.nodes.smart_router import smart_router_node
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, OperationalError

DATA = {
    "status": "ready",
    "evidence": [{"purpose": "查询销售额", "columns": ["销售额"], "rows": [[100]]}],
}
DOWN = {"status": "failed", "error_code": "knowledge_invalid_output"}


def _save(
    db,
    user,
    name,
    *,
    review_policy="auto",
    route="hybrid",
    knowledge=DOWN,
    points=None,
):
    """A task whose evidence went through the real Reviewer and router."""
    company = Company(name=name, review_policy=review_policy)
    db.add(company)
    db.flush()
    set_tenant_scope(db, company.id)
    task = AnalysisTask(
        user_id=user.id,
        company_id=company.id,
        question="销售额和原因",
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
            "route": route,
            "requested_output_mode": "report",
        },
        "data_result": DATA,
        "knowledge_result": knowledge,
        "semantic_review_enabled": False,
        "points": points,
    }
    if knowledge:  # what the Knowledge node writes beside its result
        state["knowledge_outcome"] = NodeOutcome(
            status="failed", output={}, error_code=knowledge["error_code"]
        ).model_dump()
    state.update(reviewer_node(state))
    state.update(smart_router_node(state))
    analysis_tasks._save_workflow_result(db, execution.task, execution, state)
    db.refresh(task)
    return task


def _rows(db):
    # No company or task predicate on purpose: RLS is the backstop.
    rows = db.query(TaskCoveragePoint).order_by(TaskCoveragePoint.source).all()
    return [(r.task_id, r.source, r.status, r.reason_code) for r in rows]


def test_a_gap_is_recorded_and_the_answer_is_not_full(db_session, test_user) -> None:
    task = _save(db_session, test_user, "coverage-gap")
    assert _rows(db_session) == [
        (task.id, "data", "evidence", None),
        (task.id, "knowledge", "unavailable", "knowledge_invalid_output"),
    ]
    assert (task.status, task.answer_result["kind"]) == ("completed", "partial_answer")


def test_a_fully_covered_question_is_a_full_answer(db_session, test_user) -> None:
    task = _save(
        db_session, test_user, "coverage-full", route="data_only", knowledge=None
    )
    assert _rows(db_session) == [(task.id, "data", "evidence", None)]
    assert task.answer_result["kind"] == "full_answer"


def test_a_split_question_has_rows_for_each_point(db_session, test_user) -> None:
    points = [
        # The model may name a source twice; the row's key allows it once.
        {"point": "8月销售额", "sources": ["data", "data"]},
        {"point": "8月销售下降的原因", "sources": ["data", "knowledge"]},
    ]
    task = _save(db_session, test_user, "coverage-points", points=points)
    rows = db_session.query(TaskCoveragePoint).order_by(
        TaskCoveragePoint.position, TaskCoveragePoint.source
    )
    assert [
        (r.task_id, r.position, r.point, r.source, r.status, r.reason_code)
        for r in rows
    ] == [
        (task.id, 1, "8月销售额", "data", "evidence", "point_not_checked"),
        (task.id, 2, "8月销售下降的原因", "data", "evidence", "point_not_checked"),
        (
            *(task.id, 2, "8月销售下降的原因", "knowledge"),
            *("unavailable", "knowledge_invalid_output"),
        ),
    ]


def _review(db, user, task, decide):
    db.add(
        CompanyMember(
            company_id=task.company_id, user_id=user.id, role="admin", status="approved"
        )
    )
    db.flush()
    request = db.query(ReviewRequest).filter_by(task_id=task.id).one()
    decide(
        db,
        request_id=request.id,
        company_id=task.company_id,
        reviewer=user,
        note=None,
    )
    db.refresh(task)


def test_an_approved_draft_does_not_write_its_rows_again(
    db_session, test_user, caplog, monkeypatch
) -> None:
    task = _save(db_session, test_user, "coverage-approved", review_policy="strict")
    before = _rows(db_session)
    assert len(before) == 2
    _review(db_session, test_user, task, approve_review_request)
    execution = claim_execution(
        db_session, task_id=task.id, celery_task_id="p", worker_id="w"
    )
    # The migrations' logging setup disabled it, and caplog would see nothing.
    monkeypatch.setattr(analysis_tasks.logger, "disabled", False)
    analysis_tasks._publish_approved_draft(db_session, execution.task, execution)
    db_session.refresh(task)
    assert task.status == "completed"
    assert _rows(db_session) == before
    # A second write would only be logged: its key is taken.
    assert "without its coverage" not in caplog.text


def test_a_rejected_draft_keeps_what_was_found(db_session, test_user) -> None:
    task = _save(db_session, test_user, "coverage-rejected", review_policy="strict")
    assert task.status == "awaiting_review"
    before = _rows(db_session)
    assert [row[2] for row in before] == ["evidence", "unavailable"]
    _review(db_session, test_user, task, reject_review_request)
    # The rows say what was found; what the user got is answer_result's to say.
    assert _rows(db_session) == before
    assert task.answer_result["kind"] == "cannot_answer"


def test_each_company_reads_and_writes_only_its_own_rows(db_session, test_user) -> None:
    first = _save(db_session, test_user, "coverage-rls-first")
    second = _save(db_session, test_user, "coverage-rls-second")
    assert {row[0] for row in _rows(db_session)} == {second.id}

    with (
        pytest.raises(DBAPIError, match="row-level security"),
        db_session.begin_nested(),
    ):
        db_session.add(
            TaskCoveragePoint(
                task_id=first.id,
                position=1,
                source="data",
                company_id=first.company_id,
                point="x",
                status="evidence",
            )
        )
    set_tenant_scope(db_session, first.company_id)
    assert {row[0] for row in _rows(db_session)} == {first.id}


def test_rows_go_with_their_task(db_session, test_user) -> None:
    task = _save(db_session, test_user, "coverage-cascade")
    db_session.delete(task)
    db_session.flush()
    assert _rows(db_session) == []


def test_rows_that_cannot_be_saved_do_not_undo_the_answer(
    db_session, test_user, monkeypatch
) -> None:
    def broken(**_kwargs):
        db_session.execute(text("SELECT 1 FROM no_such_table"))

    monkeypatch.setattr(analysis_tasks, "coverage_by_point", broken)
    task = _save(db_session, test_user, "coverage-broken")
    assert task.status == "completed"
    assert task.report is not None
    assert _rows(db_session) == []


def test_a_lost_connection_is_left_to_the_task_retry(
    db_session, test_user, monkeypatch
) -> None:
    def lost(**_kwargs):
        raise OperationalError("INSERT", {}, Exception("server closed"))

    monkeypatch.setattr(analysis_tasks, "coverage_by_point", lost)
    with pytest.raises(OperationalError):
        _save(db_session, test_user, "coverage-lost")
