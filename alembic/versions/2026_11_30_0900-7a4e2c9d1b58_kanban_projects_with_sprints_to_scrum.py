"""Kanban projects that have sprints become Scrum

Sprints now belong to Scrum projects only: a Kanban project is continuous flow
on its board. A Kanban project that already has sprints (made before this rule)
becomes Scrum, so none of its sprints or sprint tasks disappear from view.

Downgrade does nothing: the earlier code shows sprints for Scrum projects too.

Revision ID: 7a4e2c9d1b58
Revises: 6f1d2a8c4b93
Create Date: 2026-11-30 09:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "7a4e2c9d1b58"
down_revision: str | None = "6f1d2a8c4b93"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        UPDATE projects SET methodology = 'scrum'
        WHERE methodology = 'kanban'
          AND EXISTS (SELECT 1 FROM sprints s WHERE s.project_id = projects.id)
        """
    )


def downgrade() -> None:
    pass
