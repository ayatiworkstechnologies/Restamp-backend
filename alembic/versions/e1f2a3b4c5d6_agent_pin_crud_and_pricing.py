"""Agent PIN Location CRUD (soft-archive / edit) + Configurable Per-PIN Pricing.

Additive only:
- location_master_records: adds is_active (default 1), updated_at, archived_at
  so individual locality rows can be edited, moved across PINs, or archived
  without deleting historical records.
- agent_pin_pricing: admin-managed per-PIN pricing per duration (30 / 60 days),
  seeded with initial defaults (30d: Rs 200 = 20000 paise, 60d: Rs 300 = 30000 paise).
- plans: seeds RESTAMP_AGENT_PIN_30 and RESTAMP_AGENT_PIN_60 catalogue rows if absent.
- subscriptions: adds nullable snapshot columns (pin_count, duration_days,
  unit_price_paise, total_price_paise) so future price edits never alter
  existing purchases.

Revision ID: e1f2a3b4c5d6
Revises: d0f6b2c4e8a3
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

revision = "e1f2a3b4c5d6"
down_revision = "d0f6b2c4e8a3"
branch_labels = None
depends_on = None

UBIG = mysql.BIGINT(unsigned=True)


def upgrade() -> None:
    op.add_column(
        "location_master_records",
        sa.Column("is_active", sa.Boolean, nullable=False, server_default=sa.text("1")),
    )
    op.add_column(
        "location_master_records",
        sa.Column("updated_at", sa.DateTime, nullable=True),
    )
    op.add_column(
        "location_master_records",
        sa.Column("archived_at", sa.DateTime, nullable=True),
    )

    op.create_table(
        "agent_pin_pricing",
        sa.Column("id", UBIG, primary_key=True, autoincrement=True),
        sa.Column("duration_days", sa.Integer, nullable=False),
        sa.Column("price_per_pin_paise", sa.BigInteger, nullable=False),
        sa.Column("is_active", sa.Boolean, nullable=False, server_default=sa.text("1")),
        sa.Column("version", sa.Integer, nullable=False, server_default="1"),
        sa.Column(
            "updated_by_user_id",
            UBIG,
            sa.ForeignKey("users.id", ondelete="SET NULL", onupdate="CASCADE"),
            nullable=True,
        ),
        sa.Column("created_at", sa.DateTime, server_default=sa.func.current_timestamp(), nullable=False),
        sa.Column("updated_at", sa.DateTime, server_default=sa.func.current_timestamp(), nullable=False),
        sa.UniqueConstraint("duration_days", name="uk_app_duration_days"),
    )

    op.add_column("subscriptions", sa.Column("pin_count", sa.Integer, nullable=True))
    op.add_column("subscriptions", sa.Column("duration_days", sa.Integer, nullable=True))
    op.add_column("subscriptions", sa.Column("unit_price_paise", sa.BigInteger, nullable=True))
    op.add_column("subscriptions", sa.Column("total_price_paise", sa.BigInteger, nullable=True))

    conn = op.get_bind()
    for days, paise in ((30, 20000), (60, 30000)):
        exists = conn.execute(
            sa.text("SELECT id FROM agent_pin_pricing WHERE duration_days = :d"),
            {"d": days},
        ).scalar()
        if exists is None:
            conn.execute(
                sa.text(
                    "INSERT INTO agent_pin_pricing (duration_days, price_per_pin_paise, is_active, version) "
                    "VALUES (:d, :p, 1, 1)"
                ),
                {"d": days, "p": paise},
            )

    for code, name, desc, days, paise in (
        ("RESTAMP_AGENT_PIN_30", "Dealer 30-Day PIN Plan", "Per-PIN Chennai coverage for 30 days", 30, 20000),
        ("RESTAMP_AGENT_PIN_60", "Dealer 60-Day PIN Plan", "Per-PIN Chennai coverage for 60 days", 60, 30000),
    ):
        exists = conn.execute(
            sa.text("SELECT id FROM plans WHERE code = :c"),
            {"c": code},
        ).scalar()
        if exists is None:
            conn.execute(
                sa.text(
                    "INSERT INTO plans "
                    "(code, name, description, price_paise, duration_days, status, role, billing_cycle, "
                    "visible, recommended, sort_order, version) "
                    "VALUES (:c, :n, :desc, :p, :d, 'ACTIVE', 'BROKER', 'one_time', 1, 0, 0, 1)"
                ),
                {"c": code, "n": name, "desc": desc, "p": paise, "d": days},
            )


def downgrade() -> None:
    conn = op.get_bind()
    for code in ("RESTAMP_AGENT_PIN_30", "RESTAMP_AGENT_PIN_60"):
        used = conn.execute(
            sa.text(
                "SELECT COUNT(*) FROM subscriptions s JOIN plans p ON p.id = s.plan_id WHERE p.code = :c"
            ),
            {"c": code},
        ).scalar()
        if not used:
            conn.execute(sa.text("DELETE FROM plans WHERE code = :c"), {"c": code})

    for col in ("total_price_paise", "unit_price_paise", "duration_days", "pin_count"):
        op.drop_column("subscriptions", col)
    op.drop_table("agent_pin_pricing")
    for col in ("archived_at", "updated_at", "is_active"):
        op.drop_column("location_master_records", col)
