"""Issue #293: approving a held draft does not turn a partial answer into a full one."""

import app.modules.workflow.tasks as analysis_tasks
import pytest
from app.db.session import set_tenant_scope
from app.modules.conversations.service import task_can_retry
from app.modules.memory.models import AnalysisMemory
from app.modules.organizations.models import Company, CompanyMember
from app.modules.reviews.models import ReviewRequest
from app.modules.reviews.service import approve_review_request
from app.modules.workflow.lifecycle.execution import claim_execution
from app.modules.workflow.models import AnalysisTask
from tests.integration.workflow.test_w04_stop_keeps_result import REPORT
from tests.integration.workflow.test_w12_coverage_rows import DATA


def _claim(db, task):
    execution = claim_execution(db, task_id=task.id, celery_task_id="c", worker_id="w")
    assert execution is not None
    return execution


def _finished(db, user, name, *, policy, reason, review_status, **state_changes):
    """The same complete report, saved under a review policy; approved if held."""
    company = Company(name=name, review_policy=policy)
    db.add(company)
    db.flush()
    set_tenant_scope(db, company.id)
    task = AnalysisTask(
        user_id=user.id,
        company_id=company.id,
        question="销售额",
        status="queued",
        stage="queued",
    )
    member = CompanyMember(
        company_id=company.id, user_id=user.id, role="admin", status="approved"
    )
    db.add_all([task, member])
    db.commit()
    execution = _claim(db, task)
    state = {
        "plan": {
            "action": "analyze",
            "route": "data_only",
            "requested_output_mode": "report",
        },
        "final_answer": "销售额为 100。",
        "data_result": DATA,
        "terminal_result": {"outcome": "completed", "reason": reason},
        "review_result": {"review_status": review_status, "report": dict(REPORT)},
        **state_changes,
    }
    analysis_tasks._save_workflow_result(db, execution.task, execution, state)
    db.refresh(task)
    if policy == "strict":
        assert task.status == "awaiting_review"
        assert task.answer_result is None
        request = db.query(ReviewRequest).filter_by(task_id=task.id).one()
        approve_review_request(
            db,
            request_id=request.id,
            company_id=company.id,
            reviewer=user,
            note=None,
        )
        execution = _claim(db, task)
        analysis_tasks._publish_approved_draft(db, execution.task, execution)
        db.refresh(task)
    remembered = db.query(AnalysisMemory).filter_by(company_id=company.id).count() == 1
    return task, remembered


@pytest.mark.parametrize("policy", ["off", "strict"])
@pytest.mark.parametrize(
    ("reason", "review_status", "answer", "decision"),
    [
        (
            "model_budget_exhausted",
            "completed",
            ("partial_answer", "model_budget_exhausted"),
            "published_partial",
        ),
        (
            "task_deadline_exceeded",
            "completed",
            ("partial_answer", "task_deadline_exceeded"),
            "published_partial",
        ),
        (None, "partial", ("partial_answer", "report_partial"), "published_partial"),
        (None, "completed", ("full_answer", "report_validated"), "published"),
    ],
    ids=["budget", "deadline", "review_partial", "full"],
)
def test_approval_records_the_answer_it_would_have_had_without_review(
    db_session, test_user, policy, reason, review_status, answer, decision
) -> None:
    task, remembered = _finished(
        db_session,
        test_user,
        "293",
        policy=policy,
        reason=reason,
        review_status=review_status,
    )
    assert task.status == "completed"
    # #385: cut short may be retried, approved or not.
    assert task_can_retry(task) is (reason is not None)
    assert task.answer_result == {"kind": answer[0], "reason_code": answer[1]}
    assert task.result_data["publication"]["decision"] == decision
    # A complete report cut short is not a settled conclusion to remember.
    assert remembered is (answer[0] == "full_answer")
    if policy == "strict":  # the record still says a person approved it
        assert task.result_data["publication"]["reason_code"] == "human_review_approved"


def test_data_that_changed_while_the_draft_waited_is_named_in_the_report(
    db_session, test_user, monkeypatch
) -> None:
    """#317: saved, held, approved and published for real; only the reading is faked."""
    then = {"sales_orders": {"latest": "2025-12-26", "rows": 10}}
    since = {"sales_orders": {"latest": "2025-12-26", "rows": 11}}
    readings = iter([then, since])  # when the draft is held, when it is published
    monkeypatch.setattr(analysis_tasks, "measure", lambda _tools: next(readings))
    sold = {**DATA["evidence"][0], "sql": "SELECT SUM(total_amount) FROM sales_orders"}

    task, _ = _finished(
        db_session,
        test_user,
        "317",
        policy="strict",
        reason=None,
        review_status="completed",
        data_result={**DATA, "evidence": [sold]},
        data_watermark={"attempt_id": 0, "tables": then},  # no real attempt has id 0
    )

    assert [item["code"] for item in task.result_data["report"]["limitations"]] == [
        "data_as_of",
        "data_changed",
    ]
    assert task.answer_result["kind"] == "full_answer"  # a note, not a gap
    assert analysis_tasks.HELD_WATERMARK_KEY not in task.result_data
