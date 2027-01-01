"""Add document_chunks.meta and documents.parse_report (RAG R4).

meta: where a passage_v2 or section_v1 chunk is from (heading path, table rows,
parent).  parse_report: what the parser could not read.  Both are nullable with
no default, so no row is rewritten and older code keeps working.

Downgrade drops both columns and what they hold.  First switch
RAG_RETRIEVAL_POLICY and RAG_INDEX_PASSAGE_V2 back, then restart every service
on the older code, and only then downgrade.

Revision ID: c7d8e9f0a1b2
Revises: c3d4e5f6a7b8
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "c7d8e9f0a1b2"
down_revision = "c3d4e5f6a7b8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("document_chunks", sa.Column("meta", JSONB(), nullable=True))
    op.add_column("documents", sa.Column("parse_report", JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("documents", "parse_report")
    op.drop_column("document_chunks", "meta")
