"""add evaluation dataset_runs and eval_scores tables (P0)

Revision ID: c4d5e6f7a8b9
Revises: b3d4e5f6a7b8
Create Date: 2026-12-07

Note on tenant RLS:
``dataset_runs`` and ``eval_scores`` intentionally do NOT enable company RLS.
They store platform-level evaluation metadata produced across disposable
evaluation tenants (scores, dataset hashes, trace links), contain no customer
business payloads, and are never exposed via tenant-facing API routes.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "c4d5e6f7a8b9"
down_revision: str | Sequence[str] | None = "b3d4e5f6a7b8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "dataset_runs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("run_id", sa.String(length=128), nullable=False),
        sa.Column("dataset_name", sa.String(length=255), nullable=False),
        sa.Column("dataset_version", sa.String(length=64), nullable=False),
        sa.Column("dataset_sha256", sa.String(length=64), nullable=False),
        sa.Column("git_commit", sa.String(length=64), nullable=False),
        sa.Column(
            "git_dirty",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("trace_id", sa.String(length=64), nullable=True),
        sa.Column(
            "status",
            sa.String(length=32),
            nullable=False,
            server_default="running",
        ),
        sa.Column(
            "total_cases",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
        sa.Column(
            "passed_cases",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
        sa.Column("total_cost", sa.Numeric(12, 6), nullable=True),
        sa.Column(
            "summary_json",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "started_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('running', 'completed', 'failed')",
            name="ck_dataset_runs_status",
        ),
        sa.UniqueConstraint("run_id", name="uq_dataset_runs_run_id"),
    )
    op.create_index("ix_dataset_runs_trace_id", "dataset_runs", ["trace_id"])

    op.create_table(
        "eval_scores",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("dataset_run_id", sa.Integer(), nullable=False),
        sa.Column("case_id", sa.String(length=128), nullable=False),
        sa.Column("split", sa.String(length=32), nullable=False),
        sa.Column("group_name", sa.String(length=64), nullable=False),
        sa.Column("task_id", sa.Integer(), nullable=True),
        sa.Column("trace_id", sa.String(length=64), nullable=True),
        sa.Column("score_name", sa.String(length=64), nullable=False),
        sa.Column("score_value", sa.Float(), nullable=False),
        sa.Column("passed", sa.Boolean(), nullable=True),
        sa.Column(
            "source",
            sa.String(length=32),
            nullable=False,
            server_default="deterministic",
        ),
        sa.Column(
            "details_json",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "split IN ('development', 'heldout')",
            name="ck_eval_scores_split",
        ),
        sa.CheckConstraint(
            "source IN ('deterministic', 'llm_judge', 'human')",
            name="ck_eval_scores_source",
        ),
        sa.ForeignKeyConstraint(
            ["dataset_run_id"], ["dataset_runs.id"], ondelete="CASCADE"
        ),
    )
    op.create_index("ix_eval_scores_dataset_run_id", "eval_scores", ["dataset_run_id"])
    op.create_index(
        "ix_eval_scores_run_case", "eval_scores", ["dataset_run_id", "case_id"]
    )
    op.create_index(
        "ix_eval_scores_run_score", "eval_scores", ["dataset_run_id", "score_name"]
    )
    op.create_index("ix_eval_scores_trace_id", "eval_scores", ["trace_id"])


def downgrade() -> None:
    op.drop_index("ix_eval_scores_trace_id", table_name="eval_scores")
    op.drop_index("ix_eval_scores_run_score", table_name="eval_scores")
    op.drop_index("ix_eval_scores_run_case", table_name="eval_scores")
    op.drop_index("ix_eval_scores_dataset_run_id", table_name="eval_scores")
    op.drop_table("eval_scores")
    op.drop_index("ix_dataset_runs_trace_id", table_name="dataset_runs")
    op.drop_table("dataset_runs")
