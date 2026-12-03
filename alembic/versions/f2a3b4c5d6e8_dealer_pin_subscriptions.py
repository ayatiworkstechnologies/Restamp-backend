"""Independent per-PIN dealer subscription records and purchase history.

Creates ``dealer_pin_subscriptions`` so each purchased PIN code keeps its own
purchase timestamp, duration (30 / 60 days), unit price snapshot, and expiry
timestamp independently of other PIN codes, while retaining expired history.

Backfills existing active PIN-plan subscriptions safely from ``subscriptions``
and ``broker_postcode_access_current`` joined against ``agent_location_groups``
without modifying or deleting any existing records.

Revision ID: f2a3b4c5d6e8
Revises: e1f2a3b4c5d6
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

revision = "f2a3b4c5d6e8"
down_revision = "e1f2a3b4c5d6"
branch_labels = None
depends_on = None

UBIG = mysql.BIGINT(unsigned=True)


def upgrade() -> None:
    op.create_table(
        "dealer_pin_subscriptions",
        sa.Column("id", UBIG, primary_key=True, autoincrement=True),
        sa.Column(
            "user_id",
            UBIG,
            sa.ForeignKey("users.id", ondelete="CASCADE", onupdate="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "group_id",
            UBIG,
            sa.ForeignKey("agent_location_groups.id", ondelete="RESTRICT", onupdate="CASCADE"),
            nullable=False,
        ),
        sa.Column("pincode", sa.String(6), nullable=False),
        sa.Column(
            "subscription_id",
            UBIG,
            sa.ForeignKey("subscriptions.id", ondelete="CASCADE", onupdate="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "payment_id",
            UBIG,
            sa.ForeignKey("payments.id", ondelete="RESTRICT", onupdate="CASCADE"),
            nullable=False,
        ),
        sa.Column("duration_days", sa.Integer, nullable=False),
        sa.Column("unit_price_paise", sa.BigInteger, nullable=False),
        sa.Column("purchased_at", sa.DateTime, nullable=False),
        sa.Column("expires_at", sa.DateTime, nullable=False),
        sa.Column("revoked_at", sa.DateTime, nullable=True),
        sa.Column("created_at", sa.DateTime, server_default=sa.func.current_timestamp(), nullable=False),
        sa.UniqueConstraint("payment_id", "group_id", name="uk_dps_payment_group"),
    )
    op.create_index("idx_dps_user_pin_exp", "dealer_pin_subscriptions", ["user_id", "pincode", "expires_at"])
    op.create_index("idx_dps_user_group_exp", "dealer_pin_subscriptions", ["user_id", "group_id", "expires_at"])
    op.create_index("idx_dps_subscription_id", "dealer_pin_subscriptions", ["subscription_id"])

    conn = op.get_bind()
    conn.execute(
        sa.text(
            """
            INSERT INTO dealer_pin_subscriptions (
                user_id,
                group_id,
                pincode,
                subscription_id,
                payment_id,
                duration_days,
                unit_price_paise,
                purchased_at,
                expires_at
            )
            SELECT
                s.user_id,
                alg.id,
                alg.pincode,
                s.id,
                s.payment_id,
                COALESCE(s.duration_days, p.duration_days, 30),
                COALESCE(s.unit_price_paise, p.price_paise, 20000),
                s.start_date,
                COALESCE(bp.expires_at, s.end_date, DATE_ADD(s.start_date, INTERVAL COALESCE(s.duration_days, p.duration_days, 30) DAY))
            FROM subscriptions s
            JOIN plans p ON p.id = s.plan_id
            JOIN broker_postcode_access_current bp ON bp.broker_user_id = s.user_id
            JOIN agent_location_groups alg ON alg.postcode_id = bp.postcode_id
            WHERE p.code IN ('RESTAMP_AGENT_PIN_30', 'RESTAMP_AGENT_PIN_60')
              AND s.status = 'ACTIVE'
              AND NOT EXISTS (
                  SELECT 1 FROM dealer_pin_subscriptions dps
                  WHERE dps.payment_id = s.payment_id AND dps.group_id = alg.id
              )
            """
        )
    )


def downgrade() -> None:
    op.drop_table("dealer_pin_subscriptions")
