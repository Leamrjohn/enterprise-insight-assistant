"""Transaction and authorization boundary for company setup and onboarding."""

from dataclasses import dataclass
from datetime import datetime, timezone

from app.core.security import (
    generate_api_key,
    hash_api_key,
    hash_password,
    verify_password,
)
from app.modules.analysis.catalog.schema_discovery import (
    apply_exposure,
    discover_postgres_schema,
    mark_exposure,
)
from app.modules.identity.models import User
from app.modules.organizations.models import (
    BusinessDataSource,
    Company,
    CompanyInvitation,
    CompanyMember,
    MembershipApplication,
    PlatformDataConnection,
    SchemaSnapshot,
)
from app.modules.organizations.repository import (
    get_application_for_user,
    get_applications_for_company,
    get_data_source,
    get_invitation_by_hash,
    get_invitation_for_company,
    get_invitations_for_company,
    get_latest_snapshot,
    get_members_for_company,
    get_membership,
    get_snapshot,
)
from sqlalchemy import select
from sqlalchemy.orm import Session


@dataclass(frozen=True)
class CreatedInvitation:
    invitation: CompanyInvitation
    code: str


@dataclass(frozen=True)
class RegisteredApplication:
    application: MembershipApplication


@dataclass(frozen=True)
class BootstrappedOwner:
    user: User
    company: Company


def bootstrap_first_company_owner(
    db: Session, *, name: str, username: str, password: str, company_name: str
) -> BootstrappedOwner:
    """Create the only self-service owner while the platform has no company."""
    if db.query(Company.id).first() is not None:
        raise ValueError("platform already has a company")
    try:
        user = User(
            name=name,
            username=username,
            password_hash=hash_password(password),
            api_key=generate_api_key(),
            is_active=True,
        )
        db.add(user)
        db.flush()
        company = Company(name=company_name)
        db.add(company)
        db.flush()
        db.add(CompanyMember(company_id=company.id, user_id=user.id, role="owner"))
        db.commit()
        db.refresh(user)
        db.refresh(company)
        return BootstrappedOwner(user=user, company=company)
    except Exception:
        db.rollback()
        raise


def create_company(db: Session, *, user_id: int, name: str) -> Company:
    try:
        company = Company(name=name)
        db.add(company)
        db.flush()
        db.add(CompanyMember(company_id=company.id, user_id=user_id, role="owner"))
        db.commit()
        db.refresh(company)
        return company
    except Exception:
        db.rollback()
        raise


def create_company_invitation(
    db: Session,
    *,
    company_id: int,
    created_by_user_id: int,
    max_uses: int,
    expires_at: datetime | None,
) -> CreatedInvitation | None:
    """Create a code whose plaintext form is returned only once."""
    membership = get_membership(db, company_id=company_id, user_id=created_by_user_id)
    if (
        membership is None
        or membership.status != "approved"
        or membership.role not in {"owner", "admin"}
    ):
        return None

    code = generate_api_key()
    invitation = CompanyInvitation(
        company_id=company_id,
        code_hash=hash_api_key(code),
        created_by_user_id=created_by_user_id,
        max_uses=max_uses,
        expires_at=expires_at,
    )
    try:
        db.add(invitation)
        db.commit()
        db.refresh(invitation)
    except Exception:
        db.rollback()
        raise
    return CreatedInvitation(invitation=invitation, code=code)


def list_company_invitations(
    db: Session, *, company_id: int
) -> list[CompanyInvitation]:
    return get_invitations_for_company(db, company_id=company_id)


def revoke_company_invitation(
    db: Session, *, invitation_id: int, company_id: int
) -> CompanyInvitation | None:
    invitation = get_invitation_for_company(
        db, invitation_id=invitation_id, company_id=company_id
    )
    if invitation is None:
        return None
    if invitation.is_active:
        invitation.is_active = False
        try:
            db.commit()
            db.refresh(invitation)
        except Exception:
            db.rollback()
            raise
    return invitation


def register_membership_application(
    db: Session, *, name: str, username: str, password: str, invitation_code: str
) -> RegisteredApplication:
    """Create an inactive account and its only company-join application."""
    invitation = get_invitation_by_hash(db, code_hash=hash_api_key(invitation_code))
    now = datetime.now(timezone.utc)
    if (
        invitation is None
        or not invitation.is_active
        or invitation.used_count >= invitation.max_uses
        or (invitation.expires_at is not None and invitation.expires_at <= now)
    ):
        raise ValueError("invitation code is invalid or unavailable")

    user = User(
        name=name,
        username=username,
        password_hash=hash_password(password),
        api_key=generate_api_key(),
        is_active=False,
    )
    try:
        db.add(user)
        db.flush()
        application = MembershipApplication(
            user_id=user.id,
            company_id=invitation.company_id,
            invitation_id=invitation.id,
            status="pending",
        )
        db.add(application)
        db.commit()
        db.refresh(application)
    except Exception:
        db.rollback()
        raise
    return RegisteredApplication(application=application)


