"""Add monthly model spend caps to companies and company_members (W4-3).

Nullable, no backfill: NULL keeps the global company cap and no member cap.  Read
only while MODEL_SPEND_LAYERS_ENABLED is on.  Downgrade drops the caps owners set.

Revision ID: a9b0c1d2e3f5
Revises: f8a9b0c1d2e4
"""

import sqlalchemy as sa
from alembic import op

revision = "a9b0c1d2e3f5"
down_revision = "f8a9b0c1d2e4"
branch_labels = None
depends_on = None

_CAPS = (
    ("companies", "monthly_model_max_cost", "ck_companies_monthly_cap"),
    ("companies", "member_monthly_model_max_cost", "ck_companies_member_monthly_cap"),
    ("company_members", "monthly_model_max_cost", "ck_company_members_monthly_cap"),
)


def upgrade() -> None:
    for table, column, check in _CAPS:
        op.add_column(table, sa.Column(column, sa.Numeric(12, 6), nullable=True))
        op.create_check_constraint(op.f(check), table, f"{column} >= 0")


def downgrade() -> None:
    for table, column, check in reversed(_CAPS):
        op.drop_constraint(op.f(check), table, type_="check")
        op.drop_column(table, column)
