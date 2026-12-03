"""Company glossary terms: semantic memory (R4 M8a).

What a company means by its words ("回款" counts which receipts, "传控" is
"传动控制"), written by administrators and usable only once approved.  Rows are
versions and are never edited in place: a change is a new draft, and approving it
retires the version it replaces, so who wrote and who approved each meaning
stays on its row.  At most one approved version per term (partial unique index).
No model or document can write here.  Row-level security keeps a company to its
own terms.

Revision ID: a1c2e3f4b5d6
Revises: f9a0b1c2d3e4
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "a1c2e3f4b5d6"
down_revision = "f9a0b1c2d3e4"
branch_labels = None
depends_on = None

_SCOPE = "NULLIF(current_setting('app.company_id', true), '')::integer"


def _user(name: str) -> sa.Column:
    return sa.Column(
        name,
        sa.Integer(),
        sa.ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )


def upgrade() -> None:
    op.create_table(
        "company_glossary_terms",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "company_id",
            sa.Integer(),
            sa.ForeignKey("companies.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column("term", sa.String(128), nullable=False),
        sa.Column(
            "aliases", postgresql.ARRAY(sa.Text()), nullable=False, server_default="{}"
        ),
        sa.Column("definition", sa.Text(), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("metric_definition_ref", sa.String(128), nullable=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="draft"),
        sa.Column("version", sa.Integer(), nullable=False),
        _user("created_by"),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        _user("approved_by"),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        _user("retired_by"),
        sa.Column("retired_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("company_id", "term", "version"),
        sa.CheckConstraint(
            "status IN ('draft', 'approved', 'retired')", name="status_values"
        ),
        sa.CheckConstraint("kind IN ('metric', 'entity', 'rule')", name="kind_values"),
        sa.CheckConstraint("version >= 1", name="version_positive"),
        sa.CheckConstraint(
            "status <> 'approved' OR approved_at IS NOT NULL", name="approved_has_time"
        ),
    )
    op.create_index(
        "uq_company_glossary_terms_one_approved",
        "company_glossary_terms",
        ["company_id", "term"],
        unique=True,
        postgresql_where=sa.text("status = 'approved'"),
    )
    op.execute("ALTER TABLE company_glossary_terms ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE company_glossary_terms FORCE ROW LEVEL SECURITY")
    op.execute(
        f"""
        CREATE POLICY company_glossary_terms_tenant_scope ON company_glossary_terms
        USING (company_id = {_SCOPE})
        WITH CHECK (company_id = {_SCOPE})
        """
    )


def downgrade() -> None:
    op.execute(
        "DROP POLICY company_glossary_terms_tenant_scope ON company_glossary_terms"
    )
    op.drop_table("company_glossary_terms")
