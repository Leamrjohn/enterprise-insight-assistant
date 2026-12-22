"""Allow the incomplete status on tasks, attempts and assistant messages.

Decision 42 step 2a-1: a run that ended without delivering a report or answer
is "incomplete" instead of "partial".  Expand only: every existing row keeps
its value.

Downgrade is lossy: incomplete rows become partial again, which is how the
older code showed them.

Revision ID: b3c4d5e6f7a8
Revises: a2b3c4d5e6f7
"""

from collections.abc import Sequence

from alembic import op

revision: str = "b3c4d5e6f7a8"
down_revision: str | Sequence[str] | None = "a2b3c4d5e6f7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# (table, final constraint name, statuses before this revision)
_CONSTRAINTS = (
    (
        "analysis_tasks",
        "ck_analysis_tasks_analysistask_status_values",
        "'queued','running','retrying','awaiting_review','completed','partial',"
        "'failed','cancelled','needs_clarification'",
    ),
    (
        "task_execution_attempts",
        "ck_task_execution_attempts_task_execution_attempt_status_values",
        "'running','retrying','completed','partial','failed','cancelled',"
        "'expired','superseded'",
    ),
    (
        "conversation_messages",
        "ck_conversation_messages_status_values",
        "'queued','running','awaiting_review','completed','partial','failed',"
        "'cancelled','needs_clarification'",
    ),
)


def upgrade() -> None:
    for table, name, statuses in _CONSTRAINTS:
        op.drop_constraint(op.f(name), table, type_="check")
        op.create_check_constraint(
            op.f(name), table, f"status IN ({statuses},'incomplete')"
        )


def downgrade() -> None:
    for table, name, statuses in _CONSTRAINTS:
        op.execute(
            f"UPDATE {table} SET status = 'partial' WHERE status = 'incomplete'"
        )
        op.drop_constraint(op.f(name), table, type_="check")
        op.create_check_constraint(op.f(name), table, f"status IN ({statuses})")
