"""Add nullable property_subtype column to property_listings.

Revision ID: i5j6k7l8m9n0
Revises: h4i5j6k7l8m9
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "i5j6k7l8m9n0"
down_revision = "h4i5j6k7l8m9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    cols = {c["name"] for c in insp.get_columns("property_listings")}
    if "property_subtype" not in cols:
        op.add_column(
            "property_listings",
            sa.Column("property_subtype", sa.String(length=64), nullable=True),
        )


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    cols = {c["name"] for c in insp.get_columns("property_listings")}
    if "property_subtype" in cols:
        op.drop_column("property_listings", "property_subtype")
