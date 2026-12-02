"""unaccent extension for accent-insensitive search

Search boxes (global search, member search, the AI assistant's task search)
match with unaccent(column) ILIKE unaccent(pattern), so "nguyen" finds
"Nguyễn". unaccent ships with Postgres (contrib) and is a trusted extension,
so the database owner can create it without being a superuser.

Revision ID: e2c6a9d4b7f1
Revises: d7a3c5e9f1b4
Create Date: 2026-12-02 22:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "e2c6a9d4b7f1"
down_revision: str | None = "d7a3c5e9f1b4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS unaccent")


def downgrade() -> None:
    # Left in place: it may have been there before this migration (other
    # code or another schema may use it), and keeping it costs nothing.
    pass
