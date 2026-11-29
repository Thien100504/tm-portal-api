"""assign unassigned tasks of personal workspaces to their owner

A personal workspace is one person (members turned off), and new tasks there
are now assigned to its owner. This gives the existing unassigned tasks the
same owner, so "My tasks", workload and reminders include them. Only when the
owner is a member of the task's project (the same rule as for new tasks).

Downgrade does nothing: which tasks were unassigned before is not recorded,
and an assigned task is valid in every version.

Revision ID: 8b2f4c6d1e07
Revises: 5d3c1b7e9a42
Create Date: 2026-11-29 15:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "8b2f4c6d1e07"
down_revision: str | None = "5d3c1b7e9a42"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # members are off unless the workspace settings turn them on
    op.execute(
        """
        UPDATE tasks AS t
        SET assignee_id = w.owner_id
        FROM projects AS p
        JOIN workspaces AS w ON w.id = p.workspace_id
        WHERE t.project_id = p.id
          AND t.assignee_id IS NULL
          AND w.type = 'personal'
          AND COALESCE(w.settings ->> 'enable_members', 'false') = 'false'
          AND EXISTS (
              SELECT 1 FROM project_members AS pm
              WHERE pm.project_id = p.id
                AND pm.user_id = w.owner_id
                AND pm.is_deleted = false
          )
        """
    )


def downgrade() -> None:
    pass
