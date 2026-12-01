"""tasks.completed_at: when a task was finished

Set when a task moves to done and cleared when it is reopened, so reports can
tell on-time from late work and the burndown no longer guesses from
updated_at. Tasks already done take their last update as the best estimate.

Revision ID: d7a3c5e9f1b4
Revises: c4f9e2a7b8d3
Create Date: 2026-12-02 09:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d7a3c5e9f1b4"
down_revision: str | None = "c4f9e2a7b8d3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "tasks",
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_tasks_completed_at", "tasks", ["completed_at"])
    op.execute(
        "UPDATE tasks SET completed_at = COALESCE(updated_at, created_at) "
        "WHERE status = 'done'"
    )


def downgrade() -> None:
    op.drop_index("ix_tasks_completed_at", table_name="tasks")
    op.drop_column("tasks", "completed_at")
