"""Platform-level evaluation run and score persistence (P0 Langfuse-aligned contract).

These tables store offline/scoreboard evaluation metadata (``DatasetRun`` and
``EvalScore``), never tenant business records, and are never exposed through
tenant-facing API endpoints.
"""

from datetime import datetime
from decimal import Decimal
from typing import Any

from app.db.base import Base
from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship


class DatasetRun(Base):
    __tablename__ = "dataset_runs"

    __table_args__ = (
        CheckConstraint(
            "status IN ('running', 'completed', 'failed')",
            name="ck_dataset_runs_status",
        ),
        Index("ix_dataset_runs_trace_id", "trace_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    dataset_name: Mapped[str] = mapped_column(String(255), nullable=False)
    dataset_version: Mapped[str] = mapped_column(String(64), nullable=False)
    dataset_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    git_commit: Mapped[str] = mapped_column(String(64), nullable=False)
    git_dirty: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    trace_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="running", server_default="running"
    )
    total_cases: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    passed_cases: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    total_cost: Mapped[Decimal | None] = mapped_column(Numeric(12, 6), nullable=True)
    summary_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    scores: Mapped[list["EvalScore"]] = relationship(
        back_populates="dataset_run",
        cascade="all, delete-orphan",
    )


class EvalScore(Base):
    __tablename__ = "eval_scores"

    __table_args__ = (
        CheckConstraint(
            "split IN ('development', 'heldout')",
            name="ck_eval_scores_split",
        ),
        CheckConstraint(
            "source IN ('deterministic', 'llm_judge', 'human')",
            name="ck_eval_scores_source",
        ),
        Index("ix_eval_scores_dataset_run_id", "dataset_run_id"),
        Index("ix_eval_scores_run_case", "dataset_run_id", "case_id"),
        Index("ix_eval_scores_run_score", "dataset_run_id", "score_name"),
        Index("ix_eval_scores_trace_id", "trace_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    dataset_run_id: Mapped[int] = mapped_column(
        ForeignKey("dataset_runs.id", ondelete="CASCADE"), nullable=False
    )
    case_id: Mapped[str] = mapped_column(String(128), nullable=False)
    split: Mapped[str] = mapped_column(String(32), nullable=False)
    group_name: Mapped[str] = mapped_column(String(64), nullable=False)
    # Kept as an uncoupled reference so deleting disposable evaluation tenants
    # does not wipe historical evaluation scoreboards.
    task_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    trace_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    score_name: Mapped[str] = mapped_column(String(64), nullable=False)
    score_value: Mapped[float] = mapped_column(Float, nullable=False)
    passed: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    source: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="deterministic",
        server_default="deterministic",
    )
    details_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    dataset_run: Mapped[DatasetRun] = relationship(back_populates="scores")
