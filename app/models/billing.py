from __future__ import annotations

from sqlalchemy import Column, Index, Integer, String, Text, DateTime, ForeignKey, Enum, BigInteger, UniqueConstraint, JSON, Boolean, false, true
from sqlalchemy.dialects import mysql
from sqlalchemy.orm import declarative_base
from sqlalchemy.sql import func
from .users import Base
class Plan(Base): __tablename__ = "plans"; id = Column(mysql.BIGINT(unsigned=True), primary_key=True, autoincrement=True); code = Column(String(50), nullable=False, unique=True); name = Column(String(255), nullable=False); description = Column(Text, nullable=True); price_paise = Column(BigInteger, nullable=False); mrp_paise = Column(BigInteger, nullable=True); duration_days = Column(Integer, nullable=True); status = Column(Enum("DRAFT","ACTIVE","INACTIVE"), nullable=False, server_default="ACTIVE"); created_at = Column(DateTime, server_default=func.current_timestamp(), nullable=False); role = Column(String(10), nullable=True); billing_cycle = Column(String(20), nullable=False, server_default="one_time"); listing_limit = Column(Integer, nullable=True); lead_limit = Column(Integer, nullable=True); location_limit = Column(Integer, nullable=True); features = Column(JSON, nullable=True); visible = Column(Boolean, nullable=False, server_default=true()); recommended = Column(Boolean, nullable=False, server_default=false()); sort_order = Column(Integer, nullable=False, server_default="0"); version = Column(Integer, nullable=False, server_default="1"); archived_at = Column(DateTime, nullable=True); updated_at = Column(DateTime, nullable=True); updated_by_user_id = Column(mysql.BIGINT(unsigned=True), nullable=True); badge = Column(String(60), nullable=True); has_draft = Column(Boolean, nullable=False, server_default=false()); draft_payload = Column(JSON, nullable=True); published_at = Column(DateTime, nullable=True)
class PlanVersion(Base): __tablename__ = "plan_versions"; id = Column(mysql.BIGINT(unsigned=True), primary_key=True, autoincrement=True); plan_id = Column(mysql.BIGINT(unsigned=True), ForeignKey("plans.id", ondelete="CASCADE", onupdate="CASCADE"), nullable=False); version = Column(Integer, nullable=False); snapshot = Column(JSON, nullable=False); change_note = Column(String(500), nullable=True); changed_by_user_id = Column(mysql.BIGINT(unsigned=True), nullable=True); created_at = Column(DateTime, server_default=func.current_timestamp(), nullable=False); __table_args__ = (UniqueConstraint("plan_id","version", name="uk_plan_versions_plan_version"),)
class Payment(Base): __tablename__ = "payments"; id = Column(mysql.BIGINT(unsigned=True), primary_key=True, autoincrement=True); user_id = Column(mysql.BIGINT(unsigned=True), ForeignKey("users.id", ondelete="CASCADE", onupdate="CASCADE"), nullable=False); provider = Column(String(50), nullable=False); provider_payment_id = Column(String(255), nullable=True); provider_order_id = Column(String(255), nullable=True); amount_paise = Column(BigInteger, nullable=False); currency = Column(String(3), nullable=False, server_default="INR"); status = Column(Enum("INITIATED","SUCCESS","FAILED"), nullable=False, server_default="INITIATED"); plan_id = Column(mysql.BIGINT(unsigned=True), ForeignKey("plans.id", ondelete="SET NULL", onupdate="CASCADE"), nullable=True); idempotency_key = Column(String(255), nullable=False); checkout_metadata = Column(JSON, nullable=True); created_at = Column(DateTime, server_default=func.current_timestamp(), nullable=False); paid_at = Column(DateTime, nullable=True); activation_review_status = Column(Enum("PENDING","RESOLVED"), nullable=True); activation_review_reason = Column(String(255), nullable=True); activation_review_at = Column(DateTime, nullable=True); __table_args__ = (UniqueConstraint("provider","idempotency_key", name="uk_payments_idempotency"), UniqueConstraint("provider","provider_payment_id", name="uk_payments_payment_id"), UniqueConstraint("provider","provider_order_id", name="uk_payments_order_id"), Index("idx_payments_user_id", "user_id"), Index("idx_payments_status", "status"), Index("idx_payments_idempotency_key", "idempotency_key"))
class PaymentWebhookEvent(Base): __tablename__ = "payment_webhook_events"; id = Column(mysql.BIGINT(unsigned=True), primary_key=True, autoincrement=True); payment_id = Column(mysql.BIGINT(unsigned=True), ForeignKey("payments.id", ondelete="CASCADE", onupdate="CASCADE"), nullable=False); provider = Column(String(50), nullable=False); provider_event_id = Column(String(255), nullable=False); event_type = Column(String(100), nullable=False); received_at = Column(DateTime, server_default=func.current_timestamp(), nullable=False); processed_at = Column(DateTime, nullable=True); processing_status = Column(Enum("PENDING","PROCESSING","COMPLETED","FAILED"), server_default="PENDING", nullable=False); processing_attempts = Column(Integer, nullable=False, server_default="0"); max_attempts = Column(Integer, nullable=False, server_default="3"); payload = Column(JSON, nullable=True); error_message = Column(Text, nullable=True); created_at = Column(DateTime, server_default=func.current_timestamp(), nullable=False); __table_args__ = (UniqueConstraint("provider","provider_event_id", name="uk_webhook_provider_event"), Index("idx_webhook_events_payment_id", "payment_id"), Index("idx_webhook_events_provider_event_id", "provider_event_id"))
class Subscription(Base): __tablename__ = "subscriptions"; id = Column(mysql.BIGINT(unsigned=True), primary_key=True, autoincrement=True); user_id = Column(mysql.BIGINT(unsigned=True), ForeignKey("users.id", ondelete="CASCADE", onupdate="CASCADE"), nullable=False); plan_id = Column(mysql.BIGINT(unsigned=True), ForeignKey("plans.id", ondelete="RESTRICT", onupdate="CASCADE"), nullable=False); payment_id = Column(mysql.BIGINT(unsigned=True), ForeignKey("payments.id", ondelete="RESTRICT", onupdate="CASCADE"), nullable=False); start_date = Column(DateTime, server_default=func.current_timestamp(), nullable=False); end_date = Column(DateTime, nullable=True); status = Column(Enum("ACTIVE","CANCELLED","EXPIRED"), nullable=False, server_default="ACTIVE"); created_at = Column(DateTime, server_default=func.current_timestamp(), nullable=False); suspended_at = Column(DateTime, nullable=True); source = Column(String(20), nullable=True); assigned_by_user_id = Column(mysql.BIGINT(unsigned=True), nullable=True); ended_reason = Column(String(255), nullable=True); updated_at = Column(DateTime, nullable=True); pin_count = Column(Integer, nullable=True); duration_days = Column(Integer, nullable=True); unit_price_paise = Column(BigInteger, nullable=True); total_price_paise = Column(BigInteger, nullable=True); plan_version = Column(Integer, nullable=True); snapshot_plan_name = Column(String(255), nullable=True); snapshot_price_paise = Column(BigInteger, nullable=True); snapshot_duration_days = Column(Integer, nullable=True); snapshot_billing_cycle = Column(String(20), nullable=True); snapshot_listing_limit = Column(Integer, nullable=True); snapshot_lead_limit = Column(Integer, nullable=True); snapshot_location_limit = Column(Integer, nullable=True); snapshot_features = Column(JSON, nullable=True); snapshot_captured = Column(Boolean, nullable=False, server_default=false())
class AgentPinPricing(Base):
    """Admin-configurable per-PIN pricing per duration (30 / 60 days)."""
    __tablename__ = "agent_pin_pricing"
    id = Column(mysql.BIGINT(unsigned=True), primary_key=True, autoincrement=True)
    duration_days = Column(Integer, nullable=False, unique=True)
    price_per_pin_paise = Column(BigInteger, nullable=False)
    draft_price_per_pin_paise = Column(BigInteger, nullable=True)
    has_draft = Column(Boolean, nullable=False, server_default=false(), default=False)
    published_at = Column(DateTime, nullable=True)
    is_active = Column(Boolean, nullable=False, server_default=true(), default=True)
    version = Column(Integer, nullable=False, server_default="1", default=1)
    updated_by_user_id = Column(mysql.BIGINT(unsigned=True), ForeignKey("users.id", ondelete="SET NULL", onupdate="CASCADE"), nullable=True)
    created_at = Column(DateTime, server_default=func.current_timestamp(), nullable=False)
    updated_at = Column(DateTime, server_default=func.current_timestamp(), nullable=False)
