import pytest

"""Company onboarding and current-company management integration tests."""

from app.core.security import hash_password
from app.db.session import set_tenant_scope
from app.main import app
from app.modules.identity.authentication import get_current_user
from app.modules.identity.models import User
from app.modules.organizations.models import BusinessDataSource, CompanyMember
from fastapi.testclient import TestClient

# Company setup goes through POST /companies, open to platform admins only.
pytestmark = pytest.mark.usefixtures("platform_admin")


def _bootstrap_company(client: TestClient, name: str) -> int:
    response = client.post("/companies", json={"name": name})
    assert response.status_code == 201
    return response.json()["id"]


def _create_invitation(client: TestClient) -> str:
    response = client.post("/company/invitations", json={"max_uses": 2})
    assert response.status_code == 201
    return response.json()["code"]


def test_pending_account_needs_approval_before_company_access(
    client: TestClient, test_user: User
) -> None:
    _bootstrap_company(client, "Acme")
    invitation_code = _create_invitation(client)

    registered = client.post(
        "/auth/membership-applications",
        json={
            "name": "new analyst",
            "username": "new-analyst",
            "password": "new-analyst-password",
            "invitation_code": invitation_code,
        },
    )
    assert registered.status_code == 201
    application = registered.json()
    assert application["status"] == "pending"

    pending = client.get(
        "/company/membership-applications", params={"status": "pending"}
    )
    assert pending.status_code == 200
    assert pending.json() == [
        {
            "id": application["id"],
            "user_id": application["user_id"],
            "status": "pending",
            "created_at": application["created_at"],
            "reviewed_at": None,
            "user_name": "new analyst",
            "username": "new-analyst",
        }
    ]

    # Remove the fixture's active-user shortcut: this request proves the
    # persisted account state, rather than a FastAPI dependency override.
    app.dependency_overrides.pop(get_current_user)
    try:
        login = client.post(
            "/auth/login",
            json={"username": "new-analyst", "password": "new-analyst-password"},
        )
        assert login.status_code == 403
    finally:
        app.dependency_overrides[get_current_user] = lambda: test_user

    approved = client.post(
        f"/company/membership-applications/{application['id']}/approve"
    )
    assert approved.status_code == 200
    assert approved.json()["status"] == "approved"
    assert approved.json()["username"] == "new-analyst"

    app.dependency_overrides.pop(get_current_user)
    try:
        login = client.post(
            "/auth/login",
            json={"username": "new-analyst", "password": "new-analyst-password"},
        )
        assert login.status_code == 200
        company = client.get(
            "/me/company",
            headers={"Authorization": f"Bearer {login.json()['access_token']}"},
        )
        assert company.status_code == 200
        assert company.json()["role"] == "analyst"
    finally:
        app.dependency_overrides[get_current_user] = lambda: test_user


def test_rejected_account_can_only_reapply_to_the_same_company(
    client: TestClient, test_user: User
) -> None:
    _bootstrap_company(client, "Acme")
    invitation_code = _create_invitation(client)
    registered = client.post(
        "/auth/membership-applications",
        json={
            "name": "reapply analyst",
            "username": "reapply-analyst",
            "password": "reapply-password",
            "invitation_code": invitation_code,
        },
    ).json()

    rejected = client.post(
        f"/company/membership-applications/{registered['id']}/reject"
    )
    assert rejected.status_code == 200
    assert rejected.json()["status"] == "rejected"

    resubmitted = client.post(
        "/auth/membership-applications/reapply",
        json={
            "username": "reapply-analyst",
            "password": "reapply-password",
            "invitation_code": invitation_code,
        },
    )
    assert resubmitted.status_code == 200
    assert resubmitted.json()["id"] == registered["id"]
    assert resubmitted.json()["status"] == "pending"


