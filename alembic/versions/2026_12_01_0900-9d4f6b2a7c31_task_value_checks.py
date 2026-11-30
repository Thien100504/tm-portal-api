"""CHECK constraints on tasks.status, priority and type

The board, filters and automation only know these values; the API schemas
check them, the database now refuses anything else too.

Revision ID: 9d4f6b2a7c31
Revises: 8c2b5e7f3a14
Create Date: 2026-12-01 09:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "9d4f6b2a7c31"
down_revision: str | None = "8c2b5e7f3a14"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CHECKS = {
    "ck_tasks_status": "status IN ('todo', 'in_progress', 'review', 'done')",
    "ck_tasks_priority": "priority IN ('low', 'medium', 'high')",
    "ck_tasks_type": "type IN ('story', 'task', 'bug')",
}


def upgrade() -> None:
    # a value outside the sets (none on the production server on 2026-11-30)
    # would make this fail instead of being silently rewritten
    for name, condition in CHECKS.items():
        op.create_check_constraint(name, "tasks", condition)


def downgrade() -> None:
    for name in CHECKS:
        op.drop_constraint(name, "tasks", type_="check")
