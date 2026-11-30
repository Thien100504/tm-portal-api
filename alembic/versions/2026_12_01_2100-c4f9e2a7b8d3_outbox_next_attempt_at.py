"""event_outbox.next_attempt_at: a growing delay for events no queue takes

Only an event no queue is bound for counts an attempt now, and waits
30 s, 1 min, 2 min... up to 1 h before the next one; a broker failure never
counts. Existing rows get NULL: tried at the next dispatch.

Revision ID: c4f9e2a7b8d3
Revises: b3e8d1f4a6c2
Create Date: 2026-12-01 21:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c4f9e2a7b8d3"
down_revision: str | None = "b3e8d1f4a6c2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "event_outbox",
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
    )
    # rows counted by broker failures before this version start again from 0
    op.execute("UPDATE event_outbox SET attempts = 0")


def downgrade() -> None:
    op.drop_column("event_outbox", "next_attempt_at")
