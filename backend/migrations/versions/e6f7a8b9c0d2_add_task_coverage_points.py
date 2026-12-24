"""Add task_coverage_points (W1-2a, decision 42).

One row per point of the question and source: what the evidence was when the
result was saved.  Same RLS as conversation_summaries.  New table only, no
backfill: a task without rows has no computed coverage.

Downgrade drops the table with its rows; no other table reads them.

Revision ID: e6f7a8b9c0d2
Revises: d5e6f7a8b9c1
"""

import sqlalchemy as sa
from alembic import op

revision = "e6f7a8b9c0d2"
down_revision = "d5e6f7a8b9c1"
branch_labels = None
depends_on = None

_SCOPE = "NULLIF(current_setting('app.company_id', true), '')::integer"


def upgrade() -> None:
    op.create_table(
        "task_coverage_points",
        sa.Column(
            "task_id",
            sa.Integer(),
            sa.ForeignKey("analysis_tasks.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("position", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("source", sa.String(length=20), primary_key=True),
        sa.Column(
            "company_id",
            sa.Integer(),
            sa.ForeignKey("companies.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column("point", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("reason_code", sa.String(length=80), nullable=True),
        sa.CheckConstraint("position >= 0", name="position_non_negative"),
        sa.CheckConstraint("source IN ('data', 'knowledge')", name="source_values"),
        sa.CheckConstraint(
            "status IN ('evidence', 'confirmed_none', 'insufficient', 'unavailable')",
            name="status_values",
        ),
    )
    op.execute("ALTER TABLE task_coverage_points ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE task_coverage_points FORCE ROW LEVEL SECURITY")
    op.execute(
        f"""
        CREATE POLICY task_coverage_points_tenant_scope ON task_coverage_points
        USING (company_id = {_SCOPE})
        WITH CHECK (company_id = {_SCOPE})
        """
    )


def downgrade() -> None:
    op.execute("DROP POLICY task_coverage_points_tenant_scope ON task_coverage_points")
    op.drop_table("task_coverage_points")
