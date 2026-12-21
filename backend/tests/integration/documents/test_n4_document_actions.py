"""N-4 step 2a (user #2060, review #2081): retire / restore from the documents
page propose the usual approved writes; retired documents are listed only for
owners and admins."""

from datetime import UTC, date, datetime

import pytest
from app.db.session import set_tenant_scope
from app.modules.documents import api as document_api
from app.modules.documents.models import Documents
from app.modules.organizations.models import Company, CompanyMember
from fastapi.testclient import TestClient


@pytest.fixture(autouse=True)
def company(db_session, test_user):
    company = Company(name="n4-actions-company")
    db_session.add(company)
    db_session.flush()
    member = CompanyMember(
        company_id=company.id, user_id=test_user.id, role="analyst", status="approved"
    )
    db_session.add(member)
    db_session.flush()
    set_tenant_scope(db_session, company.id)
    return company, member


@pytest.fixture(autouse=True)
def stub_document_dispatch(monkeypatch):
    monkeypatch.setattr(document_api.process_document_task, "delay", lambda **_: None)


def _document(db_session, company, test_user, *, retired=False, role="any", **extra):
    document = Documents(
        uploaded_by_user_id=test_user.id,
        company_id=company.id,
        name="差旅制度",
        content="差旅标准",
        source="test",
        status="completed",
        min_view_role=role,
        retired_at=datetime.now(UTC) if retired else None,
        **extra,
    )
    db_session.add(document)
    db_session.flush()
    return document


def _as(member, db_session, role):
    member.role = role
    db_session.flush()


def test_an_analyst_proposes_retiring_their_own_document_once_per_round(
    client: TestClient, db_session, test_user, company
):
    company_row, member = company
    document = _document(db_session, company_row, test_user)
    url = f"/documents/{document.id}/retire"

    first = client.post(url, json={"reason": "制度已废止"})
    again = client.post(url, json={"reason": "制度已废止"})
    assert first.status_code == again.status_code == 202
    assert first.json()["status"] == "pending_approval"
    assert first.json()["tool_name"] == "doc_retire"
    assert again.json()["id"] == first.json()["id"]  # a double click: one proposal

    _as(member, db_session, "admin")
    rejected = client.post(f"/write-operations/{first.json()['id']}/reject", json={})
    assert rejected.json()["status"] == "rejected"

    # Review #2081: the same arguments after a finished round make a new one.
    second = client.post(url, json={"reason": "制度已废止"})
    assert second.status_code == 202
    assert second.json()["id"] != first.json()["id"]
    assert second.json()["status"] == "pending_approval"


def test_only_owners_and_admins_list_retired_documents(
    client: TestClient, db_session, test_user, company
):
    company_row, member = company
    retired = _document(db_session, company_row, test_user, retired=True)

    assert client.get("/documents?retired=true").status_code == 403
    _as(member, db_session, "admin")
    listed = client.get("/documents?retired=true")
    assert listed.status_code == 200
    assert [d["id"] for d in listed.json()] == [retired.id]
    assert retired.id not in [d["id"] for d in client.get("/documents").json()]


def test_restoring_needs_an_owner_or_admin_and_a_visible_live_version(
    client: TestClient, db_session, test_user, company
):
    company_row, member = company
    retired = _document(db_session, company_row, test_user, retired=True)
    owner_only = _document(
        db_session, company_row, test_user, retired=True, role="owner"
    )
    newer = _document(db_session, company_row, test_user)
    replaced = _document(
        db_session,
        company_row,
        test_user,
        retired=True,
        superseded_by_document_id=newer.id,
        effective_to=date(2025, 12, 31),
    )

    def restore(document):
        return client.post(
            f"/documents/{document.id}/restore", json={"reason": "误下线"}
        )

    assert restore(retired).status_code == 403  # analyst
    _as(member, db_session, "admin")
    accepted = restore(retired)
    assert accepted.status_code == 202
    assert accepted.json()["tool_name"] == "doc_restore"
    assert restore(owner_only).status_code == 404  # above the admin's role
    assert restore(replaced).status_code == 409
    assert restore(newer).status_code == 404  # not retired


def test_deleting_a_cited_document_says_it_can_only_be_retired(
    client: TestClient, db_session, test_user, company
):
    from app.modules.workflow.models import AnalysisTask, AnalysisTaskDocument

    company_row, _member = company
    document = _document(db_session, company_row, test_user)
    task = AnalysisTask(
        user_id=test_user.id,
        company_id=company_row.id,
        question="引用过这份资料的旧任务",
        status="completed",
        stage="completed",
    )
    db_session.add(task)
    db_session.flush()
    db_session.add(AnalysisTaskDocument(task_id=task.id, document_id=document.id))
    db_session.flush()

    response = client.delete(f"/documents/{document.id}")

    assert response.status_code == 409
    assert "只能停用" in response.json()["message"]


def test_a_pending_proposal_of_someone_else_is_never_returned(
    client: TestClient, db_session, test_user, company
):
    # Review #2089: an analyst must not get back (and read) an admin's proposal.
    from app.modules.identity.models import User
    from app.modules.runtime.tools.registry import default_registry
    from app.modules.runtime.writes import service

    company_row, _member = company
    document = _document(db_session, company_row, test_user)
    admin = User(name="n4-admin", api_key="n4-admin-key")
    db_session.add(admin)
    db_session.flush()
    db_session.add(
        CompanyMember(
            company_id=company_row.id, user_id=admin.id, role="admin", status="approved"
        )
    )
    db_session.flush()
    theirs = service.propose(
        db_session,
        company_id=company_row.id,
        task_id=None,
        actor_id=admin.id,
        definition=default_registry().get("doc_retire"),
        arguments={"document_id": document.id, "reason": "内部原因"},
        key_extra=f"page:{admin.id}:after:0",
    )

    mine = client.post(f"/documents/{document.id}/retire", json={"reason": "内部原因"})

    assert mine.status_code == 202
    assert mine.json()["id"] != theirs.id
    assert client.get(f"/write-operations/{mine.json()['id']}").status_code == 200
