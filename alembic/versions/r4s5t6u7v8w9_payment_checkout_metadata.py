"""Add nullable checkout_metadata JSON column to payments for CCAvenue Phase 2.

Revision ID: r4s5t6u7v8w9
Revises: q3r4s5t6u7v8
Create Date: 2026-12-09

ADDITIVE ONLY:
- Adds nullable `checkout_metadata` JSON column to `payments` so server-validated
  agent/dealer PIN selections and pricing snapshots persist on our own row
  without relying on CCAvenue `merchant_param` length limits.
- Existing Razorpay, Demo, Bypass, and Simulated rows keep `NULL` and are
  completely unaffected.
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "r4s5t6u7v8w9"
down_revision = "q3r4s5t6u7v8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("payments", sa.Column("checkout_metadata", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("payments", "checkout_metadata")
