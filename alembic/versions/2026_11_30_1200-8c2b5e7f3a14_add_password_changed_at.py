"""users.password_changed_at: tokens issued before a password reset are refused

Reset by email (and an admin reset) sets it, which signs out every session of
the account. Empty for every existing account: nothing changes for them.

Revision ID: 8c2b5e7f3a14
Revises: 7a4e2c9d1b58
Create Date: 2026-11-30 12:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "8c2b5e7f3a14"
down_revision: str | None = "7a4e2c9d1b58"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("password_changed_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("users", "password_changed_at")
