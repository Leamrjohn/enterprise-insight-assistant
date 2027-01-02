"""Current-company management API.  Clients never select a company id."""

import logging

from app.db.session import get_db
from app.modules.identity.authentication import require_platform_admin
from app.modules.identity.models import User
from app.modules.organizations.access import (
    CurrentCompanyContext,
    get_current_company_context,
    require_admin,
    require_analysis_permission,
    require_owner,
)
from app.modules.organizations.models import BusinessDataSource, CompanyMember
from app.modules.organizations.repository import get_data_source, get_snapshots
from app.modules.organizations.roles import may_manage_member
from app.modules.organizations.schemas import (
    AssistantDataSourceOut,
    BusinessDataSourceCreate,
    BusinessDataSourceOut,
    CompanyCreate,
    CompanyInvitationCreate,
    CompanyInvitationCreated,
    CompanyInvitationOut,
    CompanyMemberOut,
    CompanyMemberPasswordReset,
    CompanyMemberUpdate,
    CompanyOut,
    CompanySettingsOut,
    CompanySettingsUpdate,
    CurrentCompanyOut,
    DataConnectionOut,
    MembershipApplicationOut,
    SchemaExposureUpdate,
    SchemaSnapshotOut,
)
from app.modules.organizations.service import (
    DataConnectionNotFound,
    ExposureRejected,
    activate_schema_snapshot,
    approve_membership_application,
    create_company,
    create_company_invitation,
    create_data_source,
    discover_data_source_schema,
    get_current_schema_snapshot,
    list_company_invitations,
    list_company_members,
    list_data_connections,
    list_membership_applications,
    reject_membership_application,
    reset_company_member_password,
    revoke_company_invitation,
    set_snapshot_exposure,
)
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

router = APIRouter()
logger = logging.getLogger(__name__)


def _source_out(source) -> BusinessDataSourceOut:
    return BusinessDataSourceOut(
        id=source.id,
        name=source.name,
        dialect=source.dialect,
        connection_id=source.connection_id,
        connection_name=source.connection.name if source.connection else None,
        status=source.status,
        last_error=source.last_error,
        active_schema_snapshot_id=source.active_schema_snapshot_id,
    )


def _member_out(db: Session, member: CompanyMember) -> CompanyMemberOut:
    user = db.get(User, member.user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="member not found")
    return CompanyMemberOut(
        id=member.id,
        user_id=user.id,
        user_name=user.name,
        username=user.username,
        is_active=user.is_active,
        role=member.role,
        status=member.status,
        created_at=member.created_at,
    )


def _application_out(db: Session, application) -> MembershipApplicationOut:
    """Expose applicant identity only to an administrator of the same company."""
    user = db.get(User, application.user_id)
    return MembershipApplicationOut(
        id=application.id,
        user_id=application.user_id,
        status=application.status,
        created_at=application.created_at,
        reviewed_at=application.reviewed_at,
        user_name=user.name if user is not None else None,
        username=user.username if user is not None else None,
    )


@router.post(
    "/companies", response_model=CompanyOut, status_code=status.HTTP_201_CREATED
)
def bootstrap_company(
    request: CompanyCreate,
    # N-10 / decision 14 (2026-12-20): only platform administrators create
    # companies; a pending or rejected account cannot make itself an owner.
    current_user: User = Depends(require_platform_admin),
    db: Session = Depends(get_db),
):
    if db.query(CompanyMember).filter(CompanyMember.user_id == current_user.id).first():
        raise HTTPException(
            status_code=409, detail="account already belongs to a company"
        )
    return create_company(db, user_id=current_user.id, name=request.name)


@router.get("/me/company", response_model=CurrentCompanyOut)
def get_my_company(
    context: CurrentCompanyContext = Depends(get_current_company_context),
):
    return CurrentCompanyOut(
        user_id=context.user.id,
        user_name=context.user.name,
        company_id=context.company.id,
        company_name=context.company.name,
        role=context.role,
        membership_status=context.membership.status,
    )


