"""Add analysis_memories.embedding (HNSW) and core_memory_blocks table with RLS (P3-1).

Revision ID: e6f7a8b9c0d1
Revises: d5e6f7a8b9c0
Create Date: 2026-12-07

1. Adds nullable ``embedding vector(384)`` to ``analysis_memories`` and builds a
   partial HNSW cosine index concurrently (``WHERE embedding IS NOT NULL``)
   inside ``autocommit_block()`` so existing rows and live traffic are not
   blocked.
2. Creates ``core_memory_blocks`` for user-scoped Letta-style core memory slots
   (``user_preferences``, ``standing_constraints``, ``domain_notes``) with
   mandatory forced PostgreSQL RLS matching the other memory tables
   (``a7b8c9d0e1f2``).

Note: Pre-existing ``analysis_memories`` rows keep their original 30-day
``expires_at`` and are intentionally NOT backfilled (extending historical data
retention is a privacy policy change); the 365-day archival visibility window
applies only to memories persisted after deployment.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector

revision: str = "e6f7a8b9c0d1"
down_revision: str | Sequence[str] | None = "d5e6f7a8b9c0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SCOPE = "NULLIF(current_setting('app.company_id', true), '')::integer"
_HNSW_INDEX = "ix_analysis_memories_embedding_hnsw"


def upgrade() -> None:
    op.add_column(
        "analysis_memories",
        sa.Column("embedding", Vector(384), nullable=True),
    )
    op.create_table(
        "core_memory_blocks",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "company_id",
            sa.Integer(),
            sa.ForeignKey("companies.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "user_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("block_key", sa.String(length=32), nullable=False),
        sa.Column("content", sa.Text(), nullable=False, server_default=""),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column(
            "updated_by",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint(
            "company_id",
            "user_id",
            "block_key",
            name="uq_core_memory_blocks_company_user_key",
        ),
        sa.CheckConstraint(
            "block_key IN ('user_preferences', 'standing_constraints', 'domain_notes')",
            name="ck_core_memory_blocks_block_key",
        ),
    )
    op.create_index(
        "ix_core_memory_blocks_company_id",
        "core_memory_blocks",
        ["company_id"],
    )
    op.create_index(
        "ix_core_memory_blocks_user_id",
        "core_memory_blocks",
        ["user_id"],
    )
    op.create_index(
        "ix_core_memory_blocks_company_user",
        "core_memory_blocks",
        ["company_id", "user_id"],
    )
    op.execute("ALTER TABLE core_memory_blocks ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE core_memory_blocks FORCE ROW LEVEL SECURITY")
    op.execute(
        f"""
        CREATE POLICY core_memory_blocks_tenant_scope ON core_memory_blocks
        USING (company_id = {_SCOPE})
        WITH CHECK (company_id = {_SCOPE})
        """
    )
    with op.get_context().autocommit_block():
        op.execute(
            f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {_HNSW_INDEX} "
            "ON analysis_memories USING hnsw (embedding vector_cosine_ops) "
            "WHERE embedding IS NOT NULL"
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {_HNSW_INDEX}")
    op.execute(
        "DROP POLICY IF EXISTS core_memory_blocks_tenant_scope ON core_memory_blocks"
    )
    op.execute("ALTER TABLE core_memory_blocks NO FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE core_memory_blocks DISABLE ROW LEVEL SECURITY")
    op.drop_index("ix_core_memory_blocks_company_user", table_name="core_memory_blocks")
    op.drop_index("ix_core_memory_blocks_user_id", table_name="core_memory_blocks")
    op.drop_index("ix_core_memory_blocks_company_id", table_name="core_memory_blocks")
    op.drop_table("core_memory_blocks")
    op.drop_column("analysis_memories", "embedding")
