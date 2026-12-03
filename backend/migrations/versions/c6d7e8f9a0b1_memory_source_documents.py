"""Memory source documents (R4 M6).

A memory is derived from a report, so it may not show more than the report's
sources: when it is selected, every document the report cited must still be
visible to the user.  This column records those documents.  NULL means unknown
and the memory is never used (default deny); [] means the report cited none.

Backfill: from the source task's report citations, a citation without a
document_id resolved through its chunk.  No report, or a chunk that no longer
exists, leaves NULL.  analysis_memories and document_chunks force row-level
security, so each company is filled under its own app.company_id.

Revision ID: c6d7e8f9a0b1
Revises: b5c6d7e8f9a0
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "c6d7e8f9a0b1"
down_revision = "b5c6d7e8f9a0"
branch_labels = None
depends_on = None


def _source_ids(conn, citations) -> list[int] | None:
    if not isinstance(citations, list):
        return None
    ids: set[int] = set()
    for citation in citations:
        document_id = citation.get("document_id")
        if document_id is None:
            document_id = conn.execute(
                sa.text("SELECT document_id FROM document_chunks WHERE id = :id"),
                {"id": citation.get("chunk_id")},
            ).scalar()
        if document_id is None:
            return None
        ids.add(int(document_id))
    return sorted(ids)


def upgrade() -> None:
    op.add_column(
        "analysis_memories",
        sa.Column("source_document_ids", postgresql.ARRAY(sa.Integer()), nullable=True),
    )
    conn = op.get_bind()
    for company_id in conn.execute(sa.text("SELECT id FROM companies")).scalars():
        conn.execute(
            sa.text("SELECT set_config('app.company_id', :c, true)"),
            {"c": str(company_id)},
        )
        rows = conn.execute(
            sa.text(
                "SELECT m.id, t.result_data -> 'report' -> 'document_citations' "
                "FROM analysis_memories m JOIN analysis_tasks t "
                "ON t.id = m.source_task_id"
            )
        ).all()
        for memory_id, citations in rows:
            conn.execute(
                sa.text(
                    "UPDATE analysis_memories SET source_document_ids = :ids "
                    "WHERE id = :id"
                ),
                {"ids": _source_ids(conn, citations), "id": memory_id},
            )
    conn.execute(sa.text("SELECT set_config('app.company_id', '', true)"))


def downgrade() -> None:
    op.drop_column("analysis_memories", "source_document_ids")
