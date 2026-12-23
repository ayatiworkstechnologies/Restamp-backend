"""Add property_listings.posted_as classification (OWNER | MEDIATOR) and index.

Revision ID: d6e7f8a9b0c1
Revises: c5d6e7f8a9b0
Create Date: 2026-12-19
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "d6e7f8a9b0c1"
down_revision = "c5d6e7f8a9b0"
branch_labels = None
depends_on = None

_POSTED_AS_ENUM = sa.Enum("OWNER", "MEDIATOR", name="property_listing_posted_as")


def _inspector():
    if op.get_context().as_sql:
        return None
    return sa.inspect(op.get_bind())


def _has_column(insp, table_name: str, column_name: str) -> bool:
    if insp is None:
        return False
    try:
        return any(col.get("name") == column_name for col in insp.get_columns(table_name))
    except Exception:
        return False


def _has_index(insp, table_name: str, index_name: str) -> bool:
    if insp is None:
        return False
    try:
        return any(idx.get("name") == index_name for idx in insp.get_indexes(table_name))
    except Exception:
        return False


def upgrade() -> None:
    insp = _inspector()

    if not _has_column(insp, "property_listings", "posted_as"):
        op.add_column(
            "property_listings",
            sa.Column(
                "posted_as",
                _POSTED_AS_ENUM,
                nullable=False,
                server_default="OWNER",
            ),
        )

    insp = _inspector()
    if not _has_index(insp, "property_listings", "idx_property_listings_posted_as_visible"):
        op.create_index(
            "idx_property_listings_posted_as_visible",
            "property_listings",
            ["posted_as", "verification_status", "listing_status", "deleted_at"],
        )

    # Classify historical Dealer/Broker-created listings as MEDIATOR while
    # keeping user_id, physical_property_id, subscriptions, payments, enquiries,
    # and existing contact_phone values intact.
    op.execute(
        sa.text(
            "UPDATE property_listings "
            "SET posted_as = 'MEDIATOR' "
            "WHERE user_id IN ("
            "  SELECT id FROM users WHERE poster_type = 'BROKER'"
            ") "
            "OR user_id IN ("
            "  SELECT ur.user_id FROM user_roles ur "
            "  JOIN users u ON u.id = ur.user_id "
            "  WHERE ur.role = 'BROKER' "
            "    AND ur.source <> 'REGISTRATION' "
            "    AND (u.poster_type IS NULL OR u.poster_type = 'BROKER')"
            ")"
        )
    )


def downgrade() -> None:
    insp = _inspector()

    if insp is None or _has_index(insp, "property_listings", "idx_property_listings_posted_as_visible"):
        op.drop_index("idx_property_listings_posted_as_visible", table_name="property_listings")

    insp = _inspector()
    if insp is None or _has_column(insp, "property_listings", "posted_as"):
        op.drop_column("property_listings", "posted_as")
