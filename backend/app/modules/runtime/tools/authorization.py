"""The membership and document checks both the worker and the tool service run.

One function, so the two sides of the defence in depth cannot drift apart.
"""

from collections.abc import Collection
from typing import TYPE_CHECKING

from app.modules.documents.models import Documents
from app.modules.documents.repository import allowed_min_view_roles
from app.modules.identity.models import User
from app.modules.organizations.models import CompanyMember
from app.modules.runtime.tools.permissions import role_may_use
from sqlalchemy.orm import Session

if TYPE_CHECKING:
    from app.modules.runtime.tools.definition import ToolDefinition


def current_member_allowed(
    db: Session,
    *,
    company_id: int,
    user_id: int,
    definition: "ToolDefinition | None",
) -> bool:
    """True if the user is active, an approved member, and their role may run it now."""
    user = db.get(User, user_id)
    membership = (
        db.query(CompanyMember)
        .filter(
            CompanyMember.company_id == company_id,
            CompanyMember.user_id == user_id,
        )
        .one_or_none()
    )
    return (
        user is not None
        and user.is_active
        and membership is not None
        and membership.status == "approved"
        and role_may_use(membership.role, definition)
    )


def documents_still_visible(
    db: Session, *, company_id: int, user_id: int, document_ids: Collection[int]
) -> bool:
    """True if every document is in the company and visible to the user's role now."""
    membership = (
        db.query(CompanyMember)
        .filter(
            CompanyMember.company_id == company_id,
            CompanyMember.user_id == user_id,
        )
        .one_or_none()
    )
    if membership is None:
        return False
    visible = {
        document_id
        for (document_id,) in db.query(Documents.id)
        .filter(
            Documents.id.in_(list(document_ids)),
            Documents.company_id == company_id,
            Documents.min_view_role.in_(allowed_min_view_roles(membership.role)),
            Documents.retired_at.is_(None),
        )
        .all()
    }
    return set(document_ids).issubset(visible)
