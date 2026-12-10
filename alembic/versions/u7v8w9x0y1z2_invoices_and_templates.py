"""Add invoice_templates, immutable invoices, and invoice_deliveries tables.

Revision ID: u7v8w9x0y1z2
Revises: t6u7v8w9x0y1
Create Date: 2026-12-10
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

revision = "u7v8w9x0y1z2"
down_revision = "t6u7v8w9x0y1"
branch_labels = None
depends_on = None


def _gst_inclusive_split(total_paise: int, cgst_rate: Decimal, sgst_rate: Decimal) -> tuple[int, int, int]:
    total = max(0, int(total_paise or 0))
    combined = cgst_rate + sgst_rate
    if total == 0 or combined <= Decimal("0"):
        return total, 0, 0
    taxable = int((Decimal(total) * Decimal("100") / (Decimal("100") + combined)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    tax_total = max(0, total - taxable)
    cgst = int((Decimal(tax_total) * cgst_rate / combined).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    sgst = max(0, tax_total - cgst)
    return taxable, cgst, sgst


def upgrade() -> None:
    op.create_table(
        "invoice_templates",
        sa.Column("id", mysql.BIGINT(unsigned=True), primary_key=True, autoincrement=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("status", sa.Enum("DRAFT", "PUBLISHED", "ARCHIVED"), nullable=False, server_default="DRAFT"),
        sa.Column("title", sa.String(80), nullable=False, server_default="Invoice"),
        sa.Column("brand_name", sa.String(120), nullable=False, server_default="RESTAMP"),
        sa.Column("legal_name", sa.String(180), nullable=False, server_default="RESTAMP Real Estate Marketplace"),
        sa.Column("address", sa.String(500), nullable=False, server_default="Chennai, Tamil Nadu, India"),
        sa.Column("email", sa.String(160), nullable=False, server_default="support@restamp.in"),
        sa.Column("contact_phone", sa.String(40), nullable=False, server_default=""),
        sa.Column("gstin", sa.String(20), nullable=False, server_default=""),
        sa.Column("cgst_bps", sa.Integer(), nullable=False, server_default="900"),
        sa.Column("sgst_bps", sa.Integer(), nullable=False, server_default="900"),
        sa.Column("accent_color", sa.String(16), nullable=False, server_default="#111111"),
        sa.Column("show_logo", sa.Boolean(), nullable=False, server_default=sa.text("1")),
        sa.Column("show_transaction_id", sa.Boolean(), nullable=False, server_default=sa.text("1")),
        sa.Column("show_payment_details", sa.Boolean(), nullable=False, server_default=sa.text("1")),
        sa.Column("notes", sa.String(1000), nullable=False, server_default=""),
        sa.Column("footer_text", sa.String(1000), nullable=False, server_default=""),
        sa.Column("logo_url", sa.String(500), nullable=True),
        sa.Column("updated_by_admin_id", mysql.BIGINT(unsigned=True), nullable=True),
        sa.Column("published_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["updated_by_admin_id"], ["users.id"], name="fk_invoice_templates_admin", ondelete="SET NULL", onupdate="CASCADE"),
        sa.UniqueConstraint("version", name="uk_invoice_templates_version"),
        sa.Index("idx_invoice_templates_status", "status", "version"),
    )

    op.create_table(
        "invoices",
        sa.Column("id", mysql.BIGINT(unsigned=True), primary_key=True, autoincrement=True),
        sa.Column("invoice_number", sa.String(64), nullable=False),
        sa.Column("payment_id", mysql.BIGINT(unsigned=True), nullable=False),
        sa.Column("user_id", mysql.BIGINT(unsigned=True), nullable=False),
        sa.Column("subscription_id", mysql.BIGINT(unsigned=True), nullable=True),
        sa.Column("template_id", mysql.BIGINT(unsigned=True), nullable=True),
        sa.Column("template_version", sa.Integer(), nullable=False),
        sa.Column("issued_at", sa.DateTime(), nullable=False),
        sa.Column("transaction_id", sa.String(120), nullable=True),
        sa.Column("provider", sa.String(30), nullable=False),
        sa.Column("plan_code", sa.String(50), nullable=True),
        sa.Column("plan_name", sa.String(120), nullable=True),
        sa.Column("plan_description", sa.String(255), nullable=True),
        sa.Column("customer_name", sa.String(160), nullable=True),
        sa.Column("customer_phone", sa.String(30), nullable=True),
        sa.Column("customer_email", sa.String(254), nullable=True),
        sa.Column("currency", sa.CHAR(3), nullable=False, server_default="INR"),
        sa.Column("gross_paise", sa.Integer(), nullable=False),
        sa.Column("taxable_paise", sa.Integer(), nullable=False),
        sa.Column("cgst_bps", sa.Integer(), nullable=False),
        sa.Column("sgst_bps", sa.Integer(), nullable=False),
        sa.Column("cgst_paise", sa.Integer(), nullable=False),
        sa.Column("sgst_paise", sa.Integer(), nullable=False),
        sa.Column("total_paise", sa.Integer(), nullable=False),
        sa.Column("is_gst_invoice", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("document_title", sa.String(80), nullable=False, server_default="Invoice"),
        sa.Column("template_snapshot", sa.JSON(), nullable=False),
        sa.Column("snapshot_payload", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["payment_id"], ["payments.id"], name="fk_invoices_payment", ondelete="RESTRICT", onupdate="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_invoices_user", ondelete="RESTRICT", onupdate="CASCADE"),
        sa.ForeignKeyConstraint(["subscription_id"], ["subscriptions.id"], name="fk_invoices_subscription", ondelete="SET NULL", onupdate="CASCADE"),
        sa.ForeignKeyConstraint(["template_id"], ["invoice_templates.id"], name="fk_invoices_template", ondelete="SET NULL", onupdate="CASCADE"),
        sa.UniqueConstraint("invoice_number", name="uk_invoices_number"),
        sa.UniqueConstraint("payment_id", name="uk_invoices_payment"),
        sa.Index("idx_invoices_user_issued", "user_id", "issued_at"),
        sa.Index("idx_invoices_customer_name", "customer_name"),
        sa.Index("idx_invoices_transaction_id", "transaction_id"),
        sa.Index("idx_invoices_issued_at", "issued_at"),
    )

    op.create_table(
        "invoice_deliveries",
        sa.Column("id", mysql.BIGINT(unsigned=True), primary_key=True, autoincrement=True),
        sa.Column("invoice_id", mysql.BIGINT(unsigned=True), nullable=False),
        sa.Column("user_id", mysql.BIGINT(unsigned=True), nullable=False),
        sa.Column("channel", sa.String(20), nullable=False, server_default="EMAIL"),
        sa.Column("recipient_email", sa.String(254), nullable=False),
        sa.Column("status", sa.Enum("QUEUED", "SENT", "FAILED"), nullable=False, server_default="QUEUED"),
        sa.Column("email_outbox_id", mysql.BIGINT(unsigned=True), nullable=True),
        sa.Column("provider_message_id", sa.String(191), nullable=True),
        sa.Column("error_message", sa.String(120), nullable=True),
        sa.Column("initiated_by_admin_id", mysql.BIGINT(unsigned=True), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("delivered_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["invoice_id"], ["invoices.id"], name="fk_invoice_deliveries_invoice", ondelete="CASCADE", onupdate="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_invoice_deliveries_user", ondelete="CASCADE", onupdate="CASCADE"),
        sa.ForeignKeyConstraint(["email_outbox_id"], ["email_outbox.id"], name="fk_invoice_deliveries_outbox", ondelete="SET NULL", onupdate="CASCADE"),
        sa.ForeignKeyConstraint(["initiated_by_admin_id"], ["users.id"], name="fk_invoice_deliveries_admin", ondelete="SET NULL", onupdate="CASCADE"),
        sa.Index("idx_invoice_deliveries_invoice", "invoice_id", "created_at"),
    )

    conn = op.get_bind()
    now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)

    conn.execute(
        sa.text(
            "INSERT INTO invoice_templates "
            "(version, status, title, brand_name, legal_name, address, email, contact_phone, gstin, "
            "cgst_bps, sgst_bps, accent_color, show_logo, show_transaction_id, show_payment_details, "
            "notes, footer_text, published_at, created_at, updated_at) "
            "VALUES (1, 'PUBLISHED', 'Invoice', 'RESTAMP', 'RESTAMP Real Estate Marketplace', "
            "'Chennai, Tamil Nadu, India', 'support@restamp.in', '', '', 900, 900, '#111111', "
            "1, 1, 1, '', '', :now, :now, :now)"
        ),
        {"now": now},
    )
    tpl_id = int(conn.execute(sa.text("SELECT id FROM invoice_templates WHERE version=1")).scalar())
    tpl_snap = {
        "version": 1,
        "title": "Invoice",
        "brand_name": "RESTAMP",
        "legal_name": "RESTAMP Real Estate Marketplace",
        "address": "Chennai, Tamil Nadu, India",
        "email": "support@restamp.in",
        "phone": "",
        "gstin": "",
        "cgst_rate": 9.0,
        "sgst_rate": 9.0,
        "accent_color": "#111111",
        "show_logo": True,
        "show_transaction_id": True,
        "show_payment_details": True,
        "notes": "",
        "footer_text": "",
        "logo_url": None,
    }
    tpl_snap_json = json.dumps(tpl_snap)

    # Backfill existing verified paid payments safely into immutable invoice snapshots.
    rows = conn.execute(
        sa.text(
            "SELECT p.id, p.user_id, p.plan_id, p.amount_paise, p.currency, p.provider, "
            "p.provider_payment_id, p.provider_order_id, p.paid_at, p.created_at, "
            "u.display_name, u.email AS user_email, pl.code AS plan_code, pl.name AS plan_name, pl.description AS plan_desc "
            "FROM payments p "
            "JOIN users u ON u.id = p.user_id "
            "LEFT JOIN plans pl ON pl.id = p.plan_id "
            "WHERE p.status = 'SUCCESS' AND p.provider NOT IN ('ADMIN', 'BYPASS', 'TRIAL') "
            "AND NOT EXISTS (SELECT 1 FROM invoices i WHERE i.payment_id = p.id)"
        )
    ).mappings().all()

    cgst_rate = Decimal("9.00")
    sgst_rate = Decimal("9.00")
    for r in rows:
        issued = r["paid_at"] or r["created_at"] or now
        pid = int(r["id"])
        uid = int(r["user_id"])
        sub_row = conn.execute(
            sa.text("SELECT id, start_date, end_date FROM subscriptions WHERE payment_id=:p ORDER BY id DESC LIMIT 1"),
            {"p": pid},
        ).mappings().first()
        email_addr = conn.execute(
            sa.text(
                "SELECT email FROM user_emails WHERE user_id=:u AND verified_at IS NOT NULL "
                "ORDER BY verified_at DESC LIMIT 1"
            ),
            {"u": uid},
        ).scalar() or r["user_email"]
        phone_val = conn.execute(
            sa.text(
                "SELECT provider_identifier FROM auth_identities "
                "WHERE user_id=:u AND provider='phone' ORDER BY id LIMIT 1"
            ),
            {"u": uid},
        ).scalar()
        total = int(r["amount_paise"] or 0)
        taxable, cgst, sgst = _gst_inclusive_split(total, cgst_rate, sgst_rate)
        txn_id = r["provider_payment_id"] or r["provider_order_id"] or f"PAY-{pid}"
        snap_payload = {
            "tax_mode": "GST_INCLUSIVE",
            "note": "GST is not applicable/charged separately: GSTIN is not configured (total matches amount paid).",
            "period_start": sub_row["start_date"].isoformat() if sub_row and sub_row["start_date"] else None,
            "period_end": sub_row["end_date"].isoformat() if sub_row and sub_row["end_date"] else None,
        }
        conn.execute(
            sa.text(
                "INSERT INTO invoices "
                "(invoice_number, payment_id, user_id, subscription_id, template_id, template_version, issued_at, "
                "transaction_id, provider, plan_code, plan_name, plan_description, customer_name, customer_phone, "
                "customer_email, currency, gross_paise, taxable_paise, cgst_bps, sgst_bps, cgst_paise, sgst_paise, "
                "total_paise, is_gst_invoice, document_title, template_snapshot, snapshot_payload, created_at) "
                "VALUES (:inv_no, :pid, :uid, :sid, :tid, 1, :issued, :txn, :prov, :pcode, :pname, :pdesc, "
                ":cname, :cphone, :cemail, :curr, :gross, :taxable, 900, 900, :cgst, :sgst, :total, 0, 'Invoice', "
                ":tsnap, :spayload, :now)"
            ),
            {
                "inv_no": f"RS-{issued:%Y}-{pid:06d}",
                "pid": pid,
                "uid": uid,
                "sid": int(sub_row["id"]) if sub_row else None,
                "tid": tpl_id,
                "issued": issued,
                "txn": str(txn_id)[:120],
                "prov": str(r["provider"])[:30],
                "pcode": r["plan_code"],
                "pname": r["plan_name"],
                "pdesc": r["plan_desc"],
                "cname": r["display_name"],
                "cphone": phone_val,
                "cemail": email_addr,
                "curr": r["currency"] or "INR",
                "gross": total,
                "taxable": taxable,
                "cgst": cgst,
                "sgst": sgst,
                "total": total,
                "tsnap": tpl_snap_json,
                "spayload": json.dumps(snap_payload),
                "now": now,
            },
        )


def downgrade() -> None:
    op.drop_constraint("fk_invoice_deliveries_admin", "invoice_deliveries", type_="foreignkey")
    op.drop_constraint("fk_invoice_deliveries_outbox", "invoice_deliveries", type_="foreignkey")
    op.drop_constraint("fk_invoice_deliveries_user", "invoice_deliveries", type_="foreignkey")
    op.drop_constraint("fk_invoice_deliveries_invoice", "invoice_deliveries", type_="foreignkey")
    op.drop_table("invoice_deliveries")

    op.drop_constraint("fk_invoices_template", "invoices", type_="foreignkey")
    op.drop_constraint("fk_invoices_subscription", "invoices", type_="foreignkey")
    op.drop_constraint("fk_invoices_user", "invoices", type_="foreignkey")
    op.drop_constraint("fk_invoices_payment", "invoices", type_="foreignkey")
    op.drop_table("invoices")

    op.drop_constraint("fk_invoice_templates_admin", "invoice_templates", type_="foreignkey")
    op.drop_table("invoice_templates")