class Entitlement(Base): __tablename__ = "entitlements"; id = Column(mysql.BIGINT(unsigned=True), primary_key=True, autoincrement=True); subscription_id = Column(mysql.BIGINT(unsigned=True), ForeignKey("subscriptions.id", ondelete="CASCADE", onupdate="CASCADE"), nullable=False); kind = Column(String(50), nullable=False); granted_at = Column(DateTime, server_default=func.current_timestamp(), nullable=False); expires_at = Column(DateTime, nullable=True); __table_args__ = (UniqueConstraint("subscription_id","kind", name="uk_entitlement_kind"),)
class PaymentRefund(Base):
    """Admin-initiated refund of a verified payment that could not be activated
    (manual review). One row per payment (UNIQUE payment_id): retries of a
    FAILED attempt reuse it; the gateway's refund id is UNIQUE. The original
    payment row is never modified except its activation_review_status."""
    __tablename__ = "payment_refunds"
    id = Column(mysql.BIGINT(unsigned=True), primary_key=True, autoincrement=True)
    payment_id = Column(mysql.BIGINT(unsigned=True), ForeignKey("payments.id", ondelete="RESTRICT", onupdate="CASCADE"), nullable=False)
    user_id = Column(mysql.BIGINT(unsigned=True), ForeignKey("users.id", ondelete="CASCADE", onupdate="CASCADE"), nullable=False)
    plan_id = Column(mysql.BIGINT(unsigned=True), ForeignKey("plans.id", ondelete="SET NULL", onupdate="CASCADE"), nullable=True)
    intended_poster_type = Column(String(10), nullable=True)
    original_payment_status = Column(String(20), nullable=False)
    review_reason = Column(String(255), nullable=True)
    status = Column(Enum("REQUESTED","PENDING","PROCESSED","FAILED"), nullable=False, server_default="REQUESTED")
    amount_paise = Column(BigInteger, nullable=False)
    provider = Column(String(50), nullable=False)
    provider_refund_id = Column(String(255), nullable=True)
    gateway_status = Column(String(30), nullable=True)
    failure_code = Column(String(100), nullable=True)
    admin_user_id = Column(mysql.BIGINT(unsigned=True), ForeignKey("users.id", ondelete="RESTRICT", onupdate="CASCADE"), nullable=False)
    admin_reason = Column(String(500), nullable=False)
    attempts = Column(Integer, nullable=False, server_default="0")
    requested_at = Column(DateTime, nullable=False)
    processed_at = Column(DateTime, nullable=True)
    updated_at = Column(DateTime, nullable=True)
    __table_args__ = (
        UniqueConstraint("payment_id", name="uk_payment_refunds_payment"),
        UniqueConstraint("provider", "provider_refund_id", name="uk_payment_refunds_provider_refund"),
        Index("idx_payment_refunds_status", "status"),
    )


