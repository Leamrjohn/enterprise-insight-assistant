"""Add conversation_message_idempotency_records table for Idempotency-Key.

Revision ID: b1c2d3e4f5a6
Revises: a9b0c1d2e3f5
Create Date: 2026-12-28
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "b1c2d3e4f5a6"
down_revision: str | Sequence[str] | None = "a9b0c1d2e3f5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "conversation_message_idempotency_records"
_SCOPE = "NULLIF(current_setting('app.company_id', true), '')::integer"


def upgrade() -> None:
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("company_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("conversation_id", sa.Integer(), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("request_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("task_id", sa.Integer(), nullable=False),
        sa.Column("user_message_id", sa.Integer(), nullable=False),
        sa.Column("assistant_message_id", sa.Integer(), nullable=False),
        sa.Column(
            "excluded_documents",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "length(btrim(idempotency_key)) BETWEEN 1 AND 128",
            name="ck_conversation_message_idempotency_records_key_length",
        ),
        sa.CheckConstraint(
            "request_fingerprint ~ '^[0-9a-f]{64}$'",
            name="ck_conversation_message_idempotency_records_fingerprint_format",
        ),
        sa.ForeignKeyConstraint(["company_id"], ["companies.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["conversation_id"], ["conversations.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["task_id"], ["analysis_tasks.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["user_message_id"], ["conversation_messages.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["assistant_message_id"], ["conversation_messages.id"], ondelete="CASCADE"
        ),
        sa.UniqueConstraint(
            "company_id",
            "user_id",
            "idempotency_key",
            name="uq_conversation_message_idempotency_scope_key",
        ),
    )
    op.create_index(
        "ix_conversation_message_idempotency_records_user_id",
        _TABLE,
        ["user_id"],
    )
    op.create_index(
        "ix_conversation_message_idempotency_records_conversation_id",
        _TABLE,
        ["conversation_id"],
    )
    op.create_index(
        "ix_conversation_message_idempotency_records_task_id",
        _TABLE,
        ["task_id"],
    )
    op.create_index(
        "ix_conversation_message_idempotency_records_expires_at",
        _TABLE,
        ["expires_at"],
    )
    op.execute(f"ALTER TABLE {_TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {_TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"""
        CREATE POLICY conversation_message_idempotency_records_tenant_scope
        ON {_TABLE}
        USING (company_id = {_SCOPE})
        WITH CHECK (company_id = {_SCOPE})
        """
    )


def downgrade() -> None:
    op.execute(
        "DROP POLICY conversation_message_idempotency_records_tenant_scope ON " + _TABLE
    )
    op.execute(f"ALTER TABLE {_TABLE} NO FORCE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {_TABLE} DISABLE ROW LEVEL SECURITY")
    op.drop_index(
        "ix_conversation_message_idempotency_records_expires_at", table_name=_TABLE
    )
    op.drop_index(
        "ix_conversation_message_idempotency_records_task_id", table_name=_TABLE
    )
    op.drop_index(
        "ix_conversation_message_idempotency_records_conversation_id",
        table_name=_TABLE,
    )
    op.drop_index(
        "ix_conversation_message_idempotency_records_user_id", table_name=_TABLE
    )
    op.drop_table(_TABLE)
