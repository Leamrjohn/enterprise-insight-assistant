import app.modules.workflow.tasks as analysis_tasks
import pytest
from app.db.session import set_tenant_scope
from app.modules.documents.chunks import DocumentChunk
from app.modules.documents.models import Documents
from app.modules.identity.models import User
from app.modules.organizations.models import Company, CompanyMember
from app.modules.reporting.schemas import FinalAnalysisReport
from app.modules.reviews.models import ReviewRequest
from app.modules.reviews.service import approve_review_request, reject_review_request
from app.modules.workflow.delivery.outbox import create_analysis_task_event
from app.modules.workflow.delivery.outbox_models import AnalysisTaskOutboxEvent
from app.modules.workflow.lifecycle.execution import claim_execution
from app.modules.workflow.models import AnalysisTask, AnalysisTaskDocument
from app.modules.workflow.tasks import _publish_approved_draft
from sqlalchemy import text


def _completed_draft(*, chunk_id: int) -> dict:
    return {
        "executive_summary": "已确认销售下降，待审核可能原因。",
        "confirmed_facts": [
            {
                "fact_id": "fact-1",
                "statement": "销售额下降。",
                "data_evidence_ids": ["data-1"],
            }
        ],
        "hypotheses": [
            {
                "hypothesis_id": "hypothesis-1",
                "statement": "可能原因（未证实）：客户减少采购。",
                "related_fact_ids": ["fact-1"],
                "citation_chunk_ids": [chunk_id],
                "support_level": "low",
            }
        ],
        "recommendations": [
            {
                "recommendation_id": "recommendation-1",
                "priority": "medium",
                "action": "复核客户计划。",
                "rationale": "基于事实和待审假设。",
                "basis_fact_ids": ["fact-1"],
            }
        ],
        "data_evidence": [
            {
                "evidence_id": "data-1",
                "purpose": "月度销售比较",
                "columns": ["sales"],
                "rows": [[1]],
            }
        ],
        "document_citations": [{"chunk_id": chunk_id, "excerpt": "客户减少采购。"}],
        "limitations": [],
    }


