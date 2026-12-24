"""Add model_call_records.idempotency_key and recorded_output (W4-1).

The key names one request of one step, the same in every attempt; the output is
what a rerun of a crashed step reuses instead of paying again.  Nullable, no
backfill: calls without them are never reused.

Revision ID: f8a9b0c1d2e4
Revises: e6f7a8b9c0d2
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "f8a9b0c1d2e4"
down_revision = "e6f7a8b9c0d2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "model_call_records",
        sa.Column("idempotency_key", sa.String(64), nullable=True),
    )
    op.add_column(
        "model_call_records",
        sa.Column("recorded_output", postgresql.JSONB(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("model_call_records", "recorded_output")
    op.drop_column("model_call_records", "idempotency_key")