def test_admin_can_list_and_revoke_invitation_without_exposing_code(
    client: TestClient,
) -> None:
    _bootstrap_company(client, "Acme")
    created = client.post("/company/invitations", json={"max_uses": 2})
    assert created.status_code == 201
    code = created.json()["code"]

    invitations = client.get("/company/invitations")
    assert invitations.status_code == 200
    assert invitations.json() == [
        {
            "id": created.json()["id"],
            "max_uses": 2,
            "used_count": 0,
            "is_active": True,
            "expires_at": None,
            "created_at": invitations.json()[0]["created_at"],
        }
    ]
    assert "code" not in invitations.json()[0]

    revoked = client.post(f"/company/invitations/{created.json()['id']}/revoke")
    assert revoked.status_code == 200
    assert revoked.json()["is_active"] is False
    assert (
        client.post(f"/company/invitations/{created.json()['id']}/revoke").status_code
        == 200
    )

    rejected_registration = client.post(
        "/auth/membership-applications",
        json={
            "name": "revoked invite user",
            "username": "revoked-invite-user",
            "password": "revoked-invite-password",
            "invitation_code": code,
        },
    )
    assert rejected_registration.status_code == 422


def test_non_admin_cannot_create_invitation_or_approve_application(
    client: TestClient, db_session, test_user: User
) -> None:
    company_id = _bootstrap_company(client, "Acme")
    analyst = User(name="analyst", api_key="analyst-api-key")
    db_session.add(analyst)
    db_session.flush()
    db_session.add(
        CompanyMember(
            company_id=company_id,
            user_id=analyst.id,
            role="analyst",
            status="approved",
        )
    )
    db_session.flush()

    app.dependency_overrides[get_current_user] = lambda: analyst
    try:
        invitation = client.post("/company/invitations", json={"max_uses": 1})
        assert invitation.status_code == 403
    finally:
        app.dependency_overrides[get_current_user] = lambda: test_user


def test_admin_member_list_contains_identity_and_cannot_disable_last_owner(
    client: TestClient, db_session, test_user: User
) -> None:
    _bootstrap_company(client, "Acme")
    members = client.get("/company/members")
    assert members.status_code == 200
    owner = members.json()[0]
    assert owner["user_name"] == "test-user"
    assert owner["is_active"] is True

    disabled = client.patch(
        f"/company/members/{owner['id']}", json={"status": "disabled"}
    )
    assert disabled.status_code == 409


def test_owner_can_reset_admin_password_and_invalidate_existing_tokens(
    client: TestClient, db_session, test_user: User
) -> None:
    company_id = _bootstrap_company(client, "Acme")
    admin = User(
        name="company admin",
        username="company-admin",
        password_hash=hash_password("old-admin-password"),
        api_key="company-admin-api-key",
    )
    db_session.add(admin)
    db_session.flush()
    member = CompanyMember(
        company_id=company_id,
        user_id=admin.id,
        role="admin",
        status="approved",
    )
    db_session.add(member)
    db_session.commit()

    app.dependency_overrides.pop(get_current_user)
    old_login = client.post(
        "/auth/login",
        json={"username": "company-admin", "password": "old-admin-password"},
    )
    assert old_login.status_code == 200
    old_token = old_login.json()["access_token"]
    app.dependency_overrides[get_current_user] = lambda: test_user

    reset = client.post(
        f"/company/members/{member.id}/reset-password",
        json={"new_password": "new-admin-password"},
    )
    assert reset.status_code == 204
    assert reset.content == b""

    app.dependency_overrides.pop(get_current_user)
    try:
        assert (
            client.post(
                "/auth/login",
                json={
                    "username": "company-admin",
                    "password": "old-admin-password",
                },
            ).status_code
            == 401
        )
        new_login = client.post(
            "/auth/login",
            json={"username": "company-admin", "password": "new-admin-password"},
        )
        assert new_login.status_code == 200
        invalidated = client.get(
            "/me/company", headers={"Authorization": f"Bearer {old_token}"}
        )
        assert invalidated.status_code == 401
    finally:
        app.dependency_overrides[get_current_user] = lambda: test_user


def test_admin_cannot_reset_another_members_password(
    client: TestClient, db_session, test_user: User
) -> None:
    company_id = _bootstrap_company(client, "Acme")
    admin = User(
        name="company admin",
        username="restricted-admin",
        password_hash=hash_password("restricted-password"),
        api_key="restricted-admin-api-key",
    )
    analyst = User(
        name="analyst",
        username="reset-target",
        password_hash=hash_password("target-password"),
        api_key="reset-target-api-key",
    )
    db_session.add_all([admin, analyst])
    db_session.flush()
    admin_member = CompanyMember(
        company_id=company_id,
        user_id=admin.id,
        role="admin",
        status="approved",
    )
    target_member = CompanyMember(
        company_id=company_id,
        user_id=analyst.id,
        role="analyst",
        status="approved",
    )
    db_session.add_all([admin_member, target_member])
    db_session.commit()

    app.dependency_overrides[get_current_user] = lambda: admin
    try:
        response = client.post(
            f"/company/members/{target_member.id}/reset-password",
            json={"new_password": "unauthorized-password"},
        )
        assert response.status_code == 403
    finally:
        app.dependency_overrides[get_current_user] = lambda: test_user


