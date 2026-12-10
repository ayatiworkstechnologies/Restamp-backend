"""Subscription snapshots and plan draft/publish workflow.

Revision ID: s5t6u7v8w9x0
Revises: r4s5t6u7v8w9
Create Date: 2026-12-10

ADDITIVE ONLY:
- plans: supports DRAFT status, badge, draft_payload, has_draft, and published_at
  so unpublished drafts or staged edits never affect public pricing or purchases
  until published.
- subscriptions: adds plan_version and snapshot_* fields plus snapshot_captured,
  backfilled from the subscriber's current plan row so future plan edits never
  retroactively alter existing paid subscription agreements.
"""
from alembic import op
import sqlalchemy as sa

revision = "s5t6u7v8w9x0"
down_revision = "r4s5t6u7v8w9"
branch_labels = None
depends_on = None


def upgrade():
    op.alter_column(
        "plans",
        "status",
        existing_type=sa.Enum("ACTIVE", "INACTIVE"),
        type_=sa.Enum("DRAFT", "ACTIVE", "INACTIVE"),
        nullable=False,
        existing_server_default="ACTIVE",
        server_default="ACTIVE",
    )
    op.add_column("plans", sa.Column("badge", sa.String(60), nullable=True))
    op.add_column(
        "plans",
        sa.Column("has_draft", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column("plans", sa.Column("draft_payload", sa.JSON(), nullable=True))
    op.add_column("plans", sa.Column("published_at", sa.DateTime(), nullable=True))

    op.add_column("subscriptions", sa.Column("plan_version", sa.Integer(), nullable=True))
    op.add_column(
        "subscriptions", sa.Column("snapshot_plan_name", sa.String(255), nullable=True)
    )
    op.add_column(
        "subscriptions", sa.Column("snapshot_price_paise", sa.BigInteger(), nullable=True)
    )
    op.add_column(
        "subscriptions", sa.Column("snapshot_duration_days", sa.Integer(), nullable=True)
    )
    op.add_column(
        "subscriptions", sa.Column("snapshot_billing_cycle", sa.String(20), nullable=True)
    )
    op.add_column(
        "subscriptions", sa.Column("snapshot_listing_limit", sa.Integer(), nullable=True)
    )
    op.add_column(
        "subscriptions", sa.Column("snapshot_lead_limit", sa.Integer(), nullable=True)
    )
    op.add_column(
        "subscriptions", sa.Column("snapshot_location_limit", sa.Integer(), nullable=True)
    )
    op.add_column(
        "subscriptions", sa.Column("snapshot_features", sa.JSON(), nullable=True)
    )
    op.add_column(
        "subscriptions",
        sa.Column(
            "snapshot_captured", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
    )

    conn = op.get_bind()
    conn.execute(
        sa.text(
            "UPDATE plans SET published_at = COALESCE(updated_at, created_at) "
            "WHERE status IN ('ACTIVE', 'INACTIVE') AND published_at IS NULL"
        )
    )
    conn.execute(
        sa.text(
            """
            UPDATE subscriptions s
            JOIN plans p ON p.id = s.plan_id
            SET
                s.plan_version = COALESCE(p.version, 1),
                s.snapshot_plan_name = p.name,
                s.snapshot_price_paise = COALESCE(s.total_price_paise, p.price_paise),
                s.snapshot_duration_days = COALESCE(s.duration_days, p.duration_days),
                s.snapshot_billing_cycle = COALESCE(p.billing_cycle, 'one_time'),
                s.snapshot_listing_limit = p.listing_limit,
                s.snapshot_lead_limit = p.lead_limit,
                s.snapshot_location_limit = p.location_limit,
                s.snapshot_features = p.features,
                s.snapshot_captured = 1
            WHERE s.snapshot_captured = 0
            """
        )
    )


def downgrade():
    for col in (
        "snapshot_captured",
        "snapshot_features",
        "snapshot_location_limit",
        "snapshot_lead_limit",
        "snapshot_listing_limit",
        "snapshot_billing_cycle",
        "snapshot_duration_days",
        "snapshot_price_paise",
        "snapshot_plan_name",
        "plan_version",
    ):
        op.drop_column("subscriptions", col)

    conn = op.get_bind()
    conn.execute(sa.text("UPDATE plans SET status = 'INACTIVE' WHERE status = 'DRAFT'"))

    for col in ("published_at", "draft_payload", "has_draft", "badge"):
        op.drop_column("plans", col)

    op.alter_column(
        "plans",
        "status",
        existing_type=sa.Enum("DRAFT", "ACTIVE", "INACTIVE"),
        type_=sa.Enum("ACTIVE", "INACTIVE"),
        nullable=False,
        existing_server_default="ACTIVE",
        server_default="ACTIVE",
    )
