"""Company glossary: semantic memory (R4 M8a).

What a company means by its words, written by administrators and usable only
once approved.  A row is one version and is never rewritten: a change is a new
draft, and approving it retires the version it replaces.  Who wrote, approved
and retired each meaning stays on its row, which is the audit trail.

No model, document or report writes here; only the administrator API does.
Using approved terms in planning and SQL generation is M8b.
"""

from __future__ import annotations

from datetime import datetime

from app.db.base import Base
from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, Session, mapped_column

KINDS = ("metric", "entity", "rule")


class GlossaryTerm(Base):
    __tablename__ = "company_glossary_terms"
    __table_args__ = (
        UniqueConstraint("company_id", "term", "version"),
        CheckConstraint(
            "status IN ('draft', 'approved', 'retired')", name="status_values"
        ),
        CheckConstraint("kind IN ('metric', 'entity', 'rule')", name="kind_values"),
        CheckConstraint("version >= 1", name="version_positive"),
        CheckConstraint(
            "status <> 'approved' OR approved_at IS NOT NULL", name="approved_has_time"
        ),
        Index(
            "uq_company_glossary_terms_one_approved",
            "company_id",
            "term",
            unique=True,
            postgresql_where=text("status = 'approved'"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True
    )
    term: Mapped[str] = mapped_column(String(128), nullable=False)
    aliases: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default="{}"
    )
    definition: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    metric_definition_ref: Mapped[str | None] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default="draft"
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    created_by: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    approved_by: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    retired_by: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    retired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class GlossaryError(ValueError):
    """The requested change is not allowed for the term's current status."""


def create_draft(
    db: Session,
    *,
    company_id: int,
    user_id: int,
    term: str,
    definition: str,
    kind: str,
    aliases: list[str] | tuple[str, ...] = (),
    metric_definition_ref: str | None = None,
) -> GlossaryTerm:
    """A new draft version of term; the first draft of a term is version 1."""
    term, definition = term.strip(), definition.strip()
    if not term or not definition:
        raise GlossaryError("a term and its definition are required")
    if kind not in KINDS:
        raise GlossaryError(f"kind must be one of {', '.join(KINDS)}")
    latest = (
        db.query(func.max(GlossaryTerm.version))
        .filter(GlossaryTerm.company_id == company_id, GlossaryTerm.term == term)
        .scalar()
    )
    draft = GlossaryTerm(
        company_id=company_id,
        term=term,
        aliases=sorted({a.strip() for a in aliases if a.strip()} - {term}),
        definition=definition,
        kind=kind,
        metric_definition_ref=metric_definition_ref,
        status="draft",
        version=(latest or 0) + 1,
        created_by=user_id,
    )
    db.add(draft)
    db.flush()
    return draft


def approve_term(db: Session, draft: GlossaryTerm, *, approver_id: int) -> None:
    """Make draft the term's meaning; the approved version it replaces retires.

    The approver may be the author: every company has one administrator today.
    The row keeps both ids, so a self-approval is visible (created_by ==
    approved_by); require two people once companies have several.
    """
    if draft.status != "draft":
        raise GlossaryError(f"only a draft can be approved, not a {draft.status} term")
    replaced = (
        db.query(GlossaryTerm)
        .filter(
            GlossaryTerm.company_id == draft.company_id,
            GlossaryTerm.term == draft.term,
            GlossaryTerm.status == "approved",
        )
        .with_for_update()
        .all()
    )
    for previous in replaced:
        previous.status = "retired"
        previous.retired_by = approver_id
        previous.retired_at = func.now()
    # Retire first: the partial unique index allows one approved version.
    db.flush()
    draft.status = "approved"
    draft.approved_by = approver_id
    draft.approved_at = func.now()
    db.flush()


def retire_term(db: Session, row: GlossaryTerm, *, user_id: int) -> None:
    """Stop using a draft or an approved meaning."""
    if row.status == "retired":
        raise GlossaryError("the term is already retired")
    row.status = "retired"
    row.retired_by = user_id
    row.retired_at = func.now()


def approved_terms(db: Session, *, company_id: int) -> list[GlossaryTerm]:
    """The company's terms in force, by term."""
    return (
        db.query(GlossaryTerm)
        .filter(
            GlossaryTerm.company_id == company_id, GlossaryTerm.status == "approved"
        )
        .order_by(GlossaryTerm.term)
        .all()
    )
