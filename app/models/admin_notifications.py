"""Admin broadcast notification campaign and per-recipient delivery models."""
from __future__ import annotations

from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects import mysql

from .users import Base


class AdminNotificationCampaign(Base):
    __tablename__ = "admin_notification_campaigns"
    id = Column(mysql.BIGINT(unsigned=True), primary_key=True, autoincrement=True)
    title = Column(String(160), nullable=False)
    message = Column(String(1000), nullable=False)
    kind = Column(String(30), nullable=False, server_default="ANNOUNCEMENT")
    target_type = Column(Enum("ALL", "ROLE", "USERS"), nullable=False)
    target_role = Column(Enum("OWNER", "BUYER", "BROKER"), nullable=True)
    target_user_ids = Column(JSON, nullable=True)
    send_push = Column(Boolean, nullable=False, server_default=text("0"))
    send_email = Column(Boolean, nullable=False, server_default=text("0"))
    link = Column(String(255), nullable=True)
    status = Column(Enum("QUEUED", "PARTIAL", "SENT", "FAILED"), nullable=False, server_default="QUEUED")
    total_recipients = Column(Integer, nullable=False, server_default=text("0"))
    created_by_admin_id = Column(
        mysql.BIGINT(unsigned=True),
        ForeignKey("users.id", ondelete="SET NULL", onupdate="CASCADE"),
        nullable=True,
    )
    created_at = Column(DateTime, nullable=False)
    updated_at = Column(DateTime, nullable=False)
    __table_args__ = (
        Index("idx_admin_notif_campaigns_created", "created_at"),
    )


class AdminNotificationDelivery(Base):
    __tablename__ = "admin_notification_deliveries"
    id = Column(mysql.BIGINT(unsigned=True), primary_key=True, autoincrement=True)
    campaign_id = Column(
        mysql.BIGINT(unsigned=True),
        ForeignKey("admin_notification_campaigns.id", ondelete="CASCADE", onupdate="CASCADE"),
        nullable=False,
    )
    user_id = Column(
        mysql.BIGINT(unsigned=True),
        ForeignKey("users.id", ondelete="CASCADE", onupdate="CASCADE"),
        nullable=False,
    )
    channel = Column(Enum("PUSH", "EMAIL"), nullable=False)
    recipient_ref = Column(String(254), nullable=True)
    status = Column(Enum("PENDING", "SENT", "DELIVERED", "FAILED"), nullable=False, server_default="PENDING")
    email_outbox_id = Column(
        mysql.BIGINT(unsigned=True),
        ForeignKey("email_outbox.id", ondelete="SET NULL", onupdate="CASCADE"),
        nullable=True,
    )
    push_outbox_id = Column(
        mysql.BIGINT(unsigned=True),
        ForeignKey("push_outbox.id", ondelete="SET NULL", onupdate="CASCADE"),
        nullable=True,
    )
    attempts = Column(Integer, nullable=False, server_default=text("0"))
    provider_ref = Column(String(191), nullable=True)
    error_reason = Column(String(120), nullable=True)
    last_attempt_at = Column(DateTime, nullable=True)
    sent_at = Column(DateTime, nullable=True)
    delivered_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False)
    updated_at = Column(DateTime, nullable=False)
    __table_args__ = (
        UniqueConstraint("campaign_id", "user_id", "channel", name="uk_admin_notif_deliv_campaign_user_ch"),
        Index("idx_admin_notif_deliv_campaign_status", "campaign_id", "channel", "status"),
        Index("idx_admin_notif_deliv_email_outbox", "email_outbox_id"),
        Index("idx_admin_notif_deliv_push_outbox", "push_outbox_id"),
    )
