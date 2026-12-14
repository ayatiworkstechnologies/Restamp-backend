"""Add users.deleted_at and account_deletion_requests table.

Revision ID: a3b4c5d6e7f8
Revises: z2a3b4c5d6e7
Create Date: 2026-12-14
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

revision = "a3b4c5d6e7f8"
down_revision = "z2a3b4c5d6e7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("deleted_at", sa.DateTime(), nullable=True))

    op.create_table(
        "account_deletion_requests",
        sa.Column("id", mysql.BIGINT(unsigned=True), primary_key=True, autoincrement=True, nullable=False),
        sa.Column("request_ref", sa.String(40), nullable=False, unique=True),
        sa.Column(
            "user_id",
            mysql.BIGINT(unsigned=True),
            sa.ForeignKey("users.id", ondelete="SET NULL", onupdate="CASCADE"),
            nullable=True,
        ),
        sa.Column("source", sa.Enum("IN_APP", "WEBSITE"), nullable=False),
        sa.Column("channel", sa.Enum("EMAIL_OTP", "PHONE_OTP"), nullable=False),
        sa.Column("target_hash", sa.String(64), nullable=False),
        sa.Column(
            "status",
            sa.Enum("PENDING_VERIFICATION", "PROCESSING", "COMPLETED", "FAILED"),
            nullable=False,
            server_default="PENDING_VERIFICATION",
        ),
        sa.Column("failure_reason", sa.String(255), nullable=True),
        sa.Column("confirmed_at", sa.DateTime(), nullable=True),
        sa.Column("completed_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index("idx_acct_del_user_id", "account_deletion_requests", ["user_id"])
    op.create_index("idx_acct_del_target_status", "account_deletion_requests", ["target_hash", "status"])
    op.create_index("idx_acct_del_created", "account_deletion_requests", ["created_at"])


def downgrade() -> None:
    op.drop_table("account_deletion_requests")
    op.drop_column("users", "deleted_at")
