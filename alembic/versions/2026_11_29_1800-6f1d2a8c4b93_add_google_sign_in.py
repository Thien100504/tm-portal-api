"""sign in with Google: users.google_sub, password optional

An account created through Google has no password until the user sets one, so
password_hash becomes nullable. google_sub is Google's stable account id.

Downgrade gives each password-less account an unusable password (the hash of a
random secret nobody knows), so the old non-null rule holds again and the old
code refuses password sign-in for them instead of failing.

Revision ID: 6f1d2a8c4b93
Revises: 3e9a7c51f0b2
Create Date: 2026-11-29 18:00:00
"""

import secrets
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "6f1d2a8c4b93"
down_revision: str | None = "3e9a7c51f0b2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("users", sa.Column("google_sub", sa.String(), nullable=True))
    op.create_index("ix_users_google_sub", "users", ["google_sub"], unique=True)
    op.alter_column("users", "password_hash", existing_type=sa.String(), nullable=True)


def downgrade() -> None:
    from passlib.context import CryptContext

    unusable = CryptContext(schemes=["bcrypt"]).hash(secrets.token_urlsafe(32))
    op.get_bind().execute(
        sa.text("UPDATE users SET password_hash = :h WHERE password_hash IS NULL"),
        {"h": unusable},
    )
    op.alter_column("users", "password_hash", existing_type=sa.String(), nullable=False)
    op.drop_index("ix_users_google_sub", table_name="users")
    op.drop_column("users", "google_sub")
