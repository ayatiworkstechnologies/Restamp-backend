"""Add user_roles table for multi-role user support (BUYER, OWNER, BROKER).

Revision ID: z2a3b4c5d6e7
Revises: y1z2a3b4c5d6
Create Date: 2026-12-13
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

revision = "z2a3b4c5d6e7"
down_revision = "y1z2a3b4c5d6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "user_roles",
        sa.Column("id", mysql.BIGINT(unsigned=True), primary_key=True, autoincrement=True, nullable=False),
        sa.Column(
            "user_id",
            mysql.BIGINT(unsigned=True),
            sa.ForeignKey("users.id", ondelete="CASCADE", onupdate="CASCADE"),
            nullable=False,
        ),
        sa.Column("role", sa.String(32), nullable=False),
        sa.Column("source", sa.String(32), nullable=False, server_default="SYSTEM"),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.current_timestamp(), nullable=False),
        sa.UniqueConstraint("user_id", "role", name="uk_user_roles_user_role"),
    )
    op.create_index("idx_user_roles_user_id", "user_roles", ["user_id"])

    # Backfill from legacy users.poster_type (OWNER / BROKER)
    op.execute(
        """
        INSERT IGNORE INTO user_roles (user_id, role, source)
        SELECT id, poster_type, 'BACKFILL'
        FROM users
        WHERE poster_type IN ('OWNER', 'BROKER')
        """
    )

    # Backfill from earliest role_history per user (initial registered role)
    op.execute(
        """
        INSERT IGNORE INTO user_roles (user_id, role, source)
        SELECT rh.user_id, rh.role, 'BACKFILL'
        FROM role_history rh
        INNER JOIN (
            SELECT user_id, MIN(id) AS first_id
            FROM role_history
            GROUP BY user_id
        ) first_rh ON first_rh.first_id = rh.id
        WHERE rh.role IN ('BUYER', 'OWNER', 'BROKER')
        """
    )

    # Backfill from active/expired paid subscriptions (excluding free buyer tier)
    op.execute(
        """
        INSERT IGNORE INTO user_roles (user_id, role, source)
        SELECT DISTINCT s.user_id, p.role, 'BACKFILL'
        FROM subscriptions s
        INNER JOIN plans p ON p.id = s.plan_id
        WHERE s.status IN ('ACTIVE', 'EXPIRED')
          AND p.role IN ('BUYER', 'OWNER', 'BROKER')
          AND p.code <> 'RESTAMP_BUYER_FREE'
        """
    )

    # Backfill BUYER for users who purchased contact credits
    op.execute(
        """
        INSERT IGNORE INTO user_roles (user_id, role, source)
        SELECT DISTINCT user_id, 'BUYER', 'BACKFILL'
        FROM contact_credit_ledger
        WHERE entry_type = 'PURCHASE'
        """
    )


def downgrade() -> None:
    op.drop_index("idx_user_roles_user_id", table_name="user_roles")
    op.drop_table("user_roles")
