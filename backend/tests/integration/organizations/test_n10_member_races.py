"""N-10: membership decisions made at the same time leave one consistent outcome.

Two real connections; the first pauses after it took its lock, the second runs
until it ends or PostgreSQL reports it waits for that lock (see the W0-13 tests).
"""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from app.db.session import SessionLocal
from app.modules.identity.models import User
from app.modules.organizations import api as org_api
from app.modules.organizations import service as org_service
from app.modules.organizations.models import (
    Company,
    CompanyInvitation,
    CompanyMember,
    MembershipApplication,
)
from app.modules.organizations.schemas import CompanyMemberUpdate
from fastapi import HTTPException
from tests.integration.workflow.test_round2_race_repro import _Second, _session


@pytest.fixture
def company(migrated_test_database):
    """A company with two approved owners and one pending application."""
    suffix = uuid4().hex
    db = SessionLocal()
    owners = [User(name=f"o{i}-{suffix}", api_key=f"o{i}-{suffix}") for i in (1, 2)]
    applicant = User(name=f"a-{suffix}", api_key=f"a-{suffix}")
    company = Company(name=f"n10-{suffix}")
    db.add_all([*owners, applicant, company])
    db.flush()
    members = [
        CompanyMember(
            company_id=company.id, user_id=o.id, role="owner", status="approved"
        )
        for o in owners
    ]
    invitation = CompanyInvitation(
        company_id=company.id,
        code_hash=suffix[:64].ljust(64, "0"),
        created_by_user_id=owners[0].id,
    )
    db.add_all([*members, invitation])
    db.flush()
    application = MembershipApplication(
        user_id=applicant.id, company_id=company.id, invitation_id=invitation.id
    )
    db.add(application)
    db.commit()
    ids = SimpleNamespace(
        company=company.id,
        owners=[o.id for o in owners],
        members=[m.id for m in members],
        applicant=applicant.id,
        application=application.id,
        invitation=invitation.id,
    )
    db.close()
    yield ids
    db = SessionLocal()
    db.query(MembershipApplication).filter_by(company_id=ids.company).delete()
    db.query(CompanyMember).filter_by(company_id=ids.company).delete()
    db.query(CompanyInvitation).filter_by(company_id=ids.company).delete()
    db.query(Company).filter_by(id=ids.company).delete()
    db.query(User).filter(User.id.in_([*ids.owners, ids.applicant])).delete()
    db.commit()
    db.close()


@pytest.mark.parametrize("first", ["approve", "reject"])
def test_approve_and_reject_an_application_have_one_winner(company, monkeypatch, first):
    def decide(name):
        def run(db):
            try:
                return (
                    getattr(org_service, f"{name}_membership_application")(
                        db,
                        application_id=company.application,
                        company_id=company.company,
                        reviewer_user_id=company.owners[0],
                    )
                    is not None
                )
            except ValueError:
                db.rollback()
                return False

        return run

    other = "reject" if first == "approve" else "approve"
    second = _Second(company.company, decide(other))
    real_commit = None

    def paused_commit(self):
        if second.thread is None:
            second.start()
        return real_commit(self)

    from sqlalchemy.orm import Session

    real_commit = Session.commit
    monkeypatch.setattr(Session, "commit", paused_commit)
    with _session(company.company) as db:
        won = {first: decide(first)(db)}
    monkeypatch.setattr(Session, "commit", real_commit)
    won[other] = second.won()

    assert won["approve"] != won["reject"], won
    with _session(company.company) as db:
        status = db.get(MembershipApplication, company.application).status
        joined = (
            db.query(CompanyMember)
            .filter_by(company_id=company.company, user_id=company.applicant)
            .count()
        )
    assert (status, joined) == (("approved", 1) if won["approve"] else ("rejected", 0))


def test_two_owners_demoting_each_other_leave_an_owner(company, monkeypatch):
    def demote(actor, target):
        def run(db):
            context = SimpleNamespace(
                user=db.get(User, actor),
                company=db.get(Company, company.company),
                role="owner",
            )
            try:
                org_api.update_member(
                    target, CompanyMemberUpdate(role="admin"), context=context, db=db
                )
                return True
            except HTTPException:
                db.rollback()
                return False

        return run

    from sqlalchemy.orm import Session

    second = _Second(company.company, demote(company.owners[1], company.members[0]))
    real_commit = Session.commit

    def paused_commit(self):  # after the last-owner count, before it is saved
        if second.thread is None:
            second.start()
        return real_commit(self)

    monkeypatch.setattr(Session, "commit", paused_commit)
    with _session(company.company) as db:
        first = demote(company.owners[0], company.members[1])(db)
    monkeypatch.setattr(Session, "commit", real_commit)
    second_won = second.won()

    assert first != second_won, (first, second_won)
    with _session(company.company) as db:
        owners = (
            db.query(CompanyMember)
            .filter_by(company_id=company.company, role="owner", status="approved")
            .count()
        )
    assert owners == 1


def test_an_account_without_a_company_cannot_create_one(client):
    # Decision 14 (2026-12-20): only platform administrators create companies.
    response = client.post("/companies", json={"name": "自建公司"})
    assert response.status_code == 403