def test_approval_requeues_then_new_execution_publishes_draft(
    db_session, test_user
) -> None:
    company = Company(name="review-company")
    db_session.add(company)
    db_session.flush()
    # The reviewer is an approved admin who may read the cited document.
    db_session.add(
        CompanyMember(
            company_id=company.id, user_id=test_user.id, role="admin", status="approved"
        )
    )
    set_tenant_scope(db_session, company.id)
    document = Documents(
        uploaded_by_user_id=test_user.id,
        company_id=company.id,
        name="review-source",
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
    task = AnalysisTask(
        user_id=test_user.id,
        company_id=company.id,
        question="华东销售为何下降",
        status="awaiting_review",
        stage="awaiting_review",
        result_data={
            "report_draft": _completed_draft(chunk_id=chunk.id),
            "answer": "待审核结论。",
        },
    )
    db_session.add(task)
    db_session.flush()
    db_session.add(AnalysisTaskDocument(task_id=task.id, document_id=document.id))
    initial_event = create_analysis_task_event(db_session, task_id=task.id)
    initial_event.status = "worker_claimed"
    request = ReviewRequest(
        task_id=task.id,
        company_id=company.id,
        reason_code="causal_hypothesis_requires_human_review",
    )
    db_session.add(request)
    db_session.commit()

    bundle = approve_review_request(
        db_session,
        request_id=request.id,
        company_id=company.id,
        reviewer=test_user,
        note="已核验后批准。",
    )

    assert bundle is not None
    assert bundle.outbox_event_id != initial_event.id
    published_event = db_session.get(AnalysisTaskOutboxEvent, bundle.outbox_event_id)
    assert published_event is not None
    assert published_event.status == "pending"
    assert bundle.task.status == "queued"
    assert bundle.task.result_data["review_publish_only"] is True
    execution = claim_execution(
        db_session, task_id=task.id, celery_task_id="review-publish", worker_id="test"
    )
    assert execution is not None
    _publish_approved_draft(db_session, execution.task, execution)

    db_session.expire_all()
    stored = db_session.get(AnalysisTask, task.id)
    assert stored is not None
    assert stored.status == "completed"
    assert stored.report == FinalAnalysisReport.model_validate(
        _completed_draft(chunk_id=chunk.id)
    ).model_dump(mode="json")
    assert "report_draft" not in stored.result_data
    assert stored.result_data["review"]["status"] == "approved"
    assert stored.result_data["publication"]["decision"] == "published"
    # Decision 42 step 1: approval writes the result the draft did not have.
    assert stored.result_data["answer_result"] == {
        "kind": "full_answer",
        "reason_code": "report_validated",
    }


def test_approved_draft_cannot_publish_outside_frozen_chunk_scope(
    db_session, test_user
) -> None:
    company = Company(name="review-company")
    db_session.add(company)
    db_session.flush()
    # The reviewer is an approved admin who may read the cited document.
    db_session.add(
        CompanyMember(
            company_id=company.id, user_id=test_user.id, role="admin", status="approved"
        )
    )
    set_tenant_scope(db_session, company.id)
    document_a = Documents(
        uploaded_by_user_id=test_user.id,
        company_id=company.id,
        name="review-source",
        source="test",
        status="completed",
    )
    document_b = Documents(
        uploaded_by_user_id=test_user.id,
        company_id=company.id,
        name="review-source",
        source="test",
        status="completed",
    )
    db_session.add(document_a)
    db_session.add(document_b)
    db_session.flush()
    chunk_a = DocumentChunk(
        document_id=document_a.id,
        company_id=company.id,
        chunk_index=0,
        content="客户减少采购。",
        token_count=3,
    )
    chunk_b = DocumentChunk(
        document_id=document_b.id,
        company_id=company.id,
        chunk_index=0,
        content="客户减少采购。",
        token_count=3,
    )
    db_session.add(chunk_a)
    db_session.add(chunk_b)
    db_session.flush()
    task = AnalysisTask(
        user_id=test_user.id,
        company_id=company.id,
        question="华东销售为何下降",
        status="awaiting_review",
        stage="awaiting_review",
        result_data={
            "report_draft": _completed_draft(chunk_id=chunk_b.id),
            "answer": "待审核结论。",
        },
    )
    db_session.add(task)
    db_session.flush()
    db_session.add(AnalysisTaskDocument(task_id=task.id, document_id=document_a.id))
    request = ReviewRequest(
        task_id=task.id,
        company_id=company.id,
        reason_code="causal_hypothesis_requires_human_review",
    )
    db_session.add(request)
    db_session.commit()

    # W0-2b: refused at approval, not after it (the publish-time check stays).
    with pytest.raises(ValueError, match="documents changed"):
        approve_review_request(
            db_session,
            request_id=request.id,
            company_id=company.id,
            reviewer=test_user,
            note="已核验后批准。",
        )
    db_session.rollback()
    db_session.expire_all()
    stored = db_session.get(AnalysisTask, task.id)
    assert stored.status == "awaiting_review"
    assert stored.report is None
    assert "report_draft" in stored.result_data


def test_rejection_keeps_draft_unpublished_with_explicit_publication_state(
    db_session, test_user
) -> None:
    company = Company(name="review-rejection-company")
    db_session.add(company)
    db_session.flush()
    set_tenant_scope(db_session, company.id)
    task = AnalysisTask(
        user_id=test_user.id,
        company_id=company.id,
        question="华东销售为何下降",
        status="awaiting_review",
        stage="awaiting_review",
        result_data={"report_draft": {}, "answer": "待审核结论。"},
    )
    db_session.add(task)
    db_session.flush()
    request = ReviewRequest(
        task_id=task.id,
        company_id=company.id,
        reason_code="causal_hypothesis_requires_human_review",
    )
    db_session.add(request)
    db_session.commit()

    rejected = reject_review_request(
        db_session,
        request_id=request.id,
        company_id=company.id,
        reviewer=test_user,
        note="证据不足。",
    )

    assert rejected is not None
    assert rejected.status == "incomplete"
    assert rejected.completed_at is not None
    assert rejected.report is None
    assert rejected.result_data["publication"] == {
        "decision": "not_published",
        "report_location": "report_draft",
        "reason_code": "human_review_rejected",
    }
    # Decision 42 step 1: the rejection writes the final answer result itself.
    assert rejected.result_data["answer_result"] == {
        "kind": "cannot_answer",
        "reason_code": "human_review_rejected",
    }


def test_reject_refuses_a_task_of_another_company(db_session, test_user) -> None:
    company = Company(name="review-reject-own")
    other = Company(name="review-reject-other")
    db_session.add_all([company, other])
    db_session.flush()
    set_tenant_scope(db_session, other.id)
    task = AnalysisTask(
        user_id=test_user.id,
        company_id=other.id,
        question="华东销售为何下降",
        status="awaiting_review",
        stage="awaiting_review",
        result_data={"report_draft": {}},
    )
    db_session.add(task)
    db_session.flush()
    set_tenant_scope(db_session, company.id)
    request = ReviewRequest(
        task_id=task.id, company_id=company.id, reason_code="review_policy_strict"
    )
    db_session.add(request)
    db_session.commit()

    with pytest.raises(ValueError):
        reject_review_request(
            db_session,
            request_id=request.id,
            company_id=company.id,
            reviewer=test_user,
            note=None,
        )


def _claimed_publication(db_session, test_user, name: str):
    """An approved draft whose publishing execution is claimed, with its message."""
    company = Company(name=name)
    db_session.add(company)
    db_session.flush()
    set_tenant_scope(db_session, company.id)
    draft = {
        **_completed_draft(chunk_id=1),
        "hypotheses": [],
        "recommendations": [],
        "document_citations": [],
    }
    task = AnalysisTask(
        user_id=test_user.id,
        company_id=company.id,
        question="华东销售额是多少",
        status="queued",
        stage="queued",
        result_data={
            "report_draft": draft,
            "answer": "结论。",
            "review_publish_only": True,
        },
    )
    db_session.add(task)
    db_session.commit()
    execution = claim_execution(
        db_session, task_id=task.id, celery_task_id=name, worker_id="test"
    )
    assert execution is not None
    return task, execution


def test_a_failed_message_write_leaves_the_task_unpublished(
    db_session, test_user, monkeypatch
) -> None:
    task, execution = _claimed_publication(db_session, test_user, "atomic-message")

    def broken(*_args, **_kwargs):
        raise RuntimeError("message write failed")

    monkeypatch.setattr(analysis_tasks, "_sync_assistant_message", broken)
    with pytest.raises(RuntimeError):
        _publish_approved_draft(db_session, execution.task, execution)
    db_session.rollback()
    db_session.expire_all()

    stored = db_session.get(AnalysisTask, task.id)
    assert stored.status == "running"
    assert "report_draft" in stored.result_data


def test_a_failed_memory_write_does_not_stop_publication(
    db_session, test_user, monkeypatch
) -> None:
    task, execution = _claimed_publication(db_session, test_user, "atomic-memory")

    def broken(db, **_kwargs):
        db.execute(text("SELECT 1 FROM no_such_table"))

    monkeypatch.setattr(analysis_tasks, "persist_report_memory", broken)
    _publish_approved_draft(db_session, execution.task, execution)
    db_session.rollback()
    db_session.expire_all()

    stored = db_session.get(AnalysisTask, task.id)
    assert stored.status == "completed"
    assert stored.report is not None


@pytest.mark.parametrize(("role", "may_see"), [("admin", False), ("owner", True)])
def test_a_reviewer_must_be_able_to_read_every_cited_document(
    db_session, test_user, role, may_see
) -> None:
    from app.modules.reviews.service import reviewer_may_see

    company = Company(name=f"review-visibility-{role}")
    db_session.add(company)
    db_session.flush()
    db_session.add(
        CompanyMember(
            company_id=company.id, user_id=test_user.id, role=role, status="approved"
        )
    )
    set_tenant_scope(db_session, company.id)
    document = Documents(
        uploaded_by_user_id=test_user.id,
        company_id=company.id,
        name="owners-only",
        source="test",
        status="completed",
        min_view_role="owner",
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
    asker = User(name="asker", api_key=f"review-asker-{role}")
    db_session.add(asker)
    db_session.flush()
    task = AnalysisTask(
        user_id=asker.id,  # someone else asked
        company_id=company.id,
        question="q",
        status="awaiting_review",
        stage="awaiting_review",
        result_data={"report_draft": _completed_draft(chunk_id=chunk.id)},
    )
    db_session.add(task)
    db_session.flush()
    assert reviewer_may_see(db_session, task=task, reviewer_id=test_user.id) is may_see


@pytest.mark.parametrize(("asker", "may_see"), [(True, True), (False, False)])
def test_only_the_asker_may_review_a_draft_built_on_private_attachments(
    monkeypatch, asker, may_see
) -> None:
    from types import SimpleNamespace

    from app.modules.reviews import service

    monkeypatch.setattr(service, "_has_input_artifacts", lambda *_a: True)
    monkeypatch.setattr(service, "readable_tasks", lambda *_a, **_k: {1})
    task = SimpleNamespace(id=1, user_id=7, company_id=3, result_data={})
    reviewer_id = 7 if asker else 8
    assert service.reviewer_may_see(None, task=task, reviewer_id=reviewer_id) is may_see
