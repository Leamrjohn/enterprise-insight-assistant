"""Add feedback metadata columns and report_feedback_snapshots table (A2b1).

Revision ID: c3d4e5f6a7b8
Revises: b1c2d3e4f5a6
Create Date: 2026-12-28
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "c3d4e5f6a7b8"
down_revision: str | Sequence[str] | None = "b1c2d3e4f5a6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SNAPSHOT_TABLE = "report_feedback_snapshots"
_SCOPE = "NULLIF(current_setting('app.company_id', true), '')::integer"


def upgrade() -> None:
    op.add_column(
        "report_feedback",
        sa.Column("trace_id", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "report_feedback",
        sa.Column("prompt_set_version", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "report_feedback",
        sa.Column("config_snapshot_hash", sa.String(length=64), nullable=True),
    )
    op.create_index(
        "ix_report_feedback_trace_id",
        "report_feedback",
        ["trace_id"],
    )

    op.create_table(
        _SNAPSHOT_TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("feedback_id", sa.Integer(), nullable=False),
        sa.Column("company_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("conversation_id", sa.Integer(), nullable=True),
        sa.Column("task_id", sa.Integer(), nullable=False),
        sa.Column("trace_id", sa.String(length=64), nullable=True),
        sa.Column(
            "status",
            sa.String(length=16),
            nullable=False,
            server_default="active",
        ),
        sa.Column(
            "snapshot_version",
            sa.Integer(),
            nullable=False,
            server_default="1",
        ),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("undone_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('active', 'undone')",
            name="ck_report_feedback_snapshots_status",
        ),
        sa.ForeignKeyConstraint(
            ["feedback_id"], ["report_feedback.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["company_id"], ["companies.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["conversation_id"], ["conversations.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["task_id"], ["analysis_tasks.id"], ondelete="CASCADE"
        ),
        sa.UniqueConstraint(
            "feedback_id", name="uq_report_feedback_snapshots_feedback_id"
        ),
    )
    op.create_index(
        "ix_report_feedback_snapshots_company_id",
        _SNAPSHOT_TABLE,
        ["company_id"],
    )
    op.create_index(
        "ix_report_feedback_snapshots_user_id",
        _SNAPSHOT_TABLE,
        ["user_id"],
    )
    op.create_index(
        "ix_report_feedback_snapshots_conversation_id",
        _SNAPSHOT_TABLE,
        ["conversation_id"],
    )
    op.create_index(
        "ix_report_feedback_snapshots_task_id",
        _SNAPSHOT_TABLE,
        ["task_id"],
    )
    op.create_index(
        "ix_report_feedback_snapshots_trace_id",
        _SNAPSHOT_TABLE,
        ["trace_id"],
    )
    op.execute(f"ALTER TABLE {_SNAPSHOT_TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {_SNAPSHOT_TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"""
        CREATE POLICY report_feedback_snapshots_tenant_scope
        ON {_SNAPSHOT_TABLE}
        USING (company_id = {_SCOPE})
        WITH CHECK (company_id = {_SCOPE})
        """
    )


def downgrade() -> None:
    op.execute(
        f"DROP POLICY report_feedback_snapshots_tenant_scope ON {_SNAPSHOT_TABLE}"
    )
    op.execute(f"ALTER TABLE {_SNAPSHOT_TABLE} NO FORCE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {_SNAPSHOT_TABLE} DISABLE ROW LEVEL SECURITY")
    op.drop_index("ix_report_feedback_snapshots_trace_id", table_name=_SNAPSHOT_TABLE)
    op.drop_index("ix_report_feedback_snapshots_task_id", table_name=_SNAPSHOT_TABLE)
    op.drop_index(
        "ix_report_feedback_snapshots_conversation_id", table_name=_SNAPSHOT_TABLE
    )
    op.drop_index("ix_report_feedback_snapshots_user_id", table_name=_SNAPSHOT_TABLE)
    op.drop_index(
        "ix_report_feedback_snapshots_company_id", table_name=_SNAPSHOT_TABLE
    )
    op.drop_table(_SNAPSHOT_TABLE)

    op.drop_index("ix_report_feedback_trace_id", table_name="report_feedback")
    op.drop_column("report_feedback", "config_snapshot_hash")
    op.drop_column("report_feedback", "prompt_set_version")
    op.drop_column("report_feedback", "trace_id")
