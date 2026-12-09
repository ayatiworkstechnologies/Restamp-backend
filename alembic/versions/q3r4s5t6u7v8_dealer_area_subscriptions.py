"""Area-based Dealer subscriptions and the India district master.

Revision ID: q3r4s5t6u7v8
Revises: p2q3r4s5t6u7
Create Date: 2026-12-08

ADDITIVE ONLY:
- dealer_area_subscriptions: one paid entitlement per purchased area
  (location_master_records row) per period, linked to its subscription and
  payment. Unique per (payment, area); renewals are new rows.
- dealer_area_checkout_items: the areas of an INITIATED area checkout, so
  verify/webhook activate exactly what was priced.
- district_master: state -> district catalogue Admin selects from. Seeded
  ONLY from districts Restamp already records (the location chain and the
  Location Master); an authoritative India-wide list is loaded separately
  with scripts/import_district_master.py. Nothing is invented here.
- No existing table is altered. dealer_pin_subscriptions, subscriptions,
  payments and the location catalogue are untouched, so legacy PIN
  subscriptions keep their original expiry and stay valid.

downgrade() drops the three new tables. It refuses when any area
subscription exists, so paid history can never be dropped by accident.
"""
from __future__ import annotations

import re

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql


revision = "q3r4s5t6u7v8"
down_revision = "p2q3r4s5t6u7"
branch_labels = None
depends_on = None


def _key(value) -> str:
    # Must match app.services.location_master.name_key.
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


def upgrade() -> None:
    uid = mysql.BIGINT(unsigned=True)
    op.create_table(
        "dealer_area_subscriptions",
        sa.Column("id", uid, primary_key=True, autoincrement=True),
        sa.Column("user_id", uid, sa.ForeignKey("users.id", ondelete="CASCADE", onupdate="CASCADE"), nullable=False),
        sa.Column("record_id", uid, sa.ForeignKey("location_master_records.id", ondelete="RESTRICT", onupdate="CASCADE"), nullable=False),
        sa.Column("group_id", uid, sa.ForeignKey("agent_location_groups.id", ondelete="RESTRICT", onupdate="CASCADE"), nullable=False),
        sa.Column("area_name", sa.String(255), nullable=False),
        sa.Column("pincode", sa.String(6), nullable=False),
        sa.Column("state", sa.String(100), nullable=False),
        sa.Column("district", sa.String(100), nullable=False),
        sa.Column("subscription_id", uid, sa.ForeignKey("subscriptions.id", ondelete="RESTRICT", onupdate="CASCADE"), nullable=False),
        sa.Column("payment_id", uid, sa.ForeignKey("payments.id", ondelete="RESTRICT", onupdate="CASCADE"), nullable=False),
        sa.Column("duration_days", sa.Integer(), nullable=False),
        sa.Column("unit_price_paise", sa.BigInteger(), nullable=False),
        sa.Column("purchased_at", sa.DateTime(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("revoked_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.current_timestamp(), nullable=False),
        sa.UniqueConstraint("payment_id", "record_id", name="uk_das_payment_record"),
    )
    op.create_index("idx_das_user_record_exp", "dealer_area_subscriptions", ["user_id", "record_id", "expires_at"])
    op.create_index("idx_das_user_pin_exp", "dealer_area_subscriptions", ["user_id", "pincode", "expires_at"])
    op.create_index("idx_das_subscription", "dealer_area_subscriptions", ["subscription_id"])

    op.create_table(
        "dealer_area_checkout_items",
        sa.Column("id", uid, primary_key=True, autoincrement=True),
        sa.Column("payment_id", uid, sa.ForeignKey("payments.id", ondelete="RESTRICT", onupdate="CASCADE"), nullable=False),
        sa.Column("record_id", uid, sa.ForeignKey("location_master_records.id", ondelete="RESTRICT", onupdate="CASCADE"), nullable=False),
        sa.Column("unit_price_paise", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.current_timestamp(), nullable=False),
        sa.UniqueConstraint("payment_id", "record_id", name="uk_daci_payment_record"),
    )

    op.create_table(
        "district_master",
        sa.Column("id", uid, primary_key=True, autoincrement=True),
        sa.Column("state_id", uid, sa.ForeignKey("states.id", ondelete="RESTRICT", onupdate="CASCADE"), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("name_key", sa.String(100), nullable=False),
        sa.Column("lgd_code", sa.String(20), nullable=True),
        sa.Column("source", sa.String(50), nullable=False, server_default="IMPORT"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.current_timestamp(), nullable=False),
        sa.UniqueConstraint("state_id", "name_key", name="uk_district_master_state_key"),
        sa.UniqueConstraint("lgd_code", name="uq_district_master_lgd_code"),
    )

    bind = op.get_bind()
    states = {str(n).strip().lower(): int(i) for i, n in bind.execute(sa.text("SELECT id, name FROM states"))}
    seen: set[tuple[int, str]] = set()
    rows = list(bind.execute(sa.text(
        "SELECT c.state_id, d.name FROM districts d JOIN cities c ON c.id = d.city_id WHERE c.state_id IS NOT NULL")))
    rows += [
        (states.get(str(s or "").strip().lower()), d)
        for s, d in bind.execute(sa.text("SELECT DISTINCT state, district FROM location_master_records"))
    ]
    for sid, name in rows:
        key = _key(name)
        if sid is None or not key or (int(sid), key) in seen:
            continue
        seen.add((int(sid), key))
        bind.execute(
            sa.text("INSERT INTO district_master (state_id, name, name_key, source) VALUES (:s, :n, :k, 'RESTAMP')"),
            {"s": int(sid), "n": " ".join(str(name).split())[:100], "k": key[:100]},
        )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.execute(sa.text("SELECT COUNT(*) FROM dealer_area_subscriptions")).scalar():
        raise RuntimeError("dealer_area_subscriptions holds paid history; refusing to drop it.")
    op.drop_table("district_master")
    op.drop_table("dealer_area_checkout_items")
    op.drop_index("idx_das_subscription", table_name="dealer_area_subscriptions")
    op.drop_index("idx_das_user_pin_exp", table_name="dealer_area_subscriptions")
    op.drop_index("idx_das_user_record_exp", table_name="dealer_area_subscriptions")
    op.drop_table("dealer_area_subscriptions")