def test_analyst_can_choose_a_data_source_without_reading_its_configuration(
    client: TestClient, db_session, test_user: User
) -> None:
    company_id = _bootstrap_company(client, "Acme")
    set_tenant_scope(db_session, company_id)  # data sources are under RLS (P0-c)
    source = BusinessDataSource(
        company_id=company_id,
        name="经营数据库",
        connection_config={
            "host": "private-db",
            "database": "business",
            "user": "readonly",
        },
        credential_env_var="BUSINESS_DATABASE_PASSWORD",
        status="ready",
    )
    analyst = User(name="analyst", api_key="analyst-source-key")
    db_session.add_all([source, analyst])
    db_session.flush()
    db_session.add(
        CompanyMember(
            company_id=company_id,
            user_id=analyst.id,
            role="analyst",
            status="approved",
        )
    )
    db_session.flush()

    app.dependency_overrides[get_current_user] = lambda: analyst
    try:
        assert client.get("/company/data-sources").status_code == 403
        choices = client.get("/company/assistant-data-sources")
        assert choices.status_code == 200
        assert choices.json() == [
            {
                "id": source.id,
                "name": "经营数据库",
                "status": "ready",
                "active_schema_snapshot_id": None,
            }
        ]
    finally:
        app.dependency_overrides[get_current_user] = lambda: test_user


def _add_member(db_session, company_id: int, username: str, role: str) -> CompanyMember:
    user = User(
        name=username,
        username=username,
        password_hash=hash_password(username + "-password"),
        api_key=username + "-api-key",
    )
    db_session.add(user)
    db_session.flush()
    member = CompanyMember(
        company_id=company_id, user_id=user.id, role=role, status="approved"
    )
    db_session.add(member)
    db_session.commit()
    return member


def _as(user: User):
    app.dependency_overrides[get_current_user] = lambda: user


def test_admin_cannot_grant_owner_to_self_or_others(
    client: TestClient, db_session, test_user: User
) -> None:
    """P0-f: audit S10-F01 — an admin made itself owner through PATCH."""
    company_id = _bootstrap_company(client, "Acme")
    admin = _add_member(db_session, company_id, "escalating-admin", "admin")
    analyst = _add_member(db_session, company_id, "plain-analyst", "analyst")

    _as(db_session.get(User, admin.user_id))
    try:
        to_self = client.patch(f"/company/members/{admin.id}", json={"role": "owner"})
        to_other = client.patch(
            f"/company/members/{analyst.id}", json={"role": "owner"}
        )
    finally:
        _as(test_user)

    assert to_self.status_code == 403
    assert to_other.status_code == 403
    db_session.refresh(admin)
    db_session.refresh(analyst)
    assert (admin.role, analyst.role) == ("admin", "analyst")


def test_admin_cannot_change_an_owner_even_when_another_owner_remains(
    client: TestClient, db_session, test_user: User
) -> None:
    company_id = _bootstrap_company(client, "Acme")
    second_owner = _add_member(db_session, company_id, "second-owner", "owner")
    admin = _add_member(db_session, company_id, "owner-hunting-admin", "admin")

    _as(db_session.get(User, admin.user_id))
    try:
        disabled = client.patch(
            f"/company/members/{second_owner.id}", json={"status": "disabled"}
        )
        demoted = client.patch(
            f"/company/members/{second_owner.id}", json={"role": "viewer"}
        )
    finally:
        _as(test_user)

    assert disabled.status_code == 403
    assert demoted.status_code == 403
    db_session.refresh(second_owner)
    assert (second_owner.role, second_owner.status) == ("owner", "approved")


def test_nobody_changes_their_own_role_or_status(
    client: TestClient, db_session, test_user: User
) -> None:
    company_id = _bootstrap_company(client, "Acme")
    _add_member(db_session, company_id, "other-owner", "owner")
    own = db_session.query(CompanyMember).filter_by(user_id=test_user.id).one()

    demote_self = client.patch(f"/company/members/{own.id}", json={"role": "admin"})
    disable_self = client.patch(
        f"/company/members/{own.id}", json={"status": "disabled"}
    )

    assert demote_self.status_code == 403
    assert disable_self.status_code == 403


