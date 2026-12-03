"""Agent Location Master: activate / deactivate PIN-code groups, and keep
the master separate from the property-location chain.

Adds agent_location_groups.is_active (NOT NULL, server default 1). Every
existing group stays active, so the published agent options, every agent's
existing coverage and the workbook digest are unchanged by this migration.
Deactivation only hides a group from NEW selection; rows are never deleted.

Also relaxes agent_location_groups.postcode_id to NULLable: seeding and
admin additions no longer create postcodes/localities rows; a group links to
an existing row, and a PIN's row is created only when agent coverage of that
group is actually granted (services/location_master.ensure_group_postcode).
Existing links are unchanged. The FK and the unique constraint stay.

downgrade() restores NOT NULL. It REFUSES (RuntimeError, nothing changed)
while any group is still unlinked: there is no truthful postcode to put
there, and deleting groups or inventing postcodes would lose or fake data.

Revision ID: d0f6b2c4e8a3
Revises: c9e5a1b3d7f2
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

revision = "d0f6b2c4e8a3"
down_revision = "c9e5a1b3d7f2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "agent_location_groups",
        sa.Column("is_active", sa.Boolean, nullable=False, server_default=sa.text("1")),
    )
    op.alter_column(
        "agent_location_groups", "postcode_id",
        existing_type=mysql.BIGINT(unsigned=True), nullable=True,
    )


def downgrade() -> None:
    unlinked = op.get_bind().execute(
        sa.text("SELECT COUNT(*) FROM agent_location_groups WHERE postcode_id IS NULL")
    ).scalar()
    if unlinked:
        raise RuntimeError(
            f"Cannot downgrade d0f6b2c4e8a3: {unlinked} agent location group(s) have no postcode "
            "(NOT NULL cannot be restored without deleting groups or inventing postcodes). "
            "Nothing was changed."
        )
    op.alter_column(
        "agent_location_groups", "postcode_id",
        existing_type=mysql.BIGINT(unsigned=True), nullable=False,
    )
    op.drop_column("agent_location_groups", "is_active")
