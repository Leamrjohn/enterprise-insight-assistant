"""Add data_suspicions and data_fix_proposals (T14).

The business database stays read-only.  A suspicion is a label on one cell
of a company's business table, read by later tasks as "unconfirmed"; a fix
proposal is an approved, staged change that only the ops script applies.
Both name the write_operation that made them.  RLS keeps a company to its
own rows.  New tables only, no backfill.

Revision ID: f4a5b6c7d8e9
Revises: e3f4a5b6c7d8
"""

import sqlalchemy as sa
from alembic import op

revision = "f4a5b6c7d8e9"
down_revision = "e3f4a5b6c7d8"
branch_labels = None
depends_on = None

_SCOPE = "NULLIF(current_setting('app.company_id', true), '')::integer"


def _cell() -> list[sa.Column]:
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
            "data_source_id",
            sa.Integer(),
            sa.ForeignKey("business_data_sources.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("table_name", sa.String(128), nullable=False),
        sa.Column("key_column", sa.String(128), nullable=False),
        sa.Column("key_value", sa.Text(), nullable=False),
        sa.Column("column_name", sa.String(128), nullable=False),
        sa.Column(
            "write_operation_id",
            sa.Integer(),
            sa.ForeignKey("write_operations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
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
        "data_suspicions",
        *_cell(),
        sa.Column("note", sa.Text(), nullable=False),
        sa.Column("cleared_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_data_suspicions_source", "data_suspicions", ["data_source_id", "table_name"]
    )
    _tenant_scoped("data_suspicions")
    op.create_table(
        "data_fix_proposals",
        *_cell(),
        sa.Column("expected_value", sa.Text(), nullable=True),
        sa.Column("new_value", sa.Text(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column(
            "approved_by_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("applied_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("result_note", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "status IN ('approved', 'cancelled', 'applied', 'stale', 'failed')",
            name="status_known",
        ),
        sa.UniqueConstraint("write_operation_id", name="uq_data_fix_operation"),
    )
    _tenant_scoped("data_fix_proposals")


def downgrade() -> None:
    for table in ("data_fix_proposals", "data_suspicions"):
        op.execute(f"DROP POLICY {table}_tenant_scope ON {table}")
        op.drop_table(table)
