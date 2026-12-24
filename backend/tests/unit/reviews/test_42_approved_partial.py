"""Decision 42 step 1 (codex #2185): approving a partial draft records a partial
answer, while the publication record still says a reviewer approved it."""

import pytest
from app.db.session import set_tenant_scope
from app.modules.documents.chunks import DocumentChunk
from app.modules.documents.models import Documents
from app.modules.organizations.models import Company, CompanyMember
from app.modules.reviews.models import ReviewRequest
from app.modules.reviews.service import approve_review_request
from app.modules.workflow.lifecycle.execution import claim_execution
from app.modules.workflow.models import AnalysisTask, AnalysisTaskDocument
from app.modules.workflow.tasks import _publish_approved_draft
from tests.unit.reviews.test_review_service import _completed_draft

_NOTHING = {
    "confirmed_facts": [],
    "hypotheses": [],
    "recommendations": [],
    "data_evidence": [],
    "document_citations": [],
}


@pytest.mark.parametrize(
    ("content", "status", "answer"),
    [
        ({}, "completed", ("partial_answer", "report_partial")),
        # Codex #2241: approving a report without an answer does not make it one.
        (
            _NOTHING,
            "incomplete",
            ("cannot_answer", "insufficient_evidence_empty_report"),
        ),
    ],
)
def test_an_approved_partial_draft_is_a_partial_answer(
    db_session, test_user, content, status, answer
) -> None:
    company = Company(name="review-partial-company")
    db_session.add(company)
    db_session.flush()
    db_session.add(
        CompanyMember(
            company_id=company.id, user_id=test_user.id, role="admin", status="approved"
        )
    )
    set_tenant_scope(db_session, company.id)
    document = Documents(
        uploaded_by_user_id=test_user.id,
        company_id=company.id,
        name="review-partial-source",
        source="test",
        status="completed",
    )
    db_session.add(document)
    db_session.flush()
    chunk = DocumentChunk(
        document_id=document.id,
        company_id=company.id,
        chunk_index=0,
        content="客户减少采购。",
        token_count=3,
    )
    db_session.add(chunk)
    db_session.flush()
    draft = {
        **_completed_draft(chunk_id=chunk.id),
        **content,
        # Held before 1.3: it still carries its status.
        "schema_version": "1.2",
        "status": "partial",
        "limitations": [
            {
                "code": "data_unavailable",
                "message": "部分数据缺失。",
                "next_step": "补充。",
            }
        ],
    }
    task = AnalysisTask(
        user_id=test_user.id,
        company_id=company.id,
        question="华东销售为何下降",
        status="awaiting_review",
        stage="awaiting_review",
        result_data={
            "report_draft": draft,
            "answer": "待审核结论。",
            "answer_result": None,
        },
    )
    db_session.add(task)
    db_session.flush()
    db_session.add(AnalysisTaskDocument(task_id=task.id, document_id=document.id))
    request = ReviewRequest(
        task_id=task.id,
        company_id=company.id,
        reason_code="causal_hypothesis_requires_human_review",
    )
    db_session.add(request)
    db_session.commit()

    approve_review_request(
        db_session,
        request_id=request.id,
        company_id=company.id,
        reviewer=test_user,
        note="批准部分结论。",
    )
    execution = claim_execution(
        db_session, task_id=task.id, celery_task_id="review-partial", worker_id="test"
    )
    assert execution is not None
    _publish_approved_draft(db_session, execution.task, execution)

    db_session.expire_all()
    stored = db_session.get(AnalysisTask, task.id)
    assert stored is not None
    assert stored.status == status  # 2a-2: answer_result says partial
    assert stored.result_data["publication"] == {
        "decision": "published_partial",
        "report_location": "report",
        "reason_code": "human_review_approved",
    }
    assert stored.result_data["answer_result"] == {
        "kind": answer[0],
        "reason_code": answer[1],
    }
