"""Memory keyword index (R4 M4).

Selection used to read every active memory of the user and score each one in
Python.  search_vector holds the jieba words of the confirmed facts (the same
words memory_relevance compares), so the database can hand the scorer only the
memories that share a word with the question.

No backfill: a NULL row stays a candidate (see select_planner_memories) until
the TTL retires it.

Revision ID: d7e8f9a0b1c2
Revises: c6d7e8f9a0b1
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "d7e8f9a0b1c2"
down_revision = "c6d7e8f9a0b1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "analysis_memories",
        sa.Column("search_vector", postgresql.TSVECTOR(), nullable=True),
    )
    op.create_index(
        "ix_analysis_memories_search",
        "analysis_memories",
        ["search_vector"],
        postgresql_using="gin",
    )


def downgrade() -> None:
    op.drop_index("ix_analysis_memories_search", table_name="analysis_memories")
    op.drop_column("analysis_memories", "search_vector")
