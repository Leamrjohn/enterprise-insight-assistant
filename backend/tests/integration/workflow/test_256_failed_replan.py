"""Issue #256 at the worker: the reviewed answer is published when the new plan
cannot be made, through the same checks as any other result.

Real worker, checkpoints, Reviewer, router, Planner budget and citation checks;
the first round's sources are given and no model is reached.
"""

import app.modules.workflow.tasks as analysis_tasks
import pytest
from app.modules.analysis.planner import planning
from app.modules.conversations.service import task_can_retry
from app.modules.documents.chunks import DocumentChunk
from app.modules.documents.models import Documents
from app.modules.identity.models import User
from app.modules.organizations.models import Company, CompanyMember
from app.modules.workflow.models import AnalysisTask, AnalysisTaskDocument
from app.modules.workflow.tasks import process_analysis_task
from tests.integration.workflow.test_round2_race_repro import (  # noqa: F401
    _session,
    rows,
)
from tests.unit.workflow.test_256_failed_replan import (
    first_round,
    question_at_the_limit,
)


@pytest.fixture
def worker(rows, monkeypatch):  # noqa: F811
    """Run the task from the end of its first round's searches."""
    user_id, company_id, task_id = rows
    with _session(company_id) as db:
        db.add(
            CompanyMember(
                company_id=company_id, user_id=user_id, role="owner", status="approved"
            )
        )
        document = Documents(
            uploaded_by_user_id=user_id,
            company_id=company_id,
            name="访谈纪要",
            source="test",
            status="completed",
        )
        db.add(document)
        db.flush()
        chunk = DocumentChunk(
            document_id=document.id,
            company_id=company_id,
            chunk_index=0,
            content="客户减少采购。",
            token_count=3,
        )
        db.add(chunk)
        db.add(AnalysisTaskDocument(task_id=task_id, document_id=document.id))
        task = db.get(AnalysisTask, task_id)
        task.question = question_at_the_limit()
        # Enough for the router to order a whole new round.
        task.model_budget_snapshot = {
            "max_calls": 30,
            "max_calls_per_node": 10,
            "max_repairs": 2,
            "max_total_tokens": 100_000,
            "max_cost": "1",
            "semantic_review_max_calls": 4,
        }
        db.commit()
        document_id, chunk_id = document.id, chunk.id
    monkeypatch.setattr(planning, "get_model_gateway", lambda: None)
    real = analysis_tasks.run_analysis

    def run(review_policy="off", **answer):
        state = first_round(chunk_id, document_id, **answer)

        def from_the_reviewer(*args, resume_next_node, resume_state, **kwargs):
            return real(
                *args,
                resume_next_node="reviewer_node",
                resume_state=state,
                semantic_review_enabled=False,
                **kwargs,
            )

        monkeypatch.setattr(analysis_tasks, "run_analysis", from_the_reviewer)
        with _session(company_id) as db:
            db.get(Company, company_id).review_policy = review_policy
            db.get(User, user_id).default_output_mode = "report"
            db.commit()
        process_analysis_task.run(task_id=task_id)
        with _session(company_id) as db:
            task = db.get(AnalysisTask, task_id)
            db.expunge(task)
            return task

    yield run
    with _session(company_id) as db:
        db.query(AnalysisTaskDocument).filter_by(task_id=task_id).delete()
        db.query(DocumentChunk).filter_by(document_id=document_id).delete()
        db.query(Documents).filter_by(id=document_id).delete()
        db.query(CompanyMember).filter_by(company_id=company_id).delete()
        db.commit()


def test_the_reviewed_answer_is_published_as_a_partial_one(worker):
    task = worker()
    assert task.status == "completed"
    assert task.result_data["answer_result"] == {
        "kind": "partial_answer",
        "reason_code": "planning_too_long",
    }
    assert task.result_data["report"]["document_findings"]
    assert "客户减少采购" in task.result_summary
    assert not task_can_retry(task)  # the same question would not fit again


def test_a_strict_company_still_reviews_it(worker):
    task = worker(review_policy="strict")
    assert task.status == "awaiting_review"
    assert "report" not in task.result_data
    assert task.result_data["report_draft"]["document_findings"]


def test_an_answer_with_a_number_no_document_holds_is_not_published(worker):
    task = worker(answer="客户采购减少了 37%。")
    assert task.status == "failed"
    assert not task.result_data["report"]
    assert "37" not in task.result_summary
