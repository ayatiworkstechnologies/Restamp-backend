"""Add missing mobile/website FEATURE entries to amenity_master.

Revision ID: n0o1p2q3r4s5
Revises: m9n0o1p2q3r4
Create Date: 2026-12-08

ADDITIVE ONLY:
- Inserts two FEATURE entries required by mobile (`OwnerAddPropertyScreen.js`)
  and website (`PostPropertyWizard`) into ``amenity_master``:
  1. ``RERA Approved`` (kind = ``FEATURE``)
  2. ``Brand New Construction`` (kind = ``FEATURE``)

Idempotency & preservation:
- Checks case-insensitively before inserting and uses dialect-safe
  ``INSERT IGNORE`` / ``INSERT OR IGNORE`` against ``uk_amenity_name`` so
  re-running never creates duplicate rows and preserves all existing IDs
  and catalog records.

Rollback / downgrade limitation:
- ``downgrade()`` deletes only ``RERA Approved`` and ``Brand New Construction``
  (with ``kind = 'FEATURE'``) and ONLY when unreferenced by any row in
  ``listing_amenities``. If either feature is referenced by a listing, that
  row is preserved to avoid orphaned/cascaded listing associations. If a
  database already contained either row manually before this migration ran,
  ``downgrade()`` cannot distinguish pre-existing rows from rows seeded here
  when unreferenced.
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "n0o1p2q3r4s5"
down_revision = "m9n0o1p2q3r4"
branch_labels = None
depends_on = None

MISSING_FEATURES = (
    ("RERA Approved", "FEATURE"),
    ("Brand New Construction", "FEATURE"),
)


def seed_missing_features(bind) -> None:
    """Idempotently insert the two missing FEATURE rows using `bind`."""
    dialect = getattr(bind, "dialect", None) or bind.get_bind().dialect
    insert_prefix = "INSERT OR IGNORE" if dialect.name == "sqlite" else "INSERT IGNORE"
    for name, kind in MISSING_FEATURES:
        existing = bind.execute(
            sa.text(
                "SELECT id FROM amenity_master WHERE LOWER(name) = LOWER(:n) LIMIT 1"
            ),
            {"n": name},
        ).fetchone()
        if existing is not None:
            continue
        bind.execute(
            sa.text(
                f"{insert_prefix} INTO amenity_master (name, kind) VALUES (:n, :k)"
            ),
            {"n": name, "k": kind},
        )


def remove_missing_features_if_unreferenced(bind) -> None:
    """Delete only the two seeded FEATURE rows when not referenced by listing_amenities."""
    for name, kind in MISSING_FEATURES:
        row = bind.execute(
            sa.text(
                "SELECT id FROM amenity_master WHERE name = :n AND kind = :k LIMIT 1"
            ),
            {"n": name, "k": kind},
        ).fetchone()
        if row is None:
            continue
        ref = bind.execute(
            sa.text(
                "SELECT 1 FROM listing_amenities WHERE amenity_id = :aid LIMIT 1"
            ),
            {"aid": row[0]},
        ).fetchone()
        if ref is None:
            bind.execute(
                sa.text("DELETE FROM amenity_master WHERE id = :aid"),
                {"aid": row[0]},
            )


def upgrade() -> None:
    seed_missing_features(op.get_bind())


def downgrade() -> None:
    remove_missing_features_if_unreferenced(op.get_bind())
