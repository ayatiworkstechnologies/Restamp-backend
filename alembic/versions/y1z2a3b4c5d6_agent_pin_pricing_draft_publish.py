"""Add draft/publish columns to agent_pin_pricing.

Revision ID: y1z2a3b4c5d6
Revises: x0y1z2a3b4c5
Create Date: 2026-12-12
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "y1z2a3b4c5d6"
down_revision = "x0y1z2a3b4c5"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "agent_pin_pricing",
        sa.Column("draft_price_per_pin_paise", sa.BigInteger(), nullable=True),
    )
    op.add_column(
        "agent_pin_pricing",
        sa.Column("has_draft", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column(
        "agent_pin_pricing",
        sa.Column("published_at", sa.DateTime(), nullable=True),
    )
    op.execute("UPDATE agent_pin_pricing SET published_at = COALESCE(updated_at, created_at)")


def downgrade() -> None:
    op.drop_column("agent_pin_pricing", "published_at")
    op.drop_column("agent_pin_pricing", "has_draft")
    op.drop_column("agent_pin_pricing", "draft_price_per_pin_paise")
