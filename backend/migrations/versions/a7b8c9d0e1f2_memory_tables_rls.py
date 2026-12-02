"""Turn on row-level security for the memory tables (R4 M1).

analysis_memories, memory_sources and memory_audit_events already carry a
non-null company_id, and every code path that reads or writes them sets the
tenant scope first.  RLS makes the database the last line: a query that
forgets ``WHERE company_id = ...`` sees only the scoped company, and a session
with no scope sees 0 rows.  No data changes, no backfill.

Revision ID: a7b8c9d0e1f2
Revises: f4a5b6c7d8e9
"""

from alembic import op

revision = "a7b8c9d0e1f2"
down_revision = "f4a5b6c7d8e9"
branch_labels = None
depends_on = None

_SCOPE = "NULLIF(current_setting('app.company_id', true), '')::integer"
_TABLES = ("analysis_memories", "memory_sources", "memory_audit_events")


def upgrade() -> None:
    for table in _TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"""
            CREATE POLICY {table}_tenant_scope ON {table}
            USING (company_id = {_SCOPE})
            WITH CHECK (company_id = {_SCOPE})
            """
        )


def downgrade() -> None:
    for table in reversed(_TABLES):
        op.execute(f"DROP POLICY IF EXISTS {table}_tenant_scope ON {table}")
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
