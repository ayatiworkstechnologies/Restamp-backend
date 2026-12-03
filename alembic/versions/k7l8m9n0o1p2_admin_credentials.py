"""Add admin_credentials table for dedicated password-based admin authentication.

Revision ID: k7l8m9n0o1p2
Revises: j6k7l8m9n0o1

Stores per-admin login identifier (username/email), strong password hash,
lockout state, and rotation timestamps separately from customer phone/Google
auth_identities. Foreign-keyed to admin_accounts(user_id) with ON DELETE
CASCADE so revoking an admin automatically removes their admin credentials.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

revision = "k7l8m9n0o1p2"
down_revision = "j6k7l8m9n0o1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if "admin_credentials" not in insp.get_table_names():
        op.create_table(
            "admin_credentials",
            sa.Column(
                "user_id",
                mysql.BIGINT(unsigned=True),
                sa.ForeignKey("admin_accounts.user_id", ondelete="CASCADE", onupdate="CASCADE"),
                primary_key=True,
                nullable=False,
            ),
            sa.Column("username", sa.String(length=191), nullable=False),
            sa.Column("password_hash", sa.String(length=255), nullable=False),
            sa.Column("password_updated_at", sa.DateTime(), nullable=False),
            sa.Column("failed_attempts", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("locked_until", sa.DateTime(), nullable=True),
            sa.Column("last_login_at", sa.DateTime(), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(),
                nullable=False,
                server_default=sa.text("CURRENT_TIMESTAMP"),
            ),
            sa.Column(
                "updated_at",
                mysql.TIMESTAMP(),
                nullable=False,
                server_default=sa.text("CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP"),
            ),
            sa.UniqueConstraint("username", name="uk_admin_credentials_username"),
        )


def downgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if "admin_credentials" in insp.get_table_names():
        op.drop_table("admin_credentials")
