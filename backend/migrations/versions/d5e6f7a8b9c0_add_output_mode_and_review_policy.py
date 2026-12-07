"""add users.default_output_mode and companies.review_policy (P0.5)

Revision ID: d5e6f7a8b9c0
Revises: c4d5e6f7a8b9
Create Date: 2026-12-07

Existing rows default to 'auto', which keeps today's behaviour.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d5e6f7a8b9c0"
down_revision: str | Sequence[str] | None = "c4d5e6f7a8b9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column(
            "default_output_mode",
            sa.String(length=10),
            nullable=False,
            server_default="auto",
        ),
    )
    op.create_check_constraint(
        "ck_users_default_output_mode",
        "users",
        "default_output_mode IN ('auto', 'answer', 'report')",
    )
    op.add_column(
        "companies",
        sa.Column(
            "review_policy", sa.String(length=10), nullable=False, server_default="auto"
        ),
    )
    op.create_check_constraint(
        "ck_companies_review_policy",
        "companies",
        "review_policy IN ('off', 'auto', 'strict')",
    )


def downgrade() -> None:
    op.drop_constraint("ck_companies_review_policy", "companies", type_="check")
    op.drop_column("companies", "review_policy")
    op.drop_constraint("ck_users_default_output_mode", "users", type_="check")
    op.drop_column("users", "default_output_mode")
