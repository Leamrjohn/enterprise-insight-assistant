from datetime import datetime
from typing import TYPE_CHECKING, Any, Optional

from app.core.settings import get_settings
from app.db.base import Base
from app.modules.runtime.tools.registry import default_registry
from app.modules.workflow.lifecycle.model_budget import configured_model_budget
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
from sqlalchemy.orm import Mapped, mapped_column, relationship

if TYPE_CHECKING:
    from app.modules.reviews.models import ReviewRequest
    from app.modules.workflow.audit.events_models import WorkflowEvent
    from app.modules.workflow.audit.model_call import ModelCallRecord
    from app.modules.workflow.audit.tool_call import ToolCallRecord
    from app.modules.workflow.lifecycle.execution_attempt import TaskExecutionAttempt


class AnalysisTask(Base):
    __tablename__ = "analysis_tasks"

    __table_args__ = (
        CheckConstraint(
            "status IN "
            "('queued','running','retrying','awaiting_review','completed','partial','failed','cancelled','needs_clarification','incomplete','waiting_user')",
            name="analysistask_status_values",
        ),
        CheckConstraint(
            "stage IN ('queued','planning','querying_data','retrieving_knowledge',"
            "'composing_report','saving_result','awaiting_review','retrying','completed')",
            name="analysistask_task_stage_values",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    document_id: Mapped[int | None] = mapped_column(
        ForeignKey("documents.id"), nullable=True
    )
    company_id: Mapped[int | None] = mapped_column(
        ForeignKey("companies.id", ondelete="SET NULL"), nullable=True, index=True
    )
    data_source_id: Mapped[int | None] = mapped_column(
        ForeignKey("business_data_sources.id", ondelete="SET NULL"), nullable=True
    )
    schema_snapshot_id: Mapped[int | None] = mapped_column(
        ForeignKey("schema_snapshots.id", ondelete="SET NULL"), nullable=True
    )
    conversation_id: Mapped[int | None] = mapped_column(
        ForeignKey("conversations.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    input_message_id: Mapped[int | None] = mapped_column(
        ForeignKey("conversation_messages.id", ondelete="SET NULL"),
        nullable=True,
        unique=True,
    )
    question: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="queued",
        server_default="queued",
        index=True,
    )
    stage: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="queued",
        server_default="queued",
        index=True,
    )
    attempt_count: Mapped[int] = mapped_column(
        nullable=False,
        default=0,
        server_default="0",
    )
    celery_task_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    request_id: Mapped[str | None] = mapped_column(
        String(128), nullable=True, index=True
    )
    # O1: W3C traceparent of the request that created the task, so the worker
    # continues the same trace.  No content; nullable for older tasks.
    trace_context: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # K4: business configuration frozen at creation (app/core/config/snapshot.py)
    # and the sha256 of its canonical JSON.  Nullable for older tasks.
    config_snapshot: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    config_snapshot_hash: Mapped[str | None] = mapped_column(
        String(64), nullable=True, index=True
    )
    active_execution_id: Mapped[str | None] = mapped_column(
        String(36), nullable=True, index=True
    )
    workflow_policy_snapshot: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=lambda: {"version": "v1", "rollback_version": "v1"},
    )
    workflow_version_override: Mapped[str | None] = mapped_column(String(64))
    model_policy_snapshot: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=lambda: {
            "primary_model": "configured-default",
            "fallback_models": [],
            "require_json": False,
            "allow_tool_calling": False,
            "timeout_seconds": 30,
            "max_output_tokens": 1024,
            "max_attempts": 3,
            "model_pricing": {"version": "unconfigured", "entries": []},
        },
    )
    model_budget_snapshot: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=lambda: configured_model_budget(get_settings()),
    )
    model_budget_usage: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=lambda: {
            "calls": 0,
            "tokens": 0,
            "cost": "0.00",
            "reserved_cost": "0.00",
            "unknown_cost_calls": 0,
            "repairs": 0,
            "calls_by_node": {},
        },
    )
    tool_policy_snapshot: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=lambda: {
            "allowed_tools": list(default_registry().names()),
            "require_company_scope": True,
            "require_frozen_document_scope": True,
            "sql_statement_timeout_ms": 10000,
            "rag_database_timeout_ms": 10000,
        },
    )
    tool_budget_snapshot: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=lambda: {"max_calls": 12, "max_calls_per_tool": 6},
    )
    tool_budget_usage: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=lambda: {"calls": 0, "calls_by_tool": {}}
    )
    error_type: Mapped[str | None] = mapped_column(String(128), nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(nullable=True)
    result_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    result_data: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB,
        nullable=True,
    )
    context_snapshot: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB,
        nullable=True,
    )
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    clarification_status: Mapped[str | None] = mapped_column(
        String(20), nullable=True, index=True
    )
    clarification_missing_fields: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB, nullable=True
    )
    resolved_question: Mapped[str | None] = mapped_column(Text, nullable=True)
    parent_task_id: Mapped[int | None] = mapped_column(
        ForeignKey("analysis_tasks.id", ondelete="SET NULL"), nullable=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    # 自引用关系：parent → children（追问链）
    parent_task: Mapped[Optional["AnalysisTask"]] = relationship(
        "AnalysisTask", remote_side="AnalysisTask.id", back_populates="child_tasks"
    )
    child_tasks: Mapped[list["AnalysisTask"]] = relationship(
        "AnalysisTask", back_populates="parent_task", cascade="all, delete-orphan"
    )
    execution_attempts: Mapped[list["TaskExecutionAttempt"]] = relationship(
        "TaskExecutionAttempt", back_populates="task", cascade="all, delete-orphan"
    )
    model_call_records: Mapped[list["ModelCallRecord"]] = relationship(
        "ModelCallRecord", back_populates="task", cascade="all, delete-orphan"
    )
    review_request: Mapped["ReviewRequest | None"] = relationship(
        "ReviewRequest",
        back_populates="task",
        cascade="all, delete-orphan",
        uselist=False,
    )
    workflow_events: Mapped[list["WorkflowEvent"]] = relationship(
        back_populates="task", cascade="all, delete-orphan"
    )
    tool_call_records: Mapped[list["ToolCallRecord"]] = relationship(
        back_populates="task", cascade="all, delete-orphan"
    )

    @property
    def report(self) -> dict[str, Any] | None:
        """Return the stable, client-facing report without exposing workflow layout."""
        if not isinstance(self.result_data, dict):
            return None
        report = self.result_data.get("report")
        return report if isinstance(report, dict) else None

    @property
    def answer_result(self) -> dict[str, Any] | None:
        """What answer the user got (decision 42); None for older or open tasks."""
        if not isinstance(self.result_data, dict):
            return None
        result = self.result_data.get("answer_result")
        return result if isinstance(result, dict) else None

    @property
    def unfinished_explanation(self) -> dict[str, Any] | None:
        """W4-4: the five-part note for a task that ended without finishing."""
        from app.modules.workflow.lifecycle.explanation import explain_task

        return explain_task(self)

    @property
    def budget_wait(self) -> dict[str, Any] | None:
        """W4-3 (#341): what the user may do with a task that waits for budget."""
        from app.modules.runtime.model_governance import (
            BUDGET_EXTENSION_KEY,
            budget_extensions_left,
        )

        if self.status != "waiting_user" or BUDGET_EXTENSION_KEY not in (
            self.result_data or {}
        ):
            return None
        left = budget_extensions_left(self)
        approval = (self.result_data or {})[BUDGET_EXTENSION_KEY].get("approval")
        return {
            "can_extend": get_settings().task_budget_extension_enabled
            and left > 0
            and approval is None,
            "remaining": left,
            # An admin's answer to a segment over the member's cap, until then.
            "approval_expires_at": approval["expires_at"] if approval else None,
        }

    @property
    def answered_partially(self) -> bool:
        """A finished task with a partial answer: completed since decision 42 step
        2a-2, status partial before it."""
        return self.status == "partial" or (
            self.status == "completed"
            and (self.answer_result or {}).get("kind") == "partial_answer"
        )


class AnalysisTaskDocument(Base):
    __tablename__ = "analysis_task_documents"

    task_id: Mapped[int] = mapped_column(
        ForeignKey("analysis_tasks.id", ondelete="CASCADE"), primary_key=True
    )
    document_id: Mapped[int] = mapped_column(
        ForeignKey("documents.id", ondelete="RESTRICT"), primary_key=True
    )


class AnalysisTaskInputArtifactVersion(Base):
    """An immutable attachment-version scope frozen for one analysis task."""

    __tablename__ = "analysis_task_input_artifact_versions"
    __table_args__ = (
        CheckConstraint("position >= 0", name="position_non_negative"),
        UniqueConstraint("task_id", "position", name="uq_task_input_artifact_position"),
    )

    task_id: Mapped[int] = mapped_column(
        ForeignKey("analysis_tasks.id", ondelete="CASCADE"), primary_key=True
    )
    artifact_version_id: Mapped[int] = mapped_column(
        ForeignKey("input_artifact_versions.id", ondelete="RESTRICT"), primary_key=True
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)


# Relationship targets must be registered even in processes that only import
# AnalysisTask (for example, the isolated workflow test process).
from app.modules.memory.models import AnalysisMemory  # noqa: F401
from app.modules.memory.sources import MemorySource  # noqa: F401
from app.modules.reviews.models import ReviewRequest
from app.modules.workflow.audit.events_models import WorkflowEvent
from app.modules.workflow.audit.model_call import ModelCallRecord
from app.modules.workflow.audit.tool_call import ToolCallRecord
from app.modules.workflow.lifecycle.checkpoint import (
    WorkflowCheckpoint,  # noqa: F401
)
from app.modules.workflow.lifecycle.coverage import TaskCoveragePoint  # noqa: F401
from app.modules.workflow.lifecycle.execution_attempt import (
    TaskExecutionAttempt,
)
