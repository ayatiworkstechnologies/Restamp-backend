"""Add admin_notification_campaigns and admin_notification_deliveries tables.

Revision ID: v8w9x0y1z2a3
Revises: u7v8w9x0y1z2
Create Date: 2026-12-10
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

revision = "v8w9x0y1z2a3"
down_revision = "u7v8w9x0y1z2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "admin_notification_campaigns",
        sa.Column("id", mysql.BIGINT(unsigned=True), primary_key=True, autoincrement=True),
        sa.Column("title", sa.String(160), nullable=False),
        sa.Column("message", sa.String(1000), nullable=False),
        sa.Column("kind", sa.String(30), nullable=False, server_default="ANNOUNCEMENT"),
        sa.Column("target_type", sa.Enum("ALL", "ROLE", "USERS"), nullable=False),
        sa.Column("target_role", sa.Enum("OWNER", "BUYER", "BROKER"), nullable=True),
        sa.Column("target_user_ids", sa.JSON(), nullable=True),
        sa.Column("send_push", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("send_email", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("link", sa.String(255), nullable=True),
        sa.Column("status", sa.Enum("QUEUED", "PARTIAL", "SENT", "FAILED"), nullable=False, server_default="QUEUED"),
        sa.Column("total_recipients", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("created_by_admin_id", mysql.BIGINT(unsigned=True), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["created_by_admin_id"],
            ["users.id"],
            name="fk_admin_notif_campaigns_admin",
            ondelete="SET NULL",
            onupdate="CASCADE",
        ),
        sa.Index("idx_admin_notif_campaigns_created", "created_at"),
    )

    op.create_table(
        "admin_notification_deliveries",
        sa.Column("id", mysql.BIGINT(unsigned=True), primary_key=True, autoincrement=True),
        sa.Column("campaign_id", mysql.BIGINT(unsigned=True), nullable=False),
        sa.Column("user_id", mysql.BIGINT(unsigned=True), nullable=False),
        sa.Column("channel", sa.Enum("PUSH", "EMAIL"), nullable=False),
        sa.Column("recipient_ref", sa.String(254), nullable=True),
        sa.Column("status", sa.Enum("PENDING", "SENT", "DELIVERED", "FAILED"), nullable=False, server_default="PENDING"),
        sa.Column("email_outbox_id", mysql.BIGINT(unsigned=True), nullable=True),
        sa.Column("push_outbox_id", mysql.BIGINT(unsigned=True), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("provider_ref", sa.String(191), nullable=True),
        sa.Column("error_reason", sa.String(120), nullable=True),
        sa.Column("last_attempt_at", sa.DateTime(), nullable=True),
        sa.Column("sent_at", sa.DateTime(), nullable=True),
        sa.Column("delivered_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["campaign_id"],
            ["admin_notification_campaigns.id"],
            name="fk_admin_notif_deliv_campaign",
            ondelete="CASCADE",
            onupdate="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name="fk_admin_notif_deliv_user",
            ondelete="CASCADE",
            onupdate="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["email_outbox_id"],
            ["email_outbox.id"],
            name="fk_admin_notif_deliv_email_outbox",
            ondelete="SET NULL",
            onupdate="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["push_outbox_id"],
            ["push_outbox.id"],
            name="fk_admin_notif_deliv_push_outbox",
            ondelete="SET NULL",
            onupdate="CASCADE",
        ),
        sa.UniqueConstraint("campaign_id", "user_id", "channel", name="uk_admin_notif_deliv_campaign_user_ch"),
        sa.Index("idx_admin_notif_deliv_campaign_status", "campaign_id", "channel", "status"),
        sa.Index("idx_admin_notif_deliv_email_outbox", "email_outbox_id"),
        sa.Index("idx_admin_notif_deliv_push_outbox", "push_outbox_id"),
    )


def downgrade() -> None:
    op.drop_constraint("fk_admin_notif_deliv_push_outbox", "admin_notification_deliveries", type_="foreignkey")
    op.drop_constraint("fk_admin_notif_deliv_email_outbox", "admin_notification_deliveries", type_="foreignkey")
    op.drop_constraint("fk_admin_notif_deliv_user", "admin_notification_deliveries", type_="foreignkey")
    op.drop_constraint("fk_admin_notif_deliv_campaign", "admin_notification_deliveries", type_="foreignkey")
    op.drop_table("admin_notification_deliveries")

    op.drop_constraint("fk_admin_notif_campaigns_admin", "admin_notification_campaigns", type_="foreignkey")
    op.drop_table("admin_notification_campaigns")
