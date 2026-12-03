"""R4 M8a: the company glossary is written by administrators and used once approved."""

import pytest
from app.db.session import set_tenant_scope
from app.modules.identity.models import User
from app.modules.memory.api import (
    approve_glossary_term,
    list_glossary,
    retire_glossary_term,
)
from app.modules.memory.glossary import (
    GlossaryError,
    GlossaryTerm,
    approve_term,
    approved_terms,
    create_draft,
    retire_term,
)
from app.modules.organizations.access import CurrentCompanyContext
from app.modules.organizations.models import Company, CompanyMember
from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError


def _company(db_session, user, name, role="owner"):
    company = Company(name=name)
    db_session.add(company)
    db_session.flush()
    set_tenant_scope(db_session, company.id)
    membership = CompanyMember(company_id=company.id, user_id=user.id, role=role)
    db_session.add(membership)
    db_session.flush()
    return company, CurrentCompanyContext(
        user=user, company=company, membership=membership
    )


def _draft(db_session, company, user, definition="扣除退款后的到账金额。"):
    return create_draft(
        db_session,
        company_id=company.id,
        user_id=user.id,
        term="回款",
        definition=definition,
        kind="metric",
        aliases=[" 回款额 ", "回款", "", "回款额"],
    )


def test_a_draft_is_not_in_force_until_approved(db_session, test_user) -> None:
    company, _ = _company(db_session, test_user, "m8a-draft")
    draft = _draft(db_session, company, test_user)

    assert (draft.version, draft.status, draft.aliases) == (1, "draft", ["回款额"])
    assert approved_terms(db_session, company_id=company.id) == []

    approve_term(db_session, draft, approver_id=test_user.id)
    db_session.refresh(draft)

    assert [t.id for t in approved_terms(db_session, company_id=company.id)] == [
        draft.id
    ]
    # One administrator today, so self-approval is allowed and visible.
    assert draft.created_by == draft.approved_by == test_user.id
    assert draft.approved_at is not None


def test_approving_a_new_version_retires_the_old_one(db_session, test_user) -> None:
    company, _ = _company(db_session, test_user, "m8a-versions")
    first = _draft(db_session, company, test_user)
    approve_term(db_session, first, approver_id=test_user.id)
    second = _draft(db_session, company, test_user, definition="含退款的到账金额。")
    assert second.version == 2
    assert [t.id for t in approved_terms(db_session, company_id=company.id)] == [
        first.id
    ]

    approve_term(db_session, second, approver_id=test_user.id)
    db_session.refresh(first)
    db_session.refresh(second)

    assert (first.status, first.retired_by) == ("retired", test_user.id)
    assert first.retired_at is not None
    assert [t.id for t in approved_terms(db_session, company_id=company.id)] == [
        second.id
    ]


@pytest.mark.parametrize("status", ["approved", "retired"])
def test_only_a_draft_can_be_approved(db_session, test_user, status) -> None:
    company, _ = _company(db_session, test_user, f"m8a-only-draft-{status}")
    draft = _draft(db_session, company, test_user)
    approve_term(db_session, draft, approver_id=test_user.id)
    if status == "retired":
        retire_term(db_session, draft, user_id=test_user.id)
        db_session.flush()

    with pytest.raises(GlossaryError):
        approve_term(db_session, draft, approver_id=test_user.id)


def test_a_retired_term_is_no_longer_in_force(db_session, test_user) -> None:
    company, _ = _company(db_session, test_user, "m8a-retire")
    draft = _draft(db_session, company, test_user)
    approve_term(db_session, draft, approver_id=test_user.id)

    retire_term(db_session, draft, user_id=test_user.id)
    db_session.flush()

    assert approved_terms(db_session, company_id=company.id) == []
    with pytest.raises(GlossaryError):
        retire_term(db_session, draft, user_id=test_user.id)


def test_the_database_allows_one_approved_version_per_term(
    db_session, test_user
) -> None:
    company, _ = _company(db_session, test_user, "m8a-one-approved")
    approve_term(
        db_session, _draft(db_session, company, test_user), approver_id=test_user.id
    )
    other = _draft(db_session, company, test_user, definition="另一个口径。")

    with db_session.begin_nested(), pytest.raises(IntegrityError):
        other.status = "approved"
        other.approved_at = other.created_at
        db_session.flush()


@pytest.mark.parametrize(
    ("term", "definition", "kind"),
    [(" ", "x", "metric"), ("回款", " ", "metric"), ("回款", "x", "slang")],
)
def test_a_draft_needs_a_term_a_definition_and_a_known_kind(
    db_session, test_user, term, definition, kind
) -> None:
    company, _ = _company(db_session, test_user, f"m8a-invalid-{kind}-{len(term)}")

    with pytest.raises(GlossaryError):
        create_draft(
            db_session,
            company_id=company.id,
            user_id=test_user.id,
            term=term,
            definition=definition,
            kind=kind,
        )


def test_members_read_only_what_is_in_force(db_session, test_user) -> None:
    company, admin = _company(db_session, test_user, "m8a-members")
    in_force = _draft(db_session, company, test_user)
    approve_term(db_session, in_force, approver_id=test_user.id)
    create_draft(
        db_session,
        company_id=company.id,
        user_id=test_user.id,
        term="传控",
        definition="传动控制事业部。",
        kind="entity",
    )
    analyst = User(name="m8a-analyst", api_key="m8a-analyst-key")
    db_session.add(analyst)
    db_session.flush()
    membership = CompanyMember(
        company_id=company.id, user_id=analyst.id, role="analyst"
    )
    db_session.add(membership)
    db_session.flush()
    member = CurrentCompanyContext(user=analyst, company=company, membership=membership)

    assert [t.id for t in list_glossary("draft", member, db_session)] == [in_force.id]
    assert len(list_glossary(None, admin, db_session)) == 2


def test_another_companys_term_is_never_reached(db_session, test_user) -> None:
    company, _ = _company(db_session, test_user, "m8a-mine")
    mine = _draft(db_session, company, test_user)
    stranger = User(name="m8a-stranger", api_key="m8a-stranger-key")
    db_session.add(stranger)
    db_session.flush()
    _, other_admin = _company(db_session, stranger, "m8a-theirs")

    # Under the other company's scope row-level security hides the row ...
    assert db_session.query(GlossaryTerm).filter_by(id=mine.id).all() == []
    # ... and the API answers as if it did not exist.
    for endpoint in (approve_glossary_term, retire_glossary_term):
        with pytest.raises(HTTPException) as error:
            endpoint(mine.id, other_admin, db_session)
        assert error.value.status_code == 404
    set_tenant_scope(db_session, company.id)
    assert db_session.get(GlossaryTerm, mine.id).status == "draft"
