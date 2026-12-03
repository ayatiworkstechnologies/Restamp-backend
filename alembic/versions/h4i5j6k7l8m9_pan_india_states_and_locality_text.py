"""Pan-India states table, state-scoped cities, and physical_properties.locality_text.

Revision ID: h4i5j6k7l8m9
Revises: g3h4i5j6k7l8
"""
from __future__ import annotations

import logging

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

log = logging.getLogger("alembic.pan_india")

revision = "h4i5j6k7l8m9"
down_revision = "g3h4i5j6k7l8"
branch_labels = None
depends_on = None

# All 28 Indian States and 8 Union Territories (36 total).
INDIAN_STATES_AND_UTS: tuple[tuple[str, str], ...] = (
    ("Andhra Pradesh", "AP"),
    ("Arunachal Pradesh", "AR"),
    ("Assam", "AS"),
    ("Bihar", "BR"),
    ("Chhattisgarh", "CG"),
    ("Goa", "GA"),
    ("Gujarat", "GJ"),
    ("Haryana", "HR"),
    ("Himachal Pradesh", "HP"),
    ("Jharkhand", "JH"),
    ("Karnataka", "KA"),
    ("Kerala", "KL"),
    ("Madhya Pradesh", "MP"),
    ("Maharashtra", "MH"),
    ("Manipur", "MN"),
    ("Meghalaya", "ML"),
    ("Mizoram", "MZ"),
    ("Nagaland", "NL"),
    ("Odisha", "OD"),
    ("Punjab", "PB"),
    ("Rajasthan", "RJ"),
    ("Sikkim", "SK"),
    ("Tamil Nadu", "TN"),
    ("Telangana", "TS"),
    ("Tripura", "TR"),
    ("Uttar Pradesh", "UP"),
    ("Uttarakhand", "UK"),
    ("West Bengal", "WB"),
    ("Andaman and Nicobar Islands", "AN"),
    ("Chandigarh", "CH"),
    ("Dadra and Nagar Haveli and Daman and Diu", "DN"),
    ("Delhi", "DL"),
    ("Jammu and Kashmir", "JK"),
    ("Ladakh", "LA"),
    ("Lakshadweep", "LD"),
    ("Puducherry", "PY"),
)

# Deterministic city -> state backfill map ONLY for unmistakable existing cities.
# Any existing city outside this map keeps state_id = NULL rather than guessing.
_RELIABLE_CITY_TO_STATE_CODE: dict[str, str] = {
    "chennai": "TN",
    "seed chennai": "TN",
    "madras": "TN",
    "coimbatore": "TN",
    "madurai": "TN",
    "tiruchirappalli": "TN",
    "trichy": "TN",
    "salem": "TN",
    "tirunelveli": "TN",
    "vellore": "TN",
    "erode": "TN",
    "thoothukudi": "TN",
    "thanjavur": "TN",
    "kanchipuram": "TN",
    "chengalpattu": "TN",
    "bengaluru": "KA",
    "bangalore": "KA",
    "mysuru": "KA",
    "mysore": "KA",
    "mumbai": "MH",
    "pune": "MH",
    "nagpur": "MH",
    "hyderabad": "TS",
    "kochi": "KL",
    "thiruvananthapuram": "KL",
    "kozhikode": "KL",
    "kolkata": "WB",
    "new delhi": "DL",
    "delhi": "DL",
    "ahmedabad": "GJ",
    "surat": "GJ",
    "jaipur": "RJ",
    "lucknow": "UP",
    "chandigarh": "CH",
    "puducherry": "PY",
    "pondicherry": "PY",
}


def _drop_global_city_name_unique(conn) -> None:
    insp = sa.inspect(conn)
    for uc in insp.get_unique_constraints("cities"):
        if uc.get("column_names") == ["name"] and uc.get("name"):
            op.drop_constraint(uc["name"], "cities", type_="unique")
            return
    for idx in insp.get_indexes("cities"):
        if idx.get("unique") and idx.get("column_names") == ["name"] and idx.get("name"):
            op.drop_index(idx["name"], table_name="cities")
            return


