"""Admin-controlled, district-based Dealer location coverage.

Revision ID: p2q3r4s5t6u7
Revises: o1p2q3r4s5t6
Create Date: 2026-12-08

ADDITIVE ONLY:
- Creates dealer_coverage_states and dealer_coverage_districts (state -> district
  selection, draft ``selected`` + live ``is_active``). There is no PIN-level
  table: PINs are included automatically from the verified, published
  Agent Location Master.
- Backfill keeps today's behaviour: every (state, district) pair that already
  has an agent_location_groups row and whose state name matches a ``states``
  row is inserted selected + active (locally: Tamil Nadu / Chennai). Without
  this, Dealers would see no PINs after the upgrade.
- No existing row is updated or deleted: agent_location_groups ids,
  location_master_records, dealer_pin_subscriptions, subscriptions and
  payments are untouched.

downgrade() drops the two new tables (coverage choices are lost; no other
data is affected).
"""
from __future__ import annotations

import re

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql


revision = "p2q3r4s5t6u7"
down_revision = "o1p2q3r4s5t6"
branch_labels = None
depends_on = None


def _key(value) -> str:
    # Must match app.services.location_master.name_key.
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


def upgrade() -> None:
    uid = mysql.BIGINT(unsigned=True)
    op.create_table(
        "dealer_coverage_states",
        sa.Column("id", uid, primary_key=True, autoincrement=True),
        sa.Column("state_id", uid, sa.ForeignKey("states.id", ondelete="RESTRICT", onupdate="CASCADE"), nullable=False),
        sa.Column("selected", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("published_at", sa.DateTime(), nullable=True),
        sa.Column("updated_by", uid, sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.current_timestamp(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.current_timestamp(), nullable=False),
        sa.UniqueConstraint("state_id", name="uq_dealer_coverage_states_state_id"),
    )
    op.create_table(
        "dealer_coverage_districts",
        sa.Column("id", uid, primary_key=True, autoincrement=True),
        sa.Column("state_id", uid, sa.ForeignKey("states.id", ondelete="RESTRICT", onupdate="CASCADE"), nullable=False),
        sa.Column("district_name", sa.String(100), nullable=False),
        sa.Column("district_key", sa.String(100), nullable=False),
        sa.Column("selected", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("published_at", sa.DateTime(), nullable=True),
        sa.Column("deactivated_at", sa.DateTime(), nullable=True),
        sa.Column("updated_by", uid, sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.current_timestamp(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.current_timestamp(), nullable=False),
        sa.UniqueConstraint("state_id", "district_key", name="uk_dcd_state_district"),
    )
    op.create_index("idx_dcd_active", "dealer_coverage_districts", ["is_active"])

    bind = op.get_bind()
    states = {str(n).strip().lower(): int(i) for i, n in bind.execute(sa.text("SELECT id, name FROM states"))}
    pairs = bind.execute(sa.text("SELECT DISTINCT state, district FROM agent_location_groups")).fetchall()
    seen_states: set[int] = set()
    seen_districts: set[tuple[int, str]] = set()
    for state, district in pairs:
        sid = states.get(str(state or "").strip().lower())
        key = _key(district)
        if sid is None or not key:
            continue
        if sid not in seen_states:
            seen_states.add(sid)
            bind.execute(
                sa.text("INSERT INTO dealer_coverage_states (state_id, selected, is_active, published_at) "
                        "VALUES (:s, 1, 1, UTC_TIMESTAMP())"),
                {"s": sid},
            )
        if (sid, key) not in seen_districts:
            seen_districts.add((sid, key))
            bind.execute(
                sa.text("INSERT INTO dealer_coverage_districts "
                        "(state_id, district_name, district_key, selected, is_active, published_at) "
                        "VALUES (:s, :n, :k, 1, 1, UTC_TIMESTAMP())"),
                {"s": sid, "n": " ".join(str(district).split())[:100], "k": key[:100]},
            )


def downgrade() -> None:
    op.drop_index("idx_dcd_active", table_name="dealer_coverage_districts")
    op.drop_table("dealer_coverage_districts")
    op.drop_table("dealer_coverage_states")
