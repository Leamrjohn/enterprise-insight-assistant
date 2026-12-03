"""Memory recorded-time end (R4 M12, bitemporal).

A memory has two timelines.  Business time: what period the fact is about
(period_start/period_end, business_valid_until).  Recorded time: from when the
system believed it (created_at) until it stopped (recorded_until: superseded,
flagged, revoked or deleted).  Without the end, "what could the Planner see on
12-02 at noon?" had no answer.

Backfill from the audit trail: walk each inactive memory's events; the end is
when it last left active.  No event: deleted_at, else created_at (the safe
answer: never believed).  Both tables force row-level security, so each company
is filled under its own app.company_id.

Revision ID: f9a0b1c2d3e4
Revises: d7e8f9a0b1c2
"""

import sqlalchemy as sa
from alembic import op

revision = "f9a0b1c2d3e4"
down_revision = "d7e8f9a0b1c2"
branch_labels = None
depends_on = None

_LEAVING = {
    "superseded",
    "flagged",
    "forgotten",
    "write_undone",
    "review_revoke",
    "review_replace",
    "soft_deleted",
}
_RETURNING = {"restored", "review_restore"}


def upgrade() -> None:
    op.add_column(
        "analysis_memories",
        sa.Column("recorded_until", sa.DateTime(timezone=True), nullable=True),
    )
    conn = op.get_bind()
    for company_id in conn.execute(sa.text("SELECT id FROM companies")).scalars():
        conn.execute(
            sa.text("SELECT set_config('app.company_id', :c, true)"),
            {"c": str(company_id)},
        )
        memories = conn.execute(
            sa.text(
                "SELECT id, created_at, deleted_at FROM analysis_memories "
                "WHERE status <> 'active'"
            )
        ).all()
        for memory_id, created_at, deleted_at in memories:
            until = None
            for action, at in conn.execute(
                sa.text(
                    "SELECT action, created_at FROM memory_audit_events "
                    "WHERE original_memory_id = :id ORDER BY created_at, id"
                ),
                {"id": memory_id},
            ):
                if action in _LEAVING and until is None:
                    until = at
                elif action in _RETURNING:
                    until = None
            conn.execute(
                sa.text(
                    "UPDATE analysis_memories SET recorded_until = :u WHERE id = :id"
                ),
                {"u": until or deleted_at or created_at, "id": memory_id},
            )
    conn.execute(sa.text("SELECT set_config('app.company_id', '', true)"))


def downgrade() -> None:
    op.drop_column("analysis_memories", "recorded_until")