def upgrade() -> None:
    conn = op.get_bind()
    insp = sa.inspect(conn)

    if not insp.has_table("states"):
        op.create_table(
            "states",
            sa.Column("id", mysql.BIGINT(unsigned=True), primary_key=True, autoincrement=True),
            sa.Column("name", sa.String(100), nullable=False),
            sa.Column("code", sa.String(10), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(),
                server_default=sa.text("CURRENT_TIMESTAMP"),
                nullable=False,
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(),
                server_default=sa.text("CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP"),
                nullable=False,
            ),
            sa.UniqueConstraint("name", name="uk_states_name"),
            sa.UniqueConstraint("code", name="uk_states_code"),
        )

    for state_name, state_code in INDIAN_STATES_AND_UTS:
        exists = conn.execute(
            sa.text("SELECT id FROM states WHERE LOWER(name) = :n OR LOWER(code) = :c"),
            {"n": state_name.lower(), "c": state_code.lower()},
        ).first()
        if exists is None:
            conn.execute(
                sa.text("INSERT INTO states (name, code) VALUES (:n, :c)"),
                {"n": state_name, "c": state_code},
            )

    city_cols = {c["name"] for c in insp.get_columns("cities")}
    if "state_id" not in city_cols:
        op.add_column(
            "cities",
            sa.Column("state_id", mysql.BIGINT(unsigned=True), nullable=True),
        )
        op.create_foreign_key(
            "fk_cities_state_id",
            "cities",
            "states",
            ["state_id"],
            ["id"],
            onupdate="CASCADE",
            ondelete="RESTRICT",
        )

    state_id_by_code = {
        str(code).upper(): int(sid)
        for sid, code in conn.execute(sa.text("SELECT id, code FROM states")).fetchall()
        if code
    }
    unresolved: list[tuple[int, str]] = []
    for city_id, city_name, current_state_id in conn.execute(
        sa.text("SELECT id, name, state_id FROM cities")
    ).fetchall():
        if current_state_id is not None:
            continue
        code = _RELIABLE_CITY_TO_STATE_CODE.get(str(city_name or "").strip().lower())
        sid = state_id_by_code.get(code) if code else None
        if sid is not None:
            conn.execute(
                sa.text("UPDATE cities SET state_id = :sid WHERE id = :cid"),
                {"sid": sid, "cid": city_id},
            )
        else:
            unresolved.append((int(city_id), str(city_name)))

    if unresolved:
        log.warning("Pan-India migration left %d cities with unresolved state_id=NULL: %s", len(unresolved), unresolved)

    _drop_global_city_name_unique(conn)
    existing_city_ucs = {uc.get("name") for uc in sa.inspect(conn).get_unique_constraints("cities")}
    if "uk_cities_state_name" not in existing_city_ucs:
        op.create_unique_constraint("uk_cities_state_name", "cities", ["state_id", "name"])

    pp_cols = {c["name"] for c in insp.get_columns("physical_properties")}
    if "locality_text" not in pp_cols:
        op.add_column(
            "physical_properties",
            sa.Column("locality_text", sa.String(255), nullable=True),
        )
    pp_indexes = {idx.get("name") for idx in sa.inspect(conn).get_indexes("physical_properties")}
    if "ix_physical_properties_locality_text" not in pp_indexes:
        op.create_index("ix_physical_properties_locality_text", "physical_properties", ["locality_text"])


def downgrade() -> None:
    conn = op.get_bind()
    insp = sa.inspect(conn)

    pp_indexes = {idx.get("name") for idx in insp.get_indexes("physical_properties")}
    if "ix_physical_properties_locality_text" in pp_indexes:
        op.drop_index("ix_physical_properties_locality_text", table_name="physical_properties")
    pp_cols = {c["name"] for c in insp.get_columns("physical_properties")}
    if "locality_text" in pp_cols:
        op.drop_column("physical_properties", "locality_text")

    dup_cities = conn.execute(
        sa.text("SELECT name, COUNT(*) AS cnt FROM cities GROUP BY name HAVING cnt > 1")
    ).fetchall()
    if dup_cities:
        raise RuntimeError(
            f"Cannot restore global unique constraint on cities.name while duplicate names exist: {dup_cities}"
        )

    city_fks = {fk.get("name") for fk in insp.get_foreign_keys("cities")}
    if "fk_cities_state_id" in city_fks:
        op.drop_constraint("fk_cities_state_id", "cities", type_="foreignkey")
    city_ucs = {uc.get("name") for uc in insp.get_unique_constraints("cities")}
    if "uk_cities_state_name" in city_ucs:
        op.drop_constraint("uk_cities_state_name", "cities", type_="unique")
    city_cols = {c["name"] for c in insp.get_columns("cities")}
    if "state_id" in city_cols:
        op.drop_column("cities", "state_id")
    op.create_unique_constraint("name", "cities", ["name"])

    if insp.has_table("states"):
        op.drop_table("states")
