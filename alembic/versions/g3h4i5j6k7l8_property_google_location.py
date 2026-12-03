"""Google Maps location metadata on physical properties.

Adds two nullable columns to ``physical_properties``:

- ``google_place_id`` VARCHAR(255): the Google Maps Place ID the owner picked.
  Stored for reference/re-display only; it is never treated as proof of
  location (the coordinates are validated on their own).
- ``formatted_address`` VARCHAR(500): Google's formatted address string for
  that place. ``address_line`` stays the owner's own entered address and is
  not replaced.

``latitude`` / ``longitude`` (DECIMAL(10,7), added in f1a2b3c4d5e6) are reused
and NOT recreated.

Additive only: both columns are nullable with no default, so every existing
row stays valid (legacy listings simply read NULL). Downgrade drops exactly
these two columns.

Revision ID: g3h4i5j6k7l8
Revises: f2a3b4c5d6e8
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "g3h4i5j6k7l8"
down_revision = "f2a3b4c5d6e8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "physical_properties",
        sa.Column("google_place_id", sa.String(255), nullable=True),
    )
    op.add_column(
        "physical_properties",
        sa.Column("formatted_address", sa.String(500), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("physical_properties", "formatted_address")
    op.drop_column("physical_properties", "google_place_id")