def reapply_to_same_company(
    db: Session, *, username: str, password: str, invitation_code: str
) -> MembershipApplication:
    """Allow a rejected account to resubmit only to its original company."""
    user = db.scalar(select(User).where(User.username == username))
    application = get_application_for_user(db, user_id=user.id) if user else None
    invitation = get_invitation_by_hash(db, code_hash=hash_api_key(invitation_code))
    now = datetime.now(timezone.utc)
    if (
        user is None
        or not verify_password(password, user.password_hash)
        or application is None
        or application.status != "rejected"
        or invitation is None
        or invitation.company_id != application.company_id
        or not invitation.is_active
        or invitation.used_count >= invitation.max_uses
        or (invitation.expires_at is not None and invitation.expires_at <= now)
    ):
        raise ValueError("application cannot be resubmitted with this invitation")
    application.invitation_id = invitation.id
    application.status = "pending"
    application.reviewed_by_user_id = None
    application.reviewed_at = None
    try:
        db.commit()
        db.refresh(application)
    except Exception:
        db.rollback()
        raise
    return application


def approve_membership_application(
    db: Session, *, application_id: int, company_id: int, reviewer_user_id: int
) -> MembershipApplication | None:
    """Approve exactly one pending application in the reviewer's company."""
    application = db.scalar(
        select(MembershipApplication)
        .where(
            MembershipApplication.id == application_id,
            MembershipApplication.company_id == company_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if application is None:
        return None
    if application.status != "pending":
        raise ValueError("application is not pending")
    invitation = db.scalar(
        select(CompanyInvitation)
        .where(
            CompanyInvitation.id == application.invitation_id,
            CompanyInvitation.company_id == company_id,
        )
        .with_for_update()
    )
    if invitation is None or invitation.used_count >= invitation.max_uses:
        raise ValueError("invitation is no longer available")
    if (
        get_membership(db, company_id=company_id, user_id=application.user_id)
        is not None
    ):
        raise ValueError("account already belongs to a company")
    user = db.get(User, application.user_id)
    if user is None:
        raise ValueError("application account no longer exists")

    try:
        db.add(
            CompanyMember(
                company_id=company_id,
                user_id=application.user_id,
                role="analyst",
                status="approved",
            )
        )
        invitation.used_count += 1
        application.status = "approved"
        application.reviewed_by_user_id = reviewer_user_id
        application.reviewed_at = datetime.now(timezone.utc)
        user.is_active = True
        db.commit()
        db.refresh(application)
    except Exception:
        db.rollback()
        raise
    return application


def reject_membership_application(
    db: Session, *, application_id: int, company_id: int, reviewer_user_id: int
) -> MembershipApplication | None:
    # N-10: locked like approval, so approve and reject have one winner.
    application = db.scalar(
        select(MembershipApplication)
        .where(
            MembershipApplication.id == application_id,
            MembershipApplication.company_id == company_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if application is None:
        return None
    if application.status != "pending":
        raise ValueError("application is not pending")
    application.status = "rejected"
    application.reviewed_by_user_id = reviewer_user_id
    application.reviewed_at = datetime.now(timezone.utc)
    try:
        db.commit()
        db.refresh(application)
    except Exception:
        db.rollback()
        raise
    return application


def list_membership_applications(
    db: Session, *, company_id: int, status: str | None = None
) -> list[MembershipApplication]:
    return get_applications_for_company(db, company_id=company_id, status=status)


def list_data_connections(
    db: Session, *, company_id: int
) -> list[PlatformDataConnection]:
    return list(
        db.scalars(
            select(PlatformDataConnection)
            .where(PlatformDataConnection.company_id == company_id)
            .order_by(PlatformDataConnection.id)
        )
    )


class DataConnectionNotFound(LookupError):
    """No connection with this id is registered for the company."""


def create_data_source(
    db: Session,
    *,
    company_id: int,
    user_id: int,
    name: str,
    connection_id: int,
) -> BusinessDataSource | None:
    membership = get_membership(db, company_id=company_id, user_id=user_id)
    if (
        membership is None
        or membership.status != "approved"
        or membership.role not in {"owner", "admin"}
    ):
        return None
    # Another company's id looks exactly like an unknown one.
    platform_connection = db.scalar(
        select(PlatformDataConnection).where(
            PlatformDataConnection.id == connection_id,
            PlatformDataConnection.company_id == company_id,
        )
    )
    if platform_connection is None or platform_connection.status != "active":
        raise DataConnectionNotFound(connection_id)
    try:
        source = BusinessDataSource(
            company_id=company_id,
            name=name,
            # Legacy columns, kept one release for rollback; nothing reads them.
            connection_config={
                "host": platform_connection.host,
                "port": platform_connection.port,
                "database": platform_connection.database,
                "user": platform_connection.username,
                "schema": platform_connection.schema_name,
            },
            credential_env_var=platform_connection.credential_ref.removeprefix("env:"),
            connection=platform_connection,
        )
        db.add(source)
        db.commit()
        db.refresh(source)
        return source
    except Exception:
        db.rollback()
        raise


def discover_data_source_schema(
    db: Session, *, data_source_id: int, company_id: int, user_id: int
) -> SchemaSnapshot | None:
    membership = get_membership(db, company_id=company_id, user_id=user_id)
    if (
        membership is None
        or membership.status != "approved"
        or membership.role not in {"owner", "admin"}
    ):
        return None
    source = get_data_source(db, data_source_id=data_source_id, company_id=company_id)
    if source is None:
        return None
    try:
        catalog, fingerprint = discover_postgres_schema(source)
        active = (
            get_snapshot(
                db,
                snapshot_id=source.active_schema_snapshot_id,
                data_source_id=source.id,
            )
            if source.active_schema_snapshot_id is not None
            else None
        )
        mark_exposure(catalog, active.catalog if active else None)
        snapshot = SchemaSnapshot(
            company_id=source.company_id,
            data_source_id=source.id,
            catalog=catalog,
            fingerprint=fingerprint,
            discovered_by_user_id=user_id,
        )
        db.add(snapshot)
        db.flush()
        source.active_schema_snapshot_id = snapshot.id
        source.status, source.last_error = "ready", None
        db.commit()
        db.refresh(snapshot)
        return snapshot
    except Exception as error:
        # A failed flush leaves the transaction unusable; start a clean one.
        db.rollback()
        # A source with a snapshot still works on it: only the new discovery failed.
        source.status, source.last_error = (
            "ready"
            if source.active_schema_snapshot_id is not None
            else "discovery_failed",
            "Schema discovery failed.",
        )
        db.commit()
        raise RuntimeError("Schema discovery failed") from error


def get_current_schema_snapshot(
    db: Session, *, data_source_id: int, company_id: int, user_id: int
) -> SchemaSnapshot | None:
    membership = get_membership(db, company_id=company_id, user_id=user_id)
    if membership is None or membership.status != "approved":
        return None
    source = get_data_source(db, data_source_id=data_source_id, company_id=company_id)
    if source is None:
        return None
    if source.active_schema_snapshot_id is not None:
        return get_snapshot(
            db,
            snapshot_id=source.active_schema_snapshot_id,
            data_source_id=source.id,
        )
    return get_latest_snapshot(db, data_source_id=data_source_id)


def activate_schema_snapshot(
    db: Session, *, data_source_id: int, company_id: int, user_id: int, snapshot_id: int
) -> SchemaSnapshot | None:
    membership = get_membership(db, company_id=company_id, user_id=user_id)
    if membership is None or membership.role not in {"owner", "admin"}:
        return None
    source = get_data_source(db, data_source_id=data_source_id, company_id=company_id)
    snapshot = get_snapshot(db, snapshot_id=snapshot_id, data_source_id=data_source_id)
    if source is None or snapshot is None:
        return None
    source.active_schema_snapshot_id = snapshot.id
    if source.status == "discovery_failed":
        source.status = "ready"
    db.commit()
    db.refresh(snapshot)
    return snapshot


class ExposureRejected(ValueError):
    """The requested open columns do not fit the snapshot (422)."""


def set_snapshot_exposure(
    db: Session,
    *,
    data_source_id: int,
    company_id: int,
    user_id: int,
    snapshot_id: int,
    open_columns: dict[str, list[str]],
) -> tuple[SchemaSnapshot, set[str], set[str]] | None:
    """N-13: an owner/admin chooses which columns analysis may read.

    Changes this snapshot in place, so tasks frozen on it (and their retries)
    follow the new choice at once (#2107).  Returns (snapshot, before, after)
    as "table.column" sets for the audit line.
    """
    membership = get_membership(db, company_id=company_id, user_id=user_id)
    if (
        membership is None
        or membership.status != "approved"
        or membership.role not in {"owner", "admin"}
    ):
        return None
    source = get_data_source(db, data_source_id=data_source_id, company_id=company_id)
    snapshot = get_snapshot(db, snapshot_id=snapshot_id, data_source_id=data_source_id)
    if source is None or snapshot is None:
        return None
    try:
        catalog, before, after = apply_exposure(snapshot.catalog, open_columns)
    except ValueError as error:
        raise ExposureRejected(str(error)) from error
    snapshot.catalog = catalog
    db.commit()
    db.refresh(snapshot)
    return snapshot, before, after


def list_company_members(db: Session, *, company_id: int) -> list[CompanyMember]:
    return get_members_for_company(db, company_id=company_id)


def reset_company_member_password(
    db: Session, *, company_id: int, member_id: int, new_password: str
) -> User | None:
    """Replace a non-owner member password and invalidate all existing tokens."""
    member = (
        db.query(CompanyMember)
        .filter(
            CompanyMember.id == member_id,
            CompanyMember.company_id == company_id,
        )
        .first()
    )
    if member is None:
        return None
    if member.role == "owner":
        raise ValueError("owner passwords must be changed by the account owner")
    user = db.get(User, member.user_id)
    if user is None:
        return None
    if user.is_platform_admin:
        # The account reaches beyond this company, so only its holder changes it.
        raise ValueError(
            "platform administrator passwords must be changed by the account owner"
        )
    if user.username is None:
        raise ValueError("member must set a username before password reset")
    user.password_hash = hash_password(new_password)
    user.auth_version += 1
    try:
        db.commit()
        db.refresh(user)
    except Exception:
        db.rollback()
        raise
    return user
