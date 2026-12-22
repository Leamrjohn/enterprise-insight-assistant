"""Recoverable, ordered workflow snapshots for one execution attempt."""

from datetime import datetime
from typing import TYPE_CHECKING, Any

from app.db.base import Base
from sqlalchemy import DateTime, ForeignKey, Integer, String, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

CHECKPOINT_SCHEMA_VERSION = "workflow-checkpoint/v1"
# W1-3b: every version a resume may read; any other is refused.  Before writing a
# new version, add the old one here with its conversion and a real old snapshot
# as a test fixture (codex #2257).
READABLE_CHECKPOINT_VERSIONS = frozenset({CHECKPOINT_SCHEMA_VERSION})

if TYPE_CHECKING:
    from app.modules.workflow.lifecycle.execution_attempt import TaskExecutionAttempt


class WorkflowCheckpoint(Base):
    __tablename__ = "workflow_checkpoints"
    __table_args__ = (
        UniqueConstraint(
            "execution_attempt_id", "sequence", name="uq_workflow_checkpoint_sequence"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    execution_attempt_id: Mapped[int] = mapped_column(
        ForeignKey("task_execution_attempts.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    completed_node: Mapped[str | None] = mapped_column(String(64))
    next_node: Mapped[str | None] = mapped_column(String(64))
    state_patch: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict
    )
    schema_version: Mapped[str] = mapped_column(
        String(64), nullable=False, default=CHECKPOINT_SCHEMA_VERSION
    )
    task_input_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    error_code: Mapped[str | None] = mapped_column(String(128))
    recovery_instruction: Mapped[str | None] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    execution: Mapped["TaskExecutionAttempt"] = relationship(
        "TaskExecutionAttempt",
        back_populates="checkpoints",
        foreign_keys=[execution_attempt_id],
    )


def checkpoint_rejection_reason(
    checkpoint: WorkflowCheckpoint, *, expected_fingerprint: str
) -> str | None:
    """Why this snapshot may not be resumed, or None; every resume path asks here."""
    if checkpoint.schema_version not in READABLE_CHECKPOINT_VERSIONS:
        return "checkpoint_schema_version_incompatible"
    if checkpoint.task_input_fingerprint != expected_fingerprint:
        return "checkpoint_input_contract_changed"
    return None
