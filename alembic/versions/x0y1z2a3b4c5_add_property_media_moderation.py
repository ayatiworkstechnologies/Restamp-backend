"""Add per-photo moderation lifecycle to property_media.

Revision ID: x0y1z2a3b4c5
Revises: w9x0y1z2a3b4
Create Date: 2026-12-11

ADDITIVE & REVERSIBLE:
- Adds moderation_status ('PENDING', 'APPROVED', 'REJECTED', default 'PENDING'),
  moderation_reason, moderated_by, and moderated_at to property_media.
- Backfills existing media on VERIFIED listings to 'APPROVED' EXCEPT
  property_listing_id = 2 so legitimate verified galleries remain visible while
  listing 2's unreviewed image is held in 'PENDING' until moderated/replaced.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

revision = "x0y1z2a3b4c5"
down_revision = "w9x0y1z2a3b4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "property_media",
        sa.Column(
            "moderation_status",
            sa.Enum("PENDING", "APPROVED", "REJECTED", name="property_media_moderation_status"),
            nullable=False,
            server_default="PENDING",
        ),
    )
    op.add_column(
        "property_media",
        sa.Column("moderation_reason", sa.String(500), nullable=True),
    )
    op.add_column(
        "property_media",
        sa.Column("moderated_by", mysql.BIGINT(unsigned=True), nullable=True),
    )
    op.add_column(
        "property_media",
        sa.Column("moderated_at", sa.DateTime(), nullable=True),
    )
    op.create_foreign_key(
        "fk_property_media_moderated_by",
        "property_media",
        "users",
        ["moderated_by"],
        ["id"],
        ondelete="SET NULL",
        onupdate="CASCADE",
    )
    op.create_index(
        "idx_property_media_moderation",
        "property_media",
        ["moderation_status", "property_listing_id"],
    )

    # Preserve existing verified galleries except listing 2 (held PENDING for review).
    op.execute(
        sa.text(
            "UPDATE property_media pm "
            "JOIN property_listings pl ON pl.id = pm.property_listing_id "
            "SET pm.moderation_status = 'APPROVED' "
            "WHERE pl.verification_status = 'VERIFIED' AND pm.property_listing_id <> 2"
        )
    )


def downgrade() -> None:
    op.drop_index("idx_property_media_moderation", table_name="property_media")
    op.drop_constraint("fk_property_media_moderated_by", "property_media", type_="foreignkey")
    op.drop_column("property_media", "moderated_at")
    op.drop_column("property_media", "moderated_by")
    op.drop_column("property_media", "moderation_reason")
    op.drop_column("property_media", "moderation_status")