class DealerPinSubscription(Base):
    """Independent per-PIN dealer subscription record with purchase & expiry dates.

    Each row grants access to one AgentLocationGroup PIN code for a single paid
    period (e.g. 30 or 60 days). Expired rows are retained permanently as
    purchase history and allow subsequent re-purchase as a new row.
    """

    __tablename__ = "dealer_pin_subscriptions"
    id = Column(mysql.BIGINT(unsigned=True), primary_key=True, autoincrement=True)
    user_id = Column(
        mysql.BIGINT(unsigned=True),
        ForeignKey("users.id", ondelete="CASCADE", onupdate="CASCADE"),
        nullable=False,
    )
    group_id = Column(
        mysql.BIGINT(unsigned=True),
        ForeignKey("agent_location_groups.id", ondelete="RESTRICT", onupdate="CASCADE"),
        nullable=False,
    )
    pincode = Column(String(6), nullable=False)
    subscription_id = Column(
        mysql.BIGINT(unsigned=True),
        ForeignKey("subscriptions.id", ondelete="CASCADE", onupdate="CASCADE"),
        nullable=False,
    )
    payment_id = Column(
        mysql.BIGINT(unsigned=True),
        ForeignKey("payments.id", ondelete="RESTRICT", onupdate="CASCADE"),
        nullable=False,
    )
    duration_days = Column(Integer, nullable=False)
    unit_price_paise = Column(BigInteger, nullable=False)
    purchased_at = Column(DateTime, nullable=False)
    expires_at = Column(DateTime, nullable=False)
    revoked_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, server_default=func.current_timestamp(), nullable=False)
    __table_args__ = (
        UniqueConstraint("payment_id", "group_id", name="uk_dps_payment_group"),
        Index("idx_dps_user_pin_exp", "user_id", "pincode", "expires_at"),
        Index("idx_dps_user_group_exp", "user_id", "group_id", "expires_at"),
        Index("idx_dps_subscription_id", "subscription_id"),
    )


