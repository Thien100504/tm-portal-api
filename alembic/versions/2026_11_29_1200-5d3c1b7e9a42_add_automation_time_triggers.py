"""add automation_time_triggers

Remembers which time-based triggers (task.due_soon, task.overdue, task.stale)
already fired for a task, so the scheduler fires each one once per deadline
(or per period of inactivity for stale).

Revision ID: 5d3c1b7e9a42
Revises: a6c067d40410
Create Date: 2026-11-29 12:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "5d3c1b7e9a42"
down_revision: str | None = "a6c067d40410"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "automation_time_triggers",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("task_id", sa.UUID(), nullable=False),
        sa.Column("trigger_event", sa.String(length=50), nullable=False),
        sa.Column("mark", sa.String(length=64), nullable=False),
        sa.Column(
            "fired_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["task_id"],
            ["tasks.id"],
            name="automation_time_triggers_task_id_fkey",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "task_id",
            "trigger_event",
            "mark",
            name="uq_automation_time_triggers_task_trigger_mark",
        ),
    )
    op.create_index(
        op.f("ix_automation_time_triggers_id"),
        "automation_time_triggers",
        ["id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        op.f("ix_automation_time_triggers_id"), table_name="automation_time_triggers"
    )
    op.drop_table("automation_time_triggers")
