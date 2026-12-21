from collections.abc import Collection

from app.modules.documents.models import Documents
from app.modules.organizations.models import CompanyMember
from psycopg import errors as psycopg_errors
from sqlalchemy import select, true
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session


def allowed_min_view_roles(role: str) -> tuple[str, ...]:
    if role == "owner":
        return ("any", "admin", "owner")
    if role == "admin":
        return ("any", "admin")
    return ("any",)


def visible_document_ids(
    db: Session,
    *,
    company_id: int,
    user_id: int,
    document_ids: Collection[int],
    include_retired: bool = False,
) -> set[int]:
    """The only document-visibility rule (audit 4): of these ids, the ones the
    user may see now.

    Visible: the user is an approved member of company_id, and the document
    belongs to company_id, its min_view_role is allowed for the member's current
    role, and it is not retired.  The role is read now, not from a signed context:
    it may have been lowered since.  ``include_retired`` keeps the role rule
    but also counts retired documents: a reviewer who may read a retired
    document must still be able to see and reject a draft citing it.
    """
    membership = (
        db.query(CompanyMember)
        .filter(
            CompanyMember.company_id == company_id,
            CompanyMember.user_id == user_id,
        )
        .one_or_none()
    )
    if membership is None or membership.status != "approved" or not document_ids:
        return set()
    return {
        document_id
        for (document_id,) in db.query(Documents.id)
        .filter(
            Documents.id.in_(list(document_ids)),
            Documents.company_id == company_id,
            Documents.min_view_role.in_(allowed_min_view_roles(membership.role)),
            true() if include_retired else Documents.retired_at.is_(None),
        )
        .all()
    }


def save_document(
    db: Session,
    uploaded_by_user_id: int,
    name: str,
    content: str,
    source: str,
    company_id: int | None = None,
    min_view_role: str = "any",
):
    record = Documents(
        uploaded_by_user_id=uploaded_by_user_id,
        company_id=company_id,
        name=name,
        content=content,
        source=source,
        min_view_role=min_view_role,
        status="pending",
    )
    db.add(record)
    db.commit()
    db.refresh(record)
    return record


def get_document(
    db: Session,
    company_id: int,
    role: str,
    *,
    retired: bool = False,
):
    return (
        db.query(Documents)
        .filter(
            Documents.company_id == company_id,
            Documents.min_view_role.in_(allowed_min_view_roles(role)),
            Documents.retired_at.is_not(None)
            if retired
            else Documents.retired_at.is_(None),  # N-4
        )
        .order_by(Documents.id.desc())
        .all()
    )


def get_document_by_id(
    db: Session,
    document_id: int,
    company_id: int,
    role: str,
    *,
    include_retired: bool = False,
):
    return (
        db.query(Documents)
        .filter(
            Documents.id == document_id,
            Documents.company_id == company_id,
            Documents.min_view_role.in_(allowed_min_view_roles(role)),
            true() if include_retired else Documents.retired_at.is_(None),  # N-4
        )
        .first()
    )


def get_document_for_mutation(
    db: Session,
    *,
    document_id: int,
    company_id: int,
    role: str,
    actor_user_id: int,
    include_retired: bool = False,
):
    record = get_document_by_id(
        db, document_id, company_id, role, include_retired=include_retired
    )
    if record is None:
        return None
    if role not in {"owner", "admin", "analyst"}:
        return None
    if role not in {"owner", "admin"} and record.uploaded_by_user_id != actor_user_id:
        return None
    return record


def delete_document(
    db: Session,
    document_id: int,
    company_id: int,
    role: str,
    actor_user_id: int,
):
    record = get_document_for_mutation(
        db,
        document_id=document_id,
        company_id=company_id,
        role=role,
        actor_user_id=actor_user_id,
        include_retired=True,  # N-4: a retired document can still be deleted
    )
    if record is None:
        return None

    db.delete(record)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        # analysis_task_documents keeps old reports' evidence (ON DELETE RESTRICT).
        if isinstance(exc.orig, psycopg_errors.ForeignKeyViolation):
            raise DocumentInUseError(document_id) from exc
        raise
    return record


class DocumentInUseError(ValueError):
    """A past analysis task froze this document as evidence; it cannot go."""


def update_document(
    db: Session,
    document_id: int,
    name: str,
    content: str,
    source: str,
    company_id: int,
    role: str,
    actor_user_id: int,
    min_view_role: str,
):
    record = get_document_for_mutation(
        db,
        document_id=document_id,
        company_id=company_id,
        role=role,
        actor_user_id=actor_user_id,
    )

    if record is None:
        return None
    if record.file_path is not None:
        raise ValueError("uploaded document content cannot be edited")

    record.name = name
    record.content = content
    record.source = source
    record.min_view_role = min_view_role
    record.status = "pending"
    record.error_message = None

    db.commit()
    db.refresh(record)
    return record


def get_document_by_sha256(
    db: Session, sha256: str, company_id: int | None
) -> Documents | None:
    statement = select(Documents).where(
        Documents.sha256 == sha256, Documents.company_id == company_id
    )
    return db.scalar(statement)


def add_uploaded_document(
    db: Session,
    *,
    uploaded_by_user_id: int,
    company_id: int | None,
    name: str,
    file_path: str,
    file_type: str,
    file_size: int,
    sha256: str,
) -> Documents:
    record = Documents(
        uploaded_by_user_id=uploaded_by_user_id,
        company_id=company_id,
        name=name,
        content=None,
        source="upload",
        file_path=file_path,
        file_type=file_type,
        file_size=file_size,
        sha256=sha256,
        status="pending",
        error_message=None,
    )
    db.add(record)
    db.flush()
    return record
