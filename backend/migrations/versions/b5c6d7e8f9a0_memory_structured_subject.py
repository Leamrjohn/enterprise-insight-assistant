"""Structured memory subject: metric, entities and period (R4 M5).

The subject key used to be a hash of the question text, so two wordings of the
same question never replaced each other.  These columns hold what the key is now
computed from, so an audit can show why two memories were judged the same
subject.  Nullable, no backfill: old rows only have the question hash and keep
their old key until the TTL retires them.

Revision ID: b5c6d7e8f9a0
Revises: a7b8c9d0e1f2
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "b5c6d7e8f9a0"
down_revision = "a7b8c9d0e1f2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "analysis_memories", sa.Column("subject_metric", sa.String(128), nullable=True)
    )
    op.add_column(
        "analysis_memories",
        sa.Column("subject_entities", postgresql.ARRAY(sa.Text()), nullable=True),
    )
    op.add_column(
        "analysis_memories", sa.Column("period_start", sa.Date(), nullable=True)
    )
    op.add_column(
        "analysis_memories", sa.Column("period_end", sa.Date(), nullable=True)
    )


def downgrade() -> None:
    for column in ("period_end", "period_start", "subject_entities", "subject_metric"):
        op.drop_column("analysis_memories", column)
