"""Add user_locations table, global search composite indexes, and seed India district_master.

Revision ID: c5d6e7f8a9b0
Revises: b4c5d6e7f8a9
Create Date: 2026-12-18
"""
from __future__ import annotations

import csv
import os
import re

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

revision = "c5d6e7f8a9b0"
down_revision = "b4c5d6e7f8a9"
branch_labels = None
depends_on = None

_STATE_NAME_ALIASES: dict[str, str] = {
    "pondicherry": "puducherry",
    "orissa": "odisha",
    "uttaranchal": "uttarakhand",
    "nct of delhi": "delhi",
    "new delhi": "delhi",
    "andaman & nicobar islands": "andaman and nicobar islands",
    "andaman and nicobar": "andaman and nicobar islands",
    "jammu & kashmir": "jammu and kashmir",
    "dadra & nagar haveli and daman & diu": "dadra and nagar haveli and daman and diu",
    "dadra and nagar haveli": "dadra and nagar haveli and daman and diu",
    "daman and diu": "dadra and nagar haveli and daman and diu",
}


def _name_key(value: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


def _normalize_name(value: str | None) -> str:
    return " ".join(str(value or "").split())


def _has_index(insp, table_name: str, index_name: str) -> bool:
    try:
        return any(idx.get("name") == index_name for idx in insp.get_indexes(table_name))
    except Exception:
        return False


def _seed_district_master(bind) -> None:
    insp = sa.inspect(bind)
    if not insp.has_table("district_master") or not insp.has_table("states"):
        return
    csv_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        "data",
        "lgd_india_districts.csv",
    )
    if not os.path.isfile(csv_path):
        return

    states_by_name = {
        " ".join(str(name).strip().lower().split()): int(sid)
        for sid, name in bind.execute(sa.text("SELECT id, name FROM states")).fetchall()
        if name
    }
    if not states_by_name:
        return

    existing_keys = {
        (int(sid), str(k))
        for sid, k in bind.execute(sa.text("SELECT state_id, name_key FROM district_master")).fetchall()
    }
    existing_codes = {
        str(c)
        for (c,) in bind.execute(sa.text("SELECT lgd_code FROM district_master WHERE lgd_code IS NOT NULL")).fetchall()
        if c
    }

    with open(csv_path, newline="", encoding="utf-8-sig") as fh:
        for raw in csv.DictReader(fh):
            lowered = {str(k or "").strip().lower(): (v or "").strip() for k, v in raw.items()}
            st_raw = _normalize_name(lowered.get("state name") or lowered.get("state") or "").lower()
            if st_raw.startswith("the "):
                st_raw = st_raw[4:].strip()
            st_raw = _STATE_NAME_ALIASES.get(st_raw, st_raw)
            sid = states_by_name.get(st_raw)
            if sid is None:
                continue

            dist_raw = _normalize_name(lowered.get("district name") or lowered.get("district") or "")
            if dist_raw and dist_raw.isupper():
                dist_raw = dist_raw.title()
            key = _name_key(dist_raw)[:100]
            if not key or len(dist_raw) > 100:
                continue
            if (sid, key) in existing_keys:
                continue

            lgd_code = (lowered.get("district code") or lowered.get("lgd_code") or "").strip()[:20] or None
            if lgd_code and lgd_code in existing_codes:
                lgd_code = None

            bind.execute(
                sa.text(
                    "INSERT INTO district_master (state_id, name, name_key, lgd_code, source, is_active) "
                    "VALUES (:state_id, :name, :name_key, :lgd_code, 'IMPORT', 1)"
                ),
                {"state_id": sid, "name": dist_raw, "name_key": key, "lgd_code": lgd_code},
            )
            existing_keys.add((sid, key))
            if lgd_code:
                existing_codes.add(lgd_code)


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    uid = mysql.BIGINT(unsigned=True)

    if not insp.has_table("user_locations"):
        op.create_table(
            "user_locations",
            sa.Column("id", uid, primary_key=True, autoincrement=True, nullable=False),
            sa.Column(
                "user_id",
                uid,
                sa.ForeignKey("users.id", ondelete="CASCADE", onupdate="CASCADE"),
                nullable=False,
                unique=True,
            ),
            sa.Column("latitude", mysql.DECIMAL(10, 7), nullable=True),
            sa.Column("longitude", mysql.DECIMAL(10, 7), nullable=True),
            sa.Column("formatted_address", sa.String(500), nullable=True),
            sa.Column("house_or_building", sa.String(150), nullable=True),
            sa.Column("street", sa.String(255), nullable=True),
            sa.Column("locality", sa.String(255), nullable=True),
            sa.Column("sub_locality", sa.String(255), nullable=True),
            sa.Column("city", sa.String(150), nullable=True),
            sa.Column("district", sa.String(150), nullable=True),
            sa.Column("state", sa.String(100), nullable=True),
            sa.Column("postal_code", sa.String(10), nullable=True),
            sa.Column("country", sa.String(100), nullable=False, server_default="India"),
            sa.Column(
                "location_source",
                sa.Enum("GPS", "MANUAL", name="user_location_source"),
                nullable=False,
                server_default="MANUAL",
            ),
            sa.Column(
                "permission_status",
                sa.Enum("GRANTED", "DENIED", "UNAVAILABLE", "SKIPPED", "UNKNOWN", name="user_location_permission_status"),
                nullable=False,
                server_default="UNKNOWN",
            ),
            sa.Column("is_verified", sa.Boolean(), nullable=False, server_default="0"),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.current_timestamp(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.current_timestamp(), nullable=False),
        )
        op.create_index("idx_user_locations_city_state", "user_locations", ["city", "state"])
        op.create_index("idx_user_locations_district_state", "user_locations", ["district", "state"])

    if insp.has_table("property_listings") and not _has_index(
        insp, "property_listings", "idx_property_listings_visible_type_tx"
    ):
        op.create_index(
            "idx_property_listings_visible_type_tx",
            "property_listings",
            ["verification_status", "listing_status", "deleted_at", "property_type", "transaction_type"],
        )

    if insp.has_table("physical_properties") and not _has_index(
        insp, "physical_properties", "ix_physical_properties_bedrooms_furnishing"
    ):
        op.create_index(
            "ix_physical_properties_bedrooms_furnishing",
            "physical_properties",
            ["bedrooms", "furnishing"],
        )

    _seed_district_master(bind)


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)

    if insp.has_table("physical_properties") and _has_index(
        insp, "physical_properties", "ix_physical_properties_bedrooms_furnishing"
    ):
        op.drop_index("ix_physical_properties_bedrooms_furnishing", table_name="physical_properties")

    if insp.has_table("property_listings") and _has_index(
        insp, "property_listings", "idx_property_listings_visible_type_tx"
    ):
        op.drop_index("idx_property_listings_visible_type_tx", table_name="property_listings")

    if insp.has_table("user_locations"):
        if _has_index(insp, "user_locations", "idx_user_locations_district_state"):
            op.drop_index("idx_user_locations_district_state", table_name="user_locations")
        if _has_index(insp, "user_locations", "idx_user_locations_city_state"):
            op.drop_index("idx_user_locations_city_state", table_name="user_locations")
        op.drop_table("user_locations")
