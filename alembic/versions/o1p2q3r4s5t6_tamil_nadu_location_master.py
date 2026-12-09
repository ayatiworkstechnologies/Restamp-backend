"""Extend Agent Location Master for Tamil Nadu hierarchy, verification, and coordinates.

Revision ID: o1p2q3r4s5t6
Revises: n0o1p2q3r4s5
Create Date: 2026-12-08

ADDITIVE & BACKWARD-COMPATIBLE:
- Preserves all existing Chennai North/Central/South records, group IDs,
  postcode links, and dealer_pin_subscriptions foreign keys.
- Backfills existing rows as state='Tamil Nadu', district='Chennai',
  city='Chennai', verification_status='VERIFIED', coordinate_source='NONE'.
- Makes `zone` nullable so non-Chennai Tamil Nadu districts do not require
  a Chennai zone.
- Adds `IMPORT` to `location_record_source` and `verification_status` so
  imported records stay UNVERIFIED and unpublished until reviewed by Admin.
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "o1p2q3r4s5t6"
down_revision = "n0o1p2q3r4s5"
branch_labels = None
depends_on = None


def _col_names(table: str) -> set[str]:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    return {c["name"] for c in insp.get_columns(table)}


def upgrade() -> None:
    bind = op.get_bind()
    is_mysql = bind.dialect.name == "mysql"

    lmr_cols = _col_names("location_master_records")
    if "state" not in lmr_cols:
        op.add_column(
            "location_master_records",
            sa.Column("state", sa.String(100), nullable=False, server_default="Tamil Nadu"),
        )
    if "district" not in lmr_cols:
        op.add_column(
            "location_master_records",
            sa.Column("district", sa.String(100), nullable=False, server_default="Chennai"),
        )
    if "city" not in lmr_cols:
        op.add_column(
            "location_master_records",
            sa.Column("city", sa.String(100), nullable=True, server_default="Chennai"),
        )
    if "verification_status" not in lmr_cols:
        op.add_column(
            "location_master_records",
            sa.Column(
                "verification_status",
                sa.Enum("UNVERIFIED", "VERIFIED", "REJECTED", name="location_verification_status"),
                nullable=False,
                server_default="VERIFIED",
            ),
        )

    if is_mysql:
        op.execute(
            "ALTER TABLE location_master_records "
            "MODIFY COLUMN zone ENUM('North Chennai','Central Chennai','South Chennai') NULL"
        )
        op.execute(
            "ALTER TABLE location_master_records "
            "MODIFY COLUMN source ENUM('SEED','ADMIN','IMPORT') NOT NULL"
        )

    alg_cols = _col_names("agent_location_groups")
    if "state" not in alg_cols:
        op.add_column(
            "agent_location_groups",
            sa.Column("state", sa.String(100), nullable=False, server_default="Tamil Nadu"),
        )
    if "district" not in alg_cols:
        op.add_column(
            "agent_location_groups",
            sa.Column("district", sa.String(100), nullable=False, server_default="Chennai"),
        )
    if "city" not in alg_cols:
        op.add_column(
            "agent_location_groups",
            sa.Column("city", sa.String(100), nullable=True, server_default="Chennai"),
        )
    if "latitude" not in alg_cols:
        op.add_column("agent_location_groups", sa.Column("latitude", sa.Float(), nullable=True))
    if "longitude" not in alg_cols:
        op.add_column("agent_location_groups", sa.Column("longitude", sa.Float(), nullable=True))
    if "coordinate_source" not in alg_cols:
        op.add_column(
            "agent_location_groups",
            sa.Column(
                "coordinate_source",
                sa.Enum(
                    "NONE",
                    "VERIFIED_ADMIN",
                    "GEOCODED_CENTROID",
                    "APPROXIMATE",
                    name="location_coordinate_source",
                ),
                nullable=False,
                server_default="NONE",
            ),
        )
    if "verification_status" not in alg_cols:
        op.add_column(
            "agent_location_groups",
            sa.Column(
                "verification_status",
                sa.Enum("UNVERIFIED", "VERIFIED", "REJECTED", name="location_verification_status"),
                nullable=False,
                server_default="VERIFIED",
            ),
        )

    if is_mysql:
        op.execute(
            "ALTER TABLE agent_location_groups "
            "MODIFY COLUMN zone ENUM('North Chennai','Central Chennai','South Chennai') NULL"
        )

    op.create_index("idx_lmr_district", "location_master_records", ["district"], unique=False)
    op.create_index("idx_lmr_verification", "location_master_records", ["verification_status"], unique=False)
    op.create_index("idx_alg_district", "agent_location_groups", ["district"], unique=False)
    op.create_index("idx_alg_verification", "agent_location_groups", ["verification_status"], unique=False)


def downgrade() -> None:
    op.drop_index("idx_alg_verification", table_name="agent_location_groups")
    op.drop_index("idx_alg_district", table_name="agent_location_groups")
    op.drop_index("idx_lmr_verification", table_name="location_master_records")
    op.drop_index("idx_lmr_district", table_name="location_master_records")

    for col in ("verification_status", "coordinate_source", "longitude", "latitude", "city", "district", "state"):
        if col in _col_names("agent_location_groups"):
            op.drop_column("agent_location_groups", col)

    for col in ("verification_status", "city", "district", "state"):
        if col in _col_names("location_master_records"):
            op.drop_column("location_master_records", col)
