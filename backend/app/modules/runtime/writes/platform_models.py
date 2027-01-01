"""T11c: what the platform's low-risk write tools store."""

from datetime import datetime
from typing import Any

from app.db.base import Base
from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column


class _WrittenRow:
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    task_id: Mapped[int] = mapped_column(
        ForeignKey("analysis_tasks.id", ondelete="CASCADE"), nullable=False
    )
    # The write that made this row; undo finds its own row by it.
    write_operation_id: Mapped[int | None] = mapped_column(
        ForeignKey("write_operations.id", ondelete="SET NULL"), unique=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class SavedReport(_WrittenRow, Base):
    __tablename__ = "saved_reports"

    title: Mapped[str] = mapped_column(String(100), nullable=False)


class ReportFeedback(_WrittenRow, Base):
    __tablename__ = "report_feedback"

    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    comment: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    trace_id: Mapped[str | None] = mapped_column(String(64), index=True)
    prompt_set_version: Mapped[str | None] = mapped_column(String(64))
    config_snapshot_hash: Mapped[str | None] = mapped_column(String(64))


class ReportFeedbackSnapshot(Base):
    """Sanitized platform-DB snapshot captured alongside a feedback row."""

    __tablename__ = "report_feedback_snapshots"
    __table_args__ = (
        CheckConstraint(
            "status IN ('active', 'undone')",
            name="ck_report_feedback_snapshots_status",
        ),
        UniqueConstraint(
            "feedback_id", name="uq_report_feedback_snapshots_feedback_id"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    feedback_id: Mapped[int] = mapped_column(
        ForeignKey("report_feedback.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    conversation_id: Mapped[int | None] = mapped_column(
        ForeignKey("conversations.id", ondelete="SET NULL"), index=True
    )
    task_id: Mapped[int] = mapped_column(
        ForeignKey("analysis_tasks.id", ondelete="CASCADE"), nullable=False, index=True
    )
    trace_id: Mapped[str | None] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="active", server_default="active"
    )
    snapshot_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    undone_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class _DataCell:
    """T14: one cell of a company's business table, named, never touched here."""

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True
    )
    data_source_id: Mapped[int] = mapped_column(
        ForeignKey("business_data_sources.id", ondelete="CASCADE"), nullable=False
    )
    table_name: Mapped[str] = mapped_column(String(128), nullable=False)
    key_column: Mapped[str] = mapped_column(String(128), nullable=False)
    key_value: Mapped[str] = mapped_column(Text, nullable=False)
    column_name: Mapped[str] = mapped_column(String(128), nullable=False)
    write_operation_id: Mapped[int] = mapped_column(
        ForeignKey("write_operations.id", ondelete="CASCADE"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class DataSuspicion(_DataCell, Base):
    """Open while cleared_at is NULL and the write that made it still stands."""

    __tablename__ = "data_suspicions"

    note: Mapped[str] = mapped_column(Text, nullable=False)
    cleared_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class DataFixProposal(_DataCell, Base):
    """Approved, staged change; only scripts/ops/apply_data_fixes.py applies it."""

    __tablename__ = "data_fix_proposals"

    expected_value: Mapped[str | None] = mapped_column(Text)
    new_value: Mapped[str | None] = mapped_column(Text)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    # approved -> applied | stale | failed (by the script), or cancelled (undo).
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    approved_by_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    result_note: Mapped[str | None] = mapped_column(Text)
