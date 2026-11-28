"""Add documents.retired_at (T11d).

A retired document stays in the table but leaves retrieval, doc_list, a new
task's document scope and the readability checks.  NULL means live; undo
clears it.  No backfill: every existing document is live.

Revision ID: e3f4a5b6c7d8
Revises: d2e3f4a5b6c7
"""

import sqlalchemy as sa
from alembic import op

revision = "e3f4a5b6c7d8"
down_revision = "d2e3f4a5b6c7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "documents", sa.Column("retired_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("documents", "retired_at")
