"""add waterfall phases and project methodology

- projects.methodology: kanban (a board), scrum (sprints) or waterfall (phases).
  Existing projects that have sprints become scrum, the others kanban.
- project_phases: the phases of a Waterfall project, run in position order.
- tasks.phase_id: the phase a task belongs to (cleared if the phase is deleted).

Revision ID: 3e9a7c51f0b2
Revises: 8b2f4c6d1e07
Create Date: 2026-11-29 16:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "3e9a7c51f0b2"
down_revision: str | None = "8b2f4c6d1e07"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "project_phases",
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("start_date", sa.Date(), nullable=True),
        sa.Column("end_date", sa.Date(), nullable=True),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name="project_phases_project_id_fkey",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_project_phases_id"), "project_phases", ["id"], unique=False
    )
    op.create_index(
        op.f("ix_project_phases_project_id"),
        "project_phases",
        ["project_id"],
        unique=False,
    )

    op.add_column(
        "projects",
        sa.Column(
            "methodology",
            sa.String(length=20),
            server_default="kanban",
            nullable=False,
        ),
    )
    # projects that already plan with sprints are run as scrum
    op.execute(
        """
        UPDATE projects SET methodology = 'scrum'
        WHERE EXISTS (
            SELECT 1 FROM sprints s WHERE s.project_id = projects.id AND s.is_deleted = false
        )
        """
    )

    op.add_column("tasks", sa.Column("phase_id", sa.UUID(), nullable=True))
    op.create_index(op.f("ix_tasks_phase_id"), "tasks", ["phase_id"], unique=False)
    op.create_foreign_key(
        "tasks_phase_id_fkey",
        "tasks",
        "project_phases",
        ["phase_id"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    op.drop_constraint("tasks_phase_id_fkey", "tasks", type_="foreignkey")
    op.drop_index(op.f("ix_tasks_phase_id"), table_name="tasks")
    op.drop_column("tasks", "phase_id")
    op.drop_column("projects", "methodology")
    op.drop_index(op.f("ix_project_phases_project_id"), table_name="project_phases")
    op.drop_index(op.f("ix_project_phases_id"), table_name="project_phases")
    op.drop_table("project_phases")
