"""Add saved_reports and report_feedback (T11c).

The first two write tools land here: a user's saved copy of a finished report
and their feedback on one.  Each row names the write_operation that made it,
so an undo finds exactly its own row; undo sets deleted_at (soft delete).
RLS keeps a company to its own rows.  New tables only, no backfill.

Revision ID: d2e3f4a5b6c7
Revises: c1d2e3f4a5b6
"""

import sqlalchemy as sa
from alembic import op

revision = "d2e3f4a5b6c7"
down_revision = "c1d2e3f4a5b6"
branch_labels = None
depends_on = None

_SCOPE = "NULLIF(current_setting('app.company_id', true), '')::integer"


def _common() -> list[sa.Column]:
    return [
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "company_id",
            sa.Integer(),
            sa.ForeignKey("companies.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column(
            "user_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "task_id",
            sa.Integer(),
            sa.ForeignKey("analysis_tasks.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "write_operation_id",
            sa.Integer(),
            sa.ForeignKey("write_operations.id", ondelete="SET NULL"),
            nullable=True,
            unique=True,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    ]


def _tenant_scoped(table: str) -> None:
    op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"""
        CREATE POLICY {table}_tenant_scope ON {table}
        USING (company_id = {_SCOPE})
        WITH CHECK (company_id = {_SCOPE})
        """
    )


def upgrade() -> None:
    op.create_table(
        "saved_reports",
        *_common(),
        sa.Column("title", sa.String(100), nullable=False),
    )
    # One live save per user and report; a deleted one may be saved again.
    op.create_index(
        "uq_saved_reports_live",
        "saved_reports",
        ["user_id", "task_id"],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
    _tenant_scoped("saved_reports")
    op.create_table(
        "report_feedback",
        *_common(),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("comment", sa.Text(), nullable=False, server_default=""),
        sa.CheckConstraint(
            "kind IN ('useful', 'wrong_number', 'wrong_citation', 'other')",
            name="kind_known",
        ),
    )
    _tenant_scoped("report_feedback")


def downgrade() -> None:
    for table in ("report_feedback", "saved_reports"):
        op.execute(f"DROP POLICY {table}_tenant_scope ON {table}")
        op.drop_table(table)