class DealerAreaSubscription(Base):
    """q3r4s5t6u7v8: one paid Dealer entitlement for ONE area (a verified,
    published Location Master locality record) for one period.

    The area is the purchase unit; its PIN group, state and district are
    stored as they were at purchase (history stays readable if the catalogue
    changes). Rows are never updated except ``revoked_at`` and never deleted:
    expired rows are the purchase history, and a renewal is a NEW row.
    Access is granted at the area's PIN code (listings carry a postcode, not
    a locality), see services/brokers.active_dealer_pin_subscriptions."""

    __tablename__ = "dealer_area_subscriptions"
    id = Column(mysql.BIGINT(unsigned=True), primary_key=True, autoincrement=True)
    user_id = Column(mysql.BIGINT(unsigned=True), ForeignKey("users.id", ondelete="CASCADE", onupdate="CASCADE"), nullable=False)
    record_id = Column(mysql.BIGINT(unsigned=True), ForeignKey("location_master_records.id", ondelete="RESTRICT", onupdate="CASCADE"), nullable=False)
    group_id = Column(mysql.BIGINT(unsigned=True), ForeignKey("agent_location_groups.id", ondelete="RESTRICT", onupdate="CASCADE"), nullable=False)
    area_name = Column(String(255), nullable=False)
    pincode = Column(String(6), nullable=False)
    state = Column(String(100), nullable=False)
    district = Column(String(100), nullable=False)
    subscription_id = Column(mysql.BIGINT(unsigned=True), ForeignKey("subscriptions.id", ondelete="RESTRICT", onupdate="CASCADE"), nullable=False)
    payment_id = Column(mysql.BIGINT(unsigned=True), ForeignKey("payments.id", ondelete="RESTRICT", onupdate="CASCADE"), nullable=False)
    duration_days = Column(Integer, nullable=False)
    unit_price_paise = Column(BigInteger, nullable=False)
    purchased_at = Column(DateTime, nullable=False)
    expires_at = Column(DateTime, nullable=False)
    revoked_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, server_default=func.current_timestamp(), nullable=False)
    __table_args__ = (
        UniqueConstraint("payment_id", "record_id", name="uk_das_payment_record"),
        Index("idx_das_user_record_exp", "user_id", "record_id", "expires_at"),
        Index("idx_das_user_pin_exp", "user_id", "pincode", "expires_at"),
        Index("idx_das_subscription", "subscription_id"),
    )


class DealerAreaCheckoutItem(Base):
    """q3r4s5t6u7v8: the areas of one Dealer area checkout, written with the
    INITIATED payment. Verify and the webhook activate exactly these rows
    (the gateway order notes only cross-check count and total), so a large
    multi-area order never depends on provider note size limits."""

    __tablename__ = "dealer_area_checkout_items"
    id = Column(mysql.BIGINT(unsigned=True), primary_key=True, autoincrement=True)
    payment_id = Column(mysql.BIGINT(unsigned=True), ForeignKey("payments.id", ondelete="RESTRICT", onupdate="CASCADE"), nullable=False)
    record_id = Column(mysql.BIGINT(unsigned=True), ForeignKey("location_master_records.id", ondelete="RESTRICT", onupdate="CASCADE"), nullable=False)
    unit_price_paise = Column(BigInteger, nullable=False)
    created_at = Column(DateTime, server_default=func.current_timestamp(), nullable=False)
    __table_args__ = (UniqueConstraint("payment_id", "record_id", name="uk_daci_payment_record"),)


class FreePlanAllowance(Base):
    """Admin-configurable global free-plan allowances (OWNER, BUYER, BROKER)."""

    __tablename__ = "free_plan_allowances"
    role = Column(Enum("OWNER", "BUYER", "BROKER"), primary_key=True, nullable=False)
    allowance_limit = Column(Integer, nullable=False)
    version = Column(Integer, nullable=False, server_default="1", default=1)
    updated_by_user_id = Column(
        mysql.BIGINT(unsigned=True),
        ForeignKey("users.id", ondelete="SET NULL", onupdate="CASCADE"),
        nullable=True,
    )
    created_at = Column(DateTime, server_default=func.current_timestamp(), nullable=False)
    updated_at = Column(DateTime, server_default=func.current_timestamp(), nullable=False)


class DealerFreePinGrant(Base):
    """Tracks free PIN-group slots granted to each Dealer under the free allowance."""

    __tablename__ = "dealer_free_pin_grants"
    id = Column(mysql.BIGINT(unsigned=True), primary_key=True, autoincrement=True)
    user_id = Column(
        mysql.BIGINT(unsigned=True),
        ForeignKey("users.id", ondelete="CASCADE", onupdate="CASCADE"),
        nullable=False,
    )
    group_id = Column(
        mysql.BIGINT(unsigned=True),
        ForeignKey("agent_location_groups.id", ondelete="RESTRICT", onupdate="CASCADE"),
        nullable=False,
    )
    pincode = Column(String(6), nullable=False)
    postcode_id = Column(
        mysql.BIGINT(unsigned=True),
        ForeignKey("postcodes.id", ondelete="RESTRICT", onupdate="CASCADE"),
        nullable=True,
    )
    subscription_id = Column(
        mysql.BIGINT(unsigned=True),
        ForeignKey("subscriptions.id", ondelete="SET NULL", onupdate="CASCADE"),
        nullable=True,
    )
    granted_at = Column(DateTime, server_default=func.current_timestamp(), nullable=False)
    revoked_at = Column(DateTime, nullable=True)
    __table_args__ = (
        UniqueConstraint("user_id", "group_id", name="uk_dealer_free_pin_user_group"),
        Index("idx_dealer_free_pin_user", "user_id", "revoked_at"),
    )
