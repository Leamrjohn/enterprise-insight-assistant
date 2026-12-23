"""Allow the waiting_user status on tasks and assistant messages.

Decision 42: a run that asked the user something waits for the user.  Expand
only: every existing row, needs_clarification included, keeps its value.
Attempts keep "completed": the attempt itself did finish.

Downgrade turns waiting_user back into needs_clarification, the same state under
its older name, so nothing is lost.

Revision ID: d5e6f7a8b9c1
Revises: b3c4d5e6f7a8
"""

from collections.abc import Sequence

from alembic import op

revision: str = "d5e6f7a8b9c1"
down_revision: str | Sequence[str] | None = "b3c4d5e6f7a8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# (table, final constraint name, statuses before this revision)
_CONSTRAINTS = (
    (
        "analysis_tasks",
        "ck_analysis_tasks_analysistask_status_values",
        "'queued','running','retrying','awaiting_review','completed','partial',"
        "'failed','cancelled','needs_clarification','incomplete'",
    ),
    (
        "conversation_messages",
        "ck_conversation_messages_status_values",
        "'queued','running','awaiting_review','completed','partial','failed',"
        "'cancelled','needs_clarification','incomplete'",
    ),
)


def upgrade() -> None:
    for table, name, statuses in _CONSTRAINTS:
        op.drop_constraint(op.f(name), table, type_="check")
        op.create_check_constraint(
            op.f(name), table, f"status IN ({statuses},'waiting_user')"
        )


def downgrade() -> None:
    for table, name, statuses in _CONSTRAINTS:
        op.execute(
            f"UPDATE {table} SET status = 'needs_clarification' "
            "WHERE status = 'waiting_user'"
        )
        op.drop_constraint(op.f(name), table, type_="check")
        op.create_check_constraint(op.f(name), table, f"status IN ({statuses})")
