"""Invoice template versioning, immutable invoices, and delivery audit models."""
from __future__ import annotations

from sqlalchemy import (
    JSON,
    Boolean,
    CHAR,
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


class InvoiceTemplate(Base):
    __tablename__ = "invoice_templates"
    id = Column(mysql.BIGINT(unsigned=True), primary_key=True, autoincrement=True)
    version = Column(Integer, nullable=False)
    status = Column(Enum("DRAFT", "PUBLISHED", "ARCHIVED"), nullable=False, server_default="DRAFT")
    title = Column(String(80), nullable=False, server_default="Invoice")
    brand_name = Column(String(120), nullable=False, server_default="RESTAMP")
    legal_name = Column(String(180), nullable=False, server_default="RESTAMP Real Estate Marketplace")
    address = Column(String(500), nullable=False, server_default="Chennai, Tamil Nadu, India")
    email = Column(String(160), nullable=False, server_default="support@restamp.in")
    contact_phone = Column(String(40), nullable=False, server_default="")
    gstin = Column(String(20), nullable=False, server_default="")
    cgst_bps = Column(Integer, nullable=False, server_default="900")
    sgst_bps = Column(Integer, nullable=False, server_default="900")
    accent_color = Column(String(16), nullable=False, server_default="#111111")
    show_logo = Column(Boolean, nullable=False, server_default=text("1"))
    show_transaction_id = Column(Boolean, nullable=False, server_default=text("1"))
    show_payment_details = Column(Boolean, nullable=False, server_default=text("1"))
    notes = Column(String(1000), nullable=False, server_default="")
    footer_text = Column(String(1000), nullable=False, server_default="")
    logo_url = Column(String(500), nullable=True)
    updated_by_admin_id = Column(
        mysql.BIGINT(unsigned=True),
        ForeignKey("users.id", ondelete="SET NULL", onupdate="CASCADE"),
        nullable=True,
    )
    published_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False)
    updated_at = Column(DateTime, nullable=False)
    __table_args__ = (
        UniqueConstraint("version", name="uk_invoice_templates_version"),
        Index("idx_invoice_templates_status", "status", "version"),
    )


class Invoice(Base):
    __tablename__ = "invoices"
    id = Column(mysql.BIGINT(unsigned=True), primary_key=True, autoincrement=True)
    invoice_number = Column(String(64), nullable=False)
    payment_id = Column(
        mysql.BIGINT(unsigned=True),
        ForeignKey("payments.id", ondelete="RESTRICT", onupdate="CASCADE"),
        nullable=False,
    )
    user_id = Column(
        mysql.BIGINT(unsigned=True),
        ForeignKey("users.id", ondelete="RESTRICT", onupdate="CASCADE"),
        nullable=False,
    )
    subscription_id = Column(
        mysql.BIGINT(unsigned=True),
        ForeignKey("subscriptions.id", ondelete="SET NULL", onupdate="CASCADE"),
        nullable=True,
    )
    template_id = Column(
        mysql.BIGINT(unsigned=True),
        ForeignKey("invoice_templates.id", ondelete="SET NULL", onupdate="CASCADE"),
        nullable=True,
    )
    template_version = Column(Integer, nullable=False)
    issued_at = Column(DateTime, nullable=False)
    transaction_id = Column(String(120), nullable=True)
    provider = Column(String(30), nullable=False)
    plan_code = Column(String(50), nullable=True)
    plan_name = Column(String(120), nullable=True)
    plan_description = Column(String(255), nullable=True)
    customer_name = Column(String(160), nullable=True)
    customer_phone = Column(String(30), nullable=True)
    customer_email = Column(String(254), nullable=True)
    currency = Column(CHAR(3), nullable=False, server_default="INR")
    gross_paise = Column(Integer, nullable=False)
    taxable_paise = Column(Integer, nullable=False)
    cgst_bps = Column(Integer, nullable=False)
    sgst_bps = Column(Integer, nullable=False)
    cgst_paise = Column(Integer, nullable=False)
    sgst_paise = Column(Integer, nullable=False)
    total_paise = Column(Integer, nullable=False)
    is_gst_invoice = Column(Boolean, nullable=False, server_default=text("0"))
    document_title = Column(String(80), nullable=False, server_default="Invoice")
    template_snapshot = Column(JSON, nullable=False)
    snapshot_payload = Column(JSON, nullable=False)
    created_at = Column(DateTime, nullable=False)
    __table_args__ = (
        UniqueConstraint("invoice_number", name="uk_invoices_number"),
        UniqueConstraint("payment_id", name="uk_invoices_payment"),
        Index("idx_invoices_user_issued", "user_id", "issued_at"),
        Index("idx_invoices_customer_name", "customer_name"),
        Index("idx_invoices_transaction_id", "transaction_id"),
        Index("idx_invoices_issued_at", "issued_at"),
    )


class InvoiceDelivery(Base):
    __tablename__ = "invoice_deliveries"
    id = Column(mysql.BIGINT(unsigned=True), primary_key=True, autoincrement=True)
    invoice_id = Column(
        mysql.BIGINT(unsigned=True),
        ForeignKey("invoices.id", ondelete="CASCADE", onupdate="CASCADE"),
        nullable=False,
    )
    user_id = Column(
        mysql.BIGINT(unsigned=True),
        ForeignKey("users.id", ondelete="CASCADE", onupdate="CASCADE"),
        nullable=False,
    )
    channel = Column(String(20), nullable=False, server_default="EMAIL")
    recipient_email = Column(String(254), nullable=False)
    status = Column(Enum("QUEUED", "SENT", "FAILED"), nullable=False, server_default="QUEUED")
    email_outbox_id = Column(
        mysql.BIGINT(unsigned=True),
        ForeignKey("email_outbox.id", ondelete="SET NULL", onupdate="CASCADE"),
        nullable=True,
    )
    provider_message_id = Column(String(191), nullable=True)
    error_message = Column(String(120), nullable=True)
    initiated_by_admin_id = Column(
        mysql.BIGINT(unsigned=True),
        ForeignKey("users.id", ondelete="SET NULL", onupdate="CASCADE"),
        nullable=True,
    )
    created_at = Column(DateTime, nullable=False)
    delivered_at = Column(DateTime, nullable=True)
    __table_args__ = (
        Index("idx_invoice_deliveries_invoice", "invoice_id", "created_at"),
    )