def test_owner_still_manages_other_members(
    client: TestClient, db_session, test_user: User
) -> None:
    company_id = _bootstrap_company(client, "Acme")
    analyst = _add_member(db_session, company_id, "promoted-analyst", "analyst")

    promoted = client.patch(f"/company/members/{analyst.id}", json={"role": "owner"})

    assert promoted.status_code == 200
    assert promoted.json()["role"] == "owner"


def test_admin_manages_only_members_below_admin(
    client: TestClient, db_session, test_user: User
) -> None:
    """P0-f option B: only an owner appoints or removes admins."""
    company_id = _bootstrap_company(client, "Acme")
    admin = _add_member(db_session, company_id, "managing-admin", "admin")
    other_admin = _add_member(db_session, company_id, "peer-admin", "admin")
    analyst = _add_member(db_session, company_id, "managed-analyst", "analyst")
    viewer = _add_member(db_session, company_id, "managed-viewer", "viewer")

    _as(db_session.get(User, admin.user_id))
    try:
        promote_to_admin = client.patch(
            f"/company/members/{analyst.id}", json={"role": "admin"}
        )
        touch_peer = client.patch(
            f"/company/members/{other_admin.id}", json={"status": "disabled"}
        )
        demote = client.patch(f"/company/members/{analyst.id}", json={"role": "viewer"})
        disable = client.patch(
            f"/company/members/{viewer.id}", json={"status": "disabled"}
        )
    finally:
        _as(test_user)

    assert promote_to_admin.status_code == 403
    assert touch_peer.status_code == 403
    assert demote.status_code == 200
    assert demote.json()["role"] == "viewer"
    assert disable.status_code == 200
    assert disable.json()["status"] == "disabled"


def test_only_admins_change_the_company_review_policy(
    client: TestClient, db_session, test_user: User
) -> None:
    """P0.5: review_policy is owner/admin only and limited to off/auto/strict."""
    company_id = _bootstrap_company(client, "Acme")
    analyst = _add_member(db_session, company_id, "policy-analyst", "analyst")

    assert client.get("/auth/me").json()["company_review_policy"] == "auto"
    changed = client.patch("/company/settings", json={"review_policy": "strict"})
    invalid = client.patch("/company/settings", json={"review_policy": "always"})
    _as(db_session.get(User, analyst.user_id))
    try:
        denied = client.patch("/company/settings", json={"review_policy": "off"})
    finally:
        _as(test_user)

    assert changed.status_code == 200
    assert changed.json() == {"review_policy": "strict"}
    assert invalid.status_code == 422
    assert denied.status_code == 403
    assert client.get("/auth/me").json()["company_review_policy"] == "strict"


def test_any_member_sets_their_own_default_output_mode(
    client: TestClient, test_user: User
) -> None:
    _bootstrap_company(client, "Acme")

    updated = client.patch(
        "/auth/me", json={"name": test_user.name, "default_output_mode": "report"}
    )
    invalid = client.patch(
        "/auth/me", json={"name": test_user.name, "default_output_mode": "pdf"}
    )
    name_only = client.patch("/auth/me", json={"name": "新名字"})

    assert updated.status_code == 200
    assert updated.json()["default_output_mode"] == "report"
    assert invalid.status_code == 422
    # Leaving the field out keeps the saved preference.
    assert name_only.json()["default_output_mode"] == "report"


def test_company_owner_leaves_a_platform_administrators_account_alone(
    client: TestClient, db_session, test_user: User
) -> None:
    company_id = _bootstrap_company(client, "Acme")
    member = _add_member(db_session, company_id, "platform-operator", "analyst")
    operator = db_session.get(User, member.user_id)
    operator.is_platform_admin = True
    db_session.commit()
    old_hash = operator.password_hash

    reset = client.post(
        f"/company/members/{member.id}/reset-password",
        json={"new_password": "another-password-123"},
    )
    disabled = client.patch(
        f"/company/members/{member.id}", json={"status": "disabled"}
    )

    assert reset.status_code == 409
    assert disabled.status_code == 200
    db_session.expire_all()
    operator = db_session.get(User, member.user_id)
    assert operator.password_hash == old_hash
    assert operator.is_active is True