@router.get("/company/resources")
def get_company_resources(
    context: CurrentCompanyContext = Depends(get_current_company_context),
    db: Session = Depends(get_db),
):
    return {
        "company": {"id": context.company.id, "name": context.company.name},
        "role": context.role,
        "data_sources": [
            AssistantDataSourceOut(
                id=source.id,
                name=source.name,
                status=source.status,
                active_schema_snapshot_id=source.active_schema_snapshot_id,
            ).model_dump(mode="json")
            for source in db.query(BusinessDataSource)
            .filter_by(company_id=context.company.id)
            .order_by(BusinessDataSource.id)
            .all()
        ],
    }


@router.get("/company/data-sources", response_model=list[BusinessDataSourceOut])
def list_data_sources(
    context: CurrentCompanyContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    return [
        _source_out(source)
        for source in db.query(BusinessDataSource)
        .filter_by(company_id=context.company.id)
        .all()
    ]


@router.get(
    "/company/assistant-data-sources", response_model=list[AssistantDataSourceOut]
)
def list_assistant_data_sources(
    context: CurrentCompanyContext = Depends(require_analysis_permission),
    db: Session = Depends(get_db),
):
    return [
        AssistantDataSourceOut(
            id=source.id,
            name=source.name,
            status=source.status,
            active_schema_snapshot_id=source.active_schema_snapshot_id,
        )
        for source in db.query(BusinessDataSource)
        .filter_by(company_id=context.company.id)
        .order_by(BusinessDataSource.id)
        .all()
    ]


@router.get("/company/data-connections", response_model=list[DataConnectionOut])
def list_data_connections_endpoint(
    context: CurrentCompanyContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    return [
        DataConnectionOut(id=item.id, name=item.name, status=item.status)
        for item in list_data_connections(db, company_id=context.company.id)
    ]


@router.post(
    "/company/data-sources",
    response_model=BusinessDataSourceOut,
    status_code=status.HTTP_201_CREATED,
)
def create_data_source_endpoint(
    request: BusinessDataSourceCreate,
    context: CurrentCompanyContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    try:
        source = create_data_source(
            db,
            company_id=context.company.id,
            user_id=context.user.id,
            name=request.name,
            connection_id=request.connection_id,
        )
    except DataConnectionNotFound:
        raise HTTPException(
            status_code=404, detail="data connection not found"
        ) from None
    if source is None:
        raise HTTPException(status_code=403, detail="administrator permission required")
    return _source_out(source)


def _current_source_or_404(
    db: Session, context: CurrentCompanyContext, data_source_id: int
):
    source = get_data_source(
        db, data_source_id=data_source_id, company_id=context.company.id
    )
    if source is None:
        raise HTTPException(status_code=404, detail="data source not found")
    return source


@router.get(
    "/company/data-sources/{data_source_id}", response_model=BusinessDataSourceOut
)
def get_data_source_endpoint(
    data_source_id: int,
    context: CurrentCompanyContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    return _source_out(_current_source_or_404(db, context, data_source_id))


@router.post(
    "/company/data-sources/{data_source_id}/discover-schema",
    response_model=SchemaSnapshotOut,
    status_code=status.HTTP_201_CREATED,
)
def discover_schema_endpoint(
    data_source_id: int,
    context: CurrentCompanyContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    _current_source_or_404(db, context, data_source_id)
    snapshot = discover_data_source_schema(
        db,
        data_source_id=data_source_id,
        company_id=context.company.id,
        user_id=context.user.id,
    )
    if snapshot is None:
        raise HTTPException(status_code=404, detail="data source not found")
    return snapshot


@router.get(
    "/company/data-sources/{data_source_id}/schema-snapshots",
    response_model=list[SchemaSnapshotOut],
)
def list_schema_snapshots(
    data_source_id: int,
    context: CurrentCompanyContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    _current_source_or_404(db, context, data_source_id)
    return get_snapshots(db, data_source_id=data_source_id)


@router.get(
    "/company/data-sources/{data_source_id}/schema-snapshots/current",
    response_model=SchemaSnapshotOut,
)
def get_active_schema_snapshot(
    data_source_id: int,
    context: CurrentCompanyContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    snapshot = get_current_schema_snapshot(
        db,
        data_source_id=data_source_id,
        company_id=context.company.id,
        user_id=context.user.id,
    )
    if snapshot is None:
        raise HTTPException(status_code=404, detail="schema snapshot not found")
    return snapshot


@router.post(
    "/company/data-sources/{data_source_id}/schema-snapshots/{snapshot_id}/activate",
    response_model=SchemaSnapshotOut,
)
def activate_schema_snapshot_endpoint(
    data_source_id: int,
    snapshot_id: int,
    context: CurrentCompanyContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    snapshot = activate_schema_snapshot(
        db,
        data_source_id=data_source_id,
        company_id=context.company.id,
        user_id=context.user.id,
        snapshot_id=snapshot_id,
    )
    if snapshot is None:
        raise HTTPException(status_code=404, detail="schema snapshot not found")
    return snapshot


@router.put(
    "/company/data-sources/{data_source_id}/schema-snapshots/{snapshot_id}/exposure",
    response_model=SchemaSnapshotOut,
)
def set_schema_exposure_endpoint(
    data_source_id: int,
    snapshot_id: int,
    request: SchemaExposureUpdate,
    context: CurrentCompanyContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """N-13: choose which columns analysis may read (only these can be queried)."""
    try:
        result = set_snapshot_exposure(
            db,
            data_source_id=data_source_id,
            company_id=context.company.id,
            user_id=context.user.id,
            snapshot_id=snapshot_id,
            open_columns=request.open_columns,
        )
    except ExposureRejected as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    if result is None:
        raise HTTPException(status_code=404, detail="schema snapshot not found")
    snapshot, before, after = result
    # shortcut: no audit-event table yet; a structured log line is the record.
    logger.info(
        "schema exposure changed",
        extra={
            "actor_user_id": context.user.id,
            "company_id": context.company.id,
            "data_source_id": data_source_id,
            "snapshot_id": snapshot_id,
            "opened": sorted(after - before),
            "closed": sorted(before - after),
        },
    )
    return snapshot


@router.get("/company/members", response_model=list[CompanyMemberOut])
def list_members(
    context: CurrentCompanyContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    return [
        _member_out(db, member)
        for member in list_company_members(db, company_id=context.company.id)
    ]


@router.post(
    "/company/invitations",
    response_model=CompanyInvitationCreated,
    status_code=status.HTTP_201_CREATED,
)
def create_invitation(
    request: CompanyInvitationCreate,
    context: CurrentCompanyContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    result = create_company_invitation(
        db,
        company_id=context.company.id,
        created_by_user_id=context.user.id,
        max_uses=request.max_uses,
        expires_at=request.expires_at,
    )
    if result is None:
        raise HTTPException(status_code=403, detail="administrator permission required")
    return CompanyInvitationCreated(
        id=result.invitation.id,
        code=result.code,
        max_uses=result.invitation.max_uses,
        expires_at=result.invitation.expires_at,
    )


@router.get("/company/invitations", response_model=list[CompanyInvitationOut])
def list_invitations(
    context: CurrentCompanyContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    return list_company_invitations(db, company_id=context.company.id)


@router.post(
    "/company/invitations/{invitation_id}/revoke",
    response_model=CompanyInvitationOut,
)
def revoke_invitation(
    invitation_id: int,
    context: CurrentCompanyContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    invitation = revoke_company_invitation(
        db, invitation_id=invitation_id, company_id=context.company.id
    )
    if invitation is None:
        raise HTTPException(status_code=404, detail="invitation not found")
    return invitation


@router.get(
    "/company/membership-applications",
    response_model=list[MembershipApplicationOut],
)
def list_membership_applications_endpoint(
    status: str | None = None,
    context: CurrentCompanyContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    if status not in {None, "pending", "approved", "rejected"}:
        raise HTTPException(status_code=422, detail="invalid application status")
    return [
        _application_out(db, application)
        for application in list_membership_applications(
            db, company_id=context.company.id, status=status
        )
    ]


@router.post(
    "/company/membership-applications/{application_id}/approve",
    response_model=MembershipApplicationOut,
)
def approve_membership_application_endpoint(
    application_id: int,
    context: CurrentCompanyContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    try:
        application = approve_membership_application(
            db,
            application_id=application_id,
            company_id=context.company.id,
            reviewer_user_id=context.user.id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    if application is None:
        raise HTTPException(status_code=404, detail="membership application not found")
    return _application_out(db, application)


@router.post(
    "/company/membership-applications/{application_id}/reject",
    response_model=MembershipApplicationOut,
)
def reject_membership_application_endpoint(
    application_id: int,
    context: CurrentCompanyContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    try:
        application = reject_membership_application(
            db,
            application_id=application_id,
            company_id=context.company.id,
            reviewer_user_id=context.user.id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    if application is None:
        raise HTTPException(status_code=404, detail="membership application not found")
    return _application_out(db, application)


@router.patch("/company/members/{member_id}", response_model=CompanyMemberOut)
def update_member(
    member_id: int,
    request: CompanyMemberUpdate,
    context: CurrentCompanyContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    # N-10: lock the company's owners and this member, so two owners demoting
    # each other at once cannot leave the company without an owner.
    db.query(CompanyMember.id).filter_by(
        company_id=context.company.id, role="owner"
    ).order_by(CompanyMember.id).with_for_update().all()
    member = (
        db.query(CompanyMember)
        .filter(
            CompanyMember.id == member_id,
            CompanyMember.company_id == context.company.id,
        )
        .populate_existing()
        .with_for_update()
        .first()
    )
    if member is None:
        raise HTTPException(status_code=404, detail="member not found")
    # Re-read the caller's own role under the lock: it may have just been lowered.
    caller = (
        db.query(CompanyMember)
        .filter_by(company_id=context.company.id, user_id=context.user.id)
        .populate_existing()
        .one_or_none()
    )
    caller_role = (
        caller.role if caller is not None and caller.status == "approved" else None
    )
    if caller_role not in {"owner", "admin"}:
        raise HTTPException(status_code=403, detail="admin permission required")
    if not may_manage_member(caller_role, member.role, request.role):
        raise HTTPException(
            status_code=403, detail="cannot manage a member at or above your role"
        )
    if member.role == "owner" and (
        request.role not in {None, "owner"}
        or request.status in {"disabled", "rejected"}
    ):
        owner_count = (
            db.query(CompanyMember)
            .filter_by(company_id=context.company.id, role="owner", status="approved")
            .count()
        )
        if owner_count <= 1:
            raise HTTPException(status_code=409, detail="cannot change the last owner")
    # After the last-owner rule, so a sole owner still gets its 409 explanation.
    if member.user_id == context.user.id:
        raise HTTPException(status_code=403, detail="cannot change your own membership")
    if request.role is not None:
        member.role = request.role
    if request.status is not None:
        member.status = request.status
        user = db.get(User, member.user_id)
        # is_active is the whole account's switch; a platform administrator's
        # account reaches beyond this company, so only the membership changes.
        if user is not None and not user.is_platform_admin:
            user.is_active = request.status == "approved"
    db.commit()
    db.refresh(member)
    return _member_out(db, member)


@router.post(
    "/company/members/{member_id}/reset-password",
    status_code=status.HTTP_204_NO_CONTENT,
)
def reset_member_password(
    member_id: int,
    request: CompanyMemberPasswordReset,
    context: CurrentCompanyContext = Depends(require_owner),
    db: Session = Depends(get_db),
) -> None:
    """Allow only a company owner to replace a non-owner member's password."""
    try:
        user = reset_company_member_password(
            db,
            company_id=context.company.id,
            member_id=member_id,
            new_password=request.new_password,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if user is None:
        raise HTTPException(status_code=404, detail="member not found")


@router.patch("/company/settings", response_model=CompanySettingsOut)
def update_company_settings(
    request: CompanySettingsUpdate,
    context: CurrentCompanyContext = Depends(require_admin),
    db: Session = Depends(get_db),
) -> CompanySettingsOut:
    """P0.5: owner/admin choose when finished reports wait for human review."""
    old_policy = context.company.review_policy
    context.company.review_policy = request.review_policy
    db.commit()
    # shortcut: no audit-event table yet; a structured log line is the record.
    logger.info(
        "company review policy changed",
        extra={
            "actor_user_id": context.user.id,
            "company_id": context.company.id,
            "old_policy": old_policy,
            "new_policy": request.review_policy,
        },
    )
    return CompanySettingsOut(review_policy=request.review_policy)
