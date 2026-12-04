"""Turn on row-level security for the data-source tables (P0-c, audit S04-F02).

platform_data_connections, business_data_sources and schema_snapshots say which
database a company may reach and what its tables look like.  Every code path
already scopes the session first; RLS makes the database the last line, the
same way as the memory tables (a7b8c9d0e1f2).

schema_snapshots had no company_id, so it gets one, backfilled from its source.
A composite foreign key (company_id, data_source_id) keeps a snapshot on a source
of its own company: foreign-key checks ignore RLS, so RLS alone would let a
company attach a snapshot to another company's source id.

The backfill runs before RLS is forced, because FORCE also binds the table owner.

Revision ID: b3d4e5f6a7b8
Revises: a1c2e3f4b5d6
"""

import sqlalchemy as sa
from alembic import op

revision = "b3d4e5f6a7b8"
down_revision = "a1c2e3f4b5d6"
branch_labels = None
depends_on = None

_SCOPE = "NULLIF(current_setting('app.company_id', true), '')::integer"
_TABLES = ("platform_data_connections", "business_data_sources", "schema_snapshots")


def upgrade() -> None:
    op.create_unique_constraint(
        "uq_business_data_sources_company_id_id",
        "business_data_sources",
        ["company_id", "id"],
    )
    op.add_column("schema_snapshots", sa.Column("company_id", sa.Integer()))
    op.execute(
        """
        UPDATE schema_snapshots AS s
        SET company_id = b.company_id
        FROM business_data_sources AS b
        WHERE b.id = s.data_source_id
        """
    )
    op.alter_column("schema_snapshots", "company_id", nullable=False)
    op.create_foreign_key(
        "fk_schema_snapshots_company_id",
        "schema_snapshots",
        "companies",
        ["company_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        "fk_schema_snapshots_source_same_company",
        "schema_snapshots",
        "business_data_sources",
        ["company_id", "data_source_id"],
        ["company_id", "id"],
        ondelete="CASCADE",
    )
    op.create_index(
        "ix_schema_snapshots_company_id", "schema_snapshots", ["company_id"]
    )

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
    op.drop_index("ix_schema_snapshots_company_id", table_name="schema_snapshots")
    op.drop_constraint(
        "fk_schema_snapshots_source_same_company",
        "schema_snapshots",
        type_="foreignkey",
    )
    op.drop_constraint(
        "fk_schema_snapshots_company_id", "schema_snapshots", type_="foreignkey"
    )
    op.drop_column("schema_snapshots", "company_id")
    op.drop_constraint(
        "uq_business_data_sources_company_id_id",
        "business_data_sources",
        type_="unique",
    )
