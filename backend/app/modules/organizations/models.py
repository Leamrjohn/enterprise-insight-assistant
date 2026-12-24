"""Tenant, business-data-source, and discovered-schema persistence."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from app.db.base import Base
from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship


class Company(Base):
    __tablename__ = "companies"
    __table_args__ = (
        CheckConstraint("monthly_model_max_cost >= 0", name="monthly_cap"),
        CheckConstraint(
            "member_monthly_model_max_cost >= 0", name="member_monthly_cap"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    # P0.5: off | auto | strict; only owner/admin may change it.
    review_policy: Mapped[str] = mapped_column(
        String(10), nullable=False, default="auto", server_default="auto"
    )
    # W4-3, USD a month: the company's own cap (None: the global one, which it can
    # only tighten) and what each member may spend (None: no cap of their own).
    monthly_model_max_cost: Mapped[Decimal | None] = mapped_column(Numeric(12, 6))
    member_monthly_model_max_cost: Mapped[Decimal | None] = mapped_column(
        Numeric(12, 6)
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class CompanyMember(Base):
    __tablename__ = "company_members"
    __table_args__ = (
        UniqueConstraint("user_id", name="uq_company_members_user"),
        CheckConstraint("monthly_model_max_cost >= 0", name="monthly_cap"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    role: Mapped[str] = mapped_column(String(20), nullable=False, default="analyst")
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="approved", server_default="approved"
    )
    # W4-3: replaces the company's member cap for this one; 0 allows no calls.
    monthly_model_max_cost: Mapped[Decimal | None] = mapped_column(Numeric(12, 6))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class CompanyInvitation(Base):
    """A non-enumerable registration code issued by one company."""

    __tablename__ = "company_invitations"

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True
    )
    code_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    created_by_user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    max_uses: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    used_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class MembershipApplication(Base):
    """One account's only allowed route into its designated company."""

    __tablename__ = "membership_applications"
    __table_args__ = (
        UniqueConstraint("user_id", name="uq_membership_applications_user"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True
    )
    invitation_id: Mapped[int] = mapped_column(
        ForeignKey("company_invitations.id", ondelete="RESTRICT"), nullable=False
    )
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="pending", server_default="pending"
    )
    reviewed_by_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=True
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class PlatformDataConnection(Base):
    """A business database the platform registered for exactly one company (A11b).

    Only operators create these; tenants pick one of their own and never supply an
    address or a way to read a secret.
    """

    __tablename__ = "platform_data_connections"
    __table_args__ = (UniqueConstraint("company_id", "name"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    host: Mapped[str] = mapped_column(String(255), nullable=False)
    port: Mapped[int] = mapped_column(Integer, nullable=False)
    database: Mapped[str] = mapped_column(String(63), nullable=False)
    username: Mapped[str] = mapped_column(String(63), nullable=False)
    schema_name: Mapped[str] = mapped_column(
        String(63), nullable=False, default="public"
    )
    # "env:NAME"; the scheme leaves room for a secret manager later.
    credential_ref: Mapped[str] = mapped_column(String(130), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    created_by_operator: Mapped[str] = mapped_column(String(120), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class BusinessDataSource(Base):
    __tablename__ = "business_data_sources"
    # Target of schema_snapshots' same-company foreign key (P0-c).
    __table_args__ = (
        UniqueConstraint(
            "company_id", "id", name="uq_business_data_sources_company_id_id"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    dialect: Mapped[str] = mapped_column(
        String(30), nullable=False, default="postgresql"
    )
    connection_config: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    credential_env_var: Mapped[str] = mapped_column(String(120), nullable=False)
    # A11b: connections resolve only through this; connection_config and
    # credential_env_var stay one release for rollback and are no longer read.
    connection_id: Mapped[int | None] = mapped_column(
        ForeignKey("platform_data_connections.id"),
        nullable=True,
        index=True,
    )
    connection: Mapped[PlatformDataConnection | None] = relationship()
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="pending")
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    active_schema_snapshot_id: Mapped[int | None] = mapped_column(
        ForeignKey("schema_snapshots.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class SchemaSnapshot(Base):
    __tablename__ = "schema_snapshots"
    # Foreign-key checks ignore RLS; this keeps a snapshot on its own company's source.
    __table_args__ = (
        ForeignKeyConstraint(
            ["company_id", "data_source_id"],
            ["business_data_sources.company_id", "business_data_sources.id"],
            name="fk_schema_snapshots_source_same_company",
            ondelete="CASCADE",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(
        ForeignKey(
            "companies.id", ondelete="CASCADE", name="fk_schema_snapshots_company_id"
        ),
        nullable=False,
        index=True,
    )
    data_source_id: Mapped[int] = mapped_column(
        ForeignKey("business_data_sources.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    catalog: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    discovered_by_user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
