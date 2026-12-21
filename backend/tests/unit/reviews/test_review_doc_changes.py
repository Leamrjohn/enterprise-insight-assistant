"""antigravity #2002 must-fix 2: a document re-split or retired while a draft
waits neither leaks the draft to a reviewer who may not read it, nor locks out
the reviewers who may."""

import pytest
from app.db.session import set_tenant_scope
from app.modules.documents.chunks import DocumentChunk
from app.modules.documents.models import Documents
from app.modules.organizations.models import Company, CompanyMember
from app.modules.reviews.service import _validated_draft, reviewer_may_see
from app.modules.workflow.models import AnalysisTask, AnalysisTaskDocument
from sqlalchemy import func
from tests.unit.reviews.test_review_service import _completed_draft


@pytest.fixture
def waiting(db_session, test_user):
    def make(role: str, *, with_document_id: bool = True):
        company = Company(name=f"review-change-{role}-{with_document_id}")
        db_session.add(company)
        db_session.flush()
        db_session.add(
            CompanyMember(
                company_id=company.id,
                user_id=test_user.id,
                role=role,
                status="approved",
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
        draft = _completed_draft(chunk_id=chunk.id)
        if with_document_id:
            draft["document_citations"][0]["document_id"] = document.id
        task = AnalysisTask(
            user_id=test_user.id,
            company_id=company.id,
            question="q",
            status="awaiting_review",
            stage="awaiting_review",
            result_data={"report_draft": draft},
        )
        db_session.add(task)
        db_session.flush()
        db_session.add(AnalysisTaskDocument(task_id=task.id, document_id=document.id))
        db_session.flush()
        return task, document, chunk

    return make


@pytest.mark.parametrize(("role", "may_see"), [("admin", False), ("owner", True)])
def test_a_resplit_document_still_hides_the_draft_from_lower_roles(
    db_session, test_user, waiting, role, may_see
):
    task, _document, chunk = waiting(role)
    db_session.delete(chunk)  # re-splitting deletes the old chunk rows
    db_session.flush()
    assert reviewer_may_see(db_session, task=task, reviewer_id=test_user.id) is may_see


def test_an_unknown_document_shows_nothing(db_session, test_user, waiting):
    task, _document, chunk = waiting("owner", with_document_id=False)
    db_session.delete(chunk)
    db_session.flush()
    assert reviewer_may_see(db_session, task=task, reviewer_id=test_user.id) is False


@pytest.mark.parametrize(("role", "may_see"), [("admin", False), ("owner", True)])
def test_a_retired_document_keeps_the_draft_reviewable_but_not_approvable(
    db_session, test_user, waiting, role, may_see
):
    task, document, _chunk = waiting(role)
    document.retired_at = func.now()
    db_session.flush()
    assert reviewer_may_see(db_session, task=task, reviewer_id=test_user.id) is may_see
    with pytest.raises(ValueError, match="changed while the draft waited"):
        _validated_draft(db_session, task)


def test_a_document_retired_after_approval_is_not_published_from(db_session, waiting):
    from app.modules.workflow.tasks import _frozen_allowed_chunk_ids

    task, document, chunk = waiting("owner")
    assert chunk.id in _frozen_allowed_chunk_ids(db_session, task_id=task.id)
    document.retired_at = func.now()
    db_session.flush()
    assert chunk.id not in _frozen_allowed_chunk_ids(db_session, task_id=task.id)


def test_approval_saves_the_conversation_state_held_with_the_draft(
    db_session, test_user, waiting, monkeypatch
):
    # antigravity #2002: a held task skipped the state save and approval never
    # made it up, so the user's own constraints of that round were lost.
    import app.modules.workflow.tasks as analysis_tasks
    from app.modules.reviews.models import ReviewRequest
    from app.modules.reviews.service import approve_review_request
    from app.modules.workflow.delivery.outbox import create_analysis_task_event
    from app.modules.workflow.lifecycle.execution import claim_execution

    task, _document, _chunk = waiting("owner")
    state = {"constraints": {"region": {"op": "include", "value": "华东"}}}
    task.result_data = {**task.result_data, analysis_tasks.HELD_STATE_KEY: state}
    create_analysis_task_event(db_session, task_id=task.id).status = "worker_claimed"
    request = ReviewRequest(
        task_id=task.id, company_id=task.company_id, reason_code="review_policy_strict"
    )
    db_session.add(request)
    db_session.commit()
    approve_review_request(
        db_session,
        request_id=request.id,
        company_id=task.company_id,
        reviewer=test_user,
        note="ok",
    )
    saved = []
    monkeypatch.setattr(
        analysis_tasks, "_save_conversation_state", lambda _db, _r, s: saved.append(s)
    )
    execution = claim_execution(
        db_session, task_id=task.id, celery_task_id="held-state", worker_id="test"
    )
    analysis_tasks._publish_approved_draft(db_session, execution.task, execution)
    db_session.expire_all()
    assert saved == [state]
    stored = db_session.get(AnalysisTask, task.id)
    assert analysis_tasks.HELD_STATE_KEY not in stored.result_data
