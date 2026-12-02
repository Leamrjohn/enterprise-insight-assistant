"""Audit 4: one document-visibility rule for every path that reads documents."""

from datetime import UTC, datetime

from app.db.session import set_tenant_scope
from app.modules.documents.models import Documents
from app.modules.documents.repository import visible_document_ids
from app.modules.identity.models import User
from app.modules.organizations.models import Company, CompanyMember


def _document(db, company, user, *, role="any", retired=False) -> Documents:
    document = Documents(
        uploaded_by_user_id=user.id,
        company_id=company.id,
        name="制度.txt",
        source="test",
        content="内容",
        status="completed",
        min_view_role=role,
        retired_at=datetime.now(UTC) if retired else None,
    )
    db.add(document)
    db.flush()
    return document


def test_only_an_approved_member_sees_live_documents_their_role_allows(db_session):
    analyst = User(name="vis-analyst", api_key="vis-analyst-key")
    pending = User(name="vis-pending", api_key="vis-pending-key")
    company = Company(name="vis-company")
    other = Company(name="vis-other")
    db_session.add_all([analyst, pending, company, other])
    db_session.flush()
    set_tenant_scope(db_session, company.id)
    db_session.add_all(
        [
            CompanyMember(company_id=company.id, user_id=analyst.id, role="analyst"),
            CompanyMember(
                company_id=company.id,
                user_id=pending.id,
                role="analyst",
                status="pending",
            ),
        ]
    )
    live = _document(db_session, company, analyst)
    admin_only = _document(db_session, company, analyst, role="admin")
    retired = _document(db_session, company, analyst, retired=True)
    ids = {live.id, admin_only.id, retired.id}

    assert visible_document_ids(
        db_session, company_id=company.id, user_id=analyst.id, document_ids=ids
    ) == {live.id}
    # Not yet approved: sees nothing, although the role would allow it.
    assert (
        visible_document_ids(
            db_session, company_id=company.id, user_id=pending.id, document_ids=ids
        )
        == set()
    )
    # Asking as another company never reaches this company's documents.
    assert (
        visible_document_ids(
            db_session, company_id=other.id, user_id=analyst.id, document_ids=ids
        )
        == set()
    )
