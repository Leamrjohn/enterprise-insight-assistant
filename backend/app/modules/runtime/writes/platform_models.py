"""T11c: what the platform's low-risk write tools store."""

from datetime import datetime

from app.db.base import Base
from sqlalchemy import DateTime, ForeignKey, String, Text, func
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
