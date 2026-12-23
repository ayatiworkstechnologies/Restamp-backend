"""Immutable invoice issuance, versioned templates, search, PDF export & delivery."""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP

from fastapi import HTTPException, status
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..config import settings
from ..models import (
    AuditLog,
    AuthIdentity,
    EmailOutbox,
    Invoice,
    InvoiceDelivery,
    InvoiceTemplate,
    Payment,
    Plan,
    Subscription,
    User,
    UserEmail,
)
from . import email as email_svc
from . import email_providers, pdf as pdf_svc

log = logging.getLogger("restamp.invoices")

_GSTIN_RE = re.compile(r"^[0-9]{2}[A-Z0-9]{13}$")
_HEX_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
_UNPAID_PROVIDERS = ("SIMULATED", "BYPASS", "DEMO", "ADMIN", "FREE_TRIAL", "FREE_PLAN")

_KIND_TO_ROLE = {
    "buyer": "BUYER",
    "credits": "BUYER",
    "owner": "OWNER",
    "agent": "BROKER",
    "broker": "BROKER",
    "dealer": "BROKER",
}


def normalize_role_filter(role: str | None) -> str | None:
    if role is None:
        return None
    val = str(role).strip().upper()
    if val in ("DEALER", "AGENT"):
        val = "BROKER"
    if val not in ("BUYER", "OWNER", "BROKER"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Invalid role filter. Expected BUYER, OWNER, or BROKER.",
        )
    return val


def resolve_payment_role(payment: Payment, plan: Plan | None = None) -> str | None:
    """Reliably resolve the role tied to a payment without guessing unknown history."""
    if plan is not None and plan.role in ("BUYER", "OWNER", "BROKER"):
        return str(plan.role)
    meta = payment.checkout_metadata if isinstance(payment.checkout_metadata, dict) else None
    if meta:
        kind = str(meta.get("kind") or "").strip().lower()
        if kind in _KIND_TO_ROLE:
            return _KIND_TO_ROLE[kind]
    return None


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def _utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _is_valid_email(value: str) -> bool:
    try:
        email_svc.normalize_email(value)
        return True
    except ValueError:
        return False


def _rate_to_bps(rate: Decimal | float | int | None) -> int:
    return int((Decimal(str(rate or 0)) * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _bps_to_rate(bps: int | None) -> float:
    return round(int(bps or 0) / 100.0, 2)


def gst_inclusive_split(total_paise: int, cgst_rate: Decimal | float, sgst_rate: Decimal | float) -> tuple[int, int, int]:
    """Split a GST-inclusive gross amount into (taxable, cgst, sgst) integer paise.

    Invariant: taxable + cgst + sgst == total_paise always.
    """
    total = max(0, int(total_paise or 0))
    cr = Decimal(str(cgst_rate or 0))
    sr = Decimal(str(sgst_rate or 0))
    combined = cr + sr
    if total == 0 or combined <= Decimal("0"):
        return total, 0, 0
    taxable = int(
        (Decimal(total) * Decimal("100") / (Decimal("100") + combined)).quantize(
            Decimal("1"), rounding=ROUND_HALF_UP
        )
    )
    tax_total = max(0, total - taxable)
    cgst = int((Decimal(tax_total) * cr / combined).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    sgst = max(0, tax_total - cgst)
    return taxable, cgst, sgst


def _effective_document_title(raw_title: str | None, gstin: str | None) -> tuple[str, bool]:
    title = (raw_title or "Invoice").strip() or "Invoice"
    has_gstin = bool((gstin or "").strip())
    if not has_gstin:
        # Never label a document without a GSTIN as a GST Tax Invoice.
        lower = title.lower()
        if "tax invoice" in lower or "gst" in lower:
            title = "Invoice"
    return title[:80], has_gstin


def _template_audit(row: InvoiceTemplate | None) -> dict | None:
    if row is None:
        return None
    out = _template_out(row)
    for k in ("published_at", "created_at", "updated_at"):
        if isinstance(out.get(k), datetime):
            out[k] = out[k].isoformat()
    return out


def _template_out(row: InvoiceTemplate) -> dict:
    return {
        "id": int(row.id),
        "version": int(row.version),
        "status": row.status,
        "title": row.title,
        "brand_name": row.brand_name,
        "legal_name": row.legal_name,
        "address": row.address,
        "email": row.email,
        "phone": row.contact_phone,
        "gstin": row.gstin,
        "cgst_rate": _bps_to_rate(row.cgst_bps),
        "sgst_rate": _bps_to_rate(row.sgst_bps),
        "accent_color": row.accent_color,
        "show_logo": bool(row.show_logo),
        "show_transaction_id": bool(row.show_transaction_id),
        "show_payment_details": bool(row.show_payment_details),
        "notes": row.notes,
        "footer_text": row.footer_text,
        "logo_url": row.logo_url,
        "updated_by_admin_id": int(row.updated_by_admin_id) if row.updated_by_admin_id is not None else None,
        "published_at": _utc(row.published_at),
        "created_at": _utc(row.created_at),
        "updated_at": _utc(row.updated_at),
    }


def _ensure_default_published_template(db: Session) -> InvoiceTemplate:
    pub = (
        db.query(InvoiceTemplate)
        .filter(InvoiceTemplate.status == "PUBLISHED")
        .order_by(InvoiceTemplate.version.desc())
        .first()
    )
    if pub is not None:
        return pub
    now = _now()
    pub = InvoiceTemplate(
        version=1,
        status="PUBLISHED",
        title="Invoice",
        brand_name="RESTAMP",
        legal_name="RESTAMP Real Estate Marketplace",
        address="Chennai, Tamil Nadu, India",
        email=settings.EMAIL_SUPPORT or "support@restamp.in",
        contact_phone="",
        gstin="",
        cgst_bps=900,
        sgst_bps=900,
        accent_color="#111111",
        show_logo=True,
        show_transaction_id=True,
        show_payment_details=True,
        notes="",
        footer_text="",
        published_at=now,
        created_at=now,
        updated_at=now,
    )
    db.add(pub)
    db.flush()
    return pub


def get_template_state(db: Session) -> dict:
    pub = _ensure_default_published_template(db)
    draft = (
        db.query(InvoiceTemplate)
        .filter(InvoiceTemplate.status == "DRAFT")
        .order_by(InvoiceTemplate.version.desc())
        .first()
    )
    history = (
        db.query(InvoiceTemplate)
        .filter(InvoiceTemplate.status.in_(("PUBLISHED", "ARCHIVED")))
        .order_by(InvoiceTemplate.version.desc())
        .limit(20)
        .all()
    )
    return {
        "published": _template_out(pub),
        "draft": _template_out(draft) if draft is not None else None,
        "history": [_template_out(h) for h in history],
    }


def _validate_template_fields(data: dict) -> dict:
    title = str(data.get("title") or "").strip()
    brand_name = str(data.get("brand_name") or "").strip()
    legal_name = str(data.get("legal_name") or "").strip()
    address = str(data.get("address") or "").strip()
    email = str(data.get("email") or "").strip()
    phone = str(data.get("phone") or "").strip()
    gstin = str(data.get("gstin") or "").strip().upper()
    accent_color = str(data.get("accent_color") or "#111111").strip()
    notes = str(data.get("notes") or "").strip()
    footer_text = str(data.get("footer_text") or "").strip()
    logo_url = str(data.get("logo_url") or "").strip() or None

    if not title or not brand_name or not legal_name:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="title, brand_name, and legal_name are required",
        )
    if email and not _is_valid_email(email):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Invalid support email address")
    if gstin and not _GSTIN_RE.match(gstin):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="GSTIN must be 15 alphanumeric characters starting with 2 state digits",
        )
    if not _HEX_RE.match(accent_color):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="accent_color must be a #RRGGBB hex color")

    try:
        cgst = Decimal(str(data.get("cgst_rate") if data.get("cgst_rate") is not None else "9.00")).quantize(Decimal("0.01"))
        sgst = Decimal(str(data.get("sgst_rate") if data.get("sgst_rate") is not None else "9.00")).quantize(Decimal("0.01"))
    except Exception:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Invalid CGST/SGST rate")
    if cgst < Decimal("0") or sgst < Decimal("0") or (cgst + sgst) > Decimal("50"):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="GST rates must be non-negative and total <= 50%")

    return {
        "title": title[:80],
        "brand_name": brand_name[:120],
        "legal_name": legal_name[:180],
        "address": address[:500],
        "email": email[:160],
        "contact_phone": phone[:40],
        "gstin": gstin[:20],
        "cgst_bps": _rate_to_bps(cgst),
        "sgst_bps": _rate_to_bps(sgst),
        "accent_color": accent_color,
        "show_logo": bool(data.get("show_logo", True)),
        "show_transaction_id": bool(data.get("show_transaction_id", True)),
        "show_payment_details": bool(data.get("show_payment_details", True)),
        "notes": notes[:1000],
        "footer_text": footer_text[:1000],
        "logo_url": logo_url[:500] if logo_url else None,
    }


def save_template(db: Session, payload: dict, admin_user_id: int, *, publish: bool = False) -> dict:
    _ensure_default_published_template(db)
    clean = _validate_template_fields(payload)
    now = _now()

    draft = (
        db.query(InvoiceTemplate)
        .filter(InvoiceTemplate.status == "DRAFT")
        .order_by(InvoiceTemplate.version.desc())
        .with_for_update()
        .first()
    )
    prev_snapshot = _template_audit(draft)
    if draft is None:
        max_ver = int(db.query(InvoiceTemplate.version).order_by(InvoiceTemplate.version.desc()).with_for_update().first()[0])
        draft = InvoiceTemplate(version=max_ver + 1, status="DRAFT", created_at=now, updated_at=now, **clean)
        draft.updated_by_admin_id = admin_user_id
        db.add(draft)
    else:
        for k, v in clean.items():
            setattr(draft, k, v)
        draft.updated_by_admin_id = admin_user_id
        draft.updated_at = now
    db.flush()

    if publish:
        return _promote_draft(db, draft, admin_user_id, now)

    db.add(
        AuditLog(
            user_id=admin_user_id,
            action="INVOICE_TEMPLATE_DRAFT_SAVED",
            entity=f"invoice_template:{draft.id}",
            before_json=prev_snapshot,
            after_json=_template_audit(draft),
            created_at=now,
        )
    )
    db.flush()
    return get_template_state(db)


def _promote_draft(db: Session, draft: InvoiceTemplate, admin_user_id: int, now: datetime) -> dict:
    current_pub = (
        db.query(InvoiceTemplate)
        .filter(InvoiceTemplate.status == "PUBLISHED")
        .with_for_update()
        .all()
    )
    prev_pub = _template_audit(current_pub[0]) if current_pub else None
    for row in current_pub:
        row.status = "ARCHIVED"
        row.updated_at = now
    draft.status = "PUBLISHED"
    draft.published_at = now
    draft.updated_by_admin_id = admin_user_id
    draft.updated_at = now
    db.flush()

    db.add(
        AuditLog(
            user_id=admin_user_id,
            action="INVOICE_TEMPLATE_PUBLISHED",
            entity=f"invoice_template:{draft.id}",
            before_json=prev_pub,
            after_json=_template_audit(draft),
            created_at=now,
        )
    )
    db.flush()
    return get_template_state(db)


def publish_template_draft(db: Session, admin_user_id: int) -> dict:
    _ensure_default_published_template(db)
    draft = (
        db.query(InvoiceTemplate)
        .filter(InvoiceTemplate.status == "DRAFT")
        .order_by(InvoiceTemplate.version.desc())
        .with_for_update()
        .first()
    )
    if draft is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="No unpublished invoice template draft exists to publish.",
        )
    return _promote_draft(db, draft, admin_user_id, _now())


def ensure_invoice_for_payment(db: Session, payment: Payment) -> Invoice | None:
    """Create or return the immutable invoice snapshot for a verified SUCCESS payment.

    Historical invoices are NEVER overwritten once created. Updates to
    `invoice_templates` affect only future invoices issued after publish.
    """
    if payment.provider in _UNPAID_PROVIDERS or payment.status != "SUCCESS":
        return None
    existing = db.query(Invoice).filter(Invoice.payment_id == int(payment.id)).first()
    if existing is not None:
        return existing

    tpl = _ensure_default_published_template(db)
    user = db.get(User, int(payment.user_id))
    plan = db.get(Plan, int(payment.plan_id)) if payment.plan_id else None
    sub = (
        db.query(Subscription)
        .filter(Subscription.payment_id == int(payment.id))
        .order_by(Subscription.id.desc())
        .first()
    )
    verified_email = (
        db.query(UserEmail.email)
        .filter(UserEmail.user_id == int(payment.user_id), UserEmail.verified_at.isnot(None))
        .order_by(UserEmail.verified_at.desc())
        .scalar()
    )
    phone_val = (
        db.query(AuthIdentity.provider_identifier)
        .filter(AuthIdentity.user_id == int(payment.user_id), AuthIdentity.provider == "phone")
        .order_by(AuthIdentity.id)
        .scalar()
    )

    now = _now()
    issued = payment.paid_at or payment.created_at or now
    total_paise = int(payment.amount_paise or 0)
    cgst_rate = Decimal(int(tpl.cgst_bps or 0)) / Decimal("100")
    sgst_rate = Decimal(int(tpl.sgst_bps or 0)) / Decimal("100")
    taxable_paise, cgst_paise, sgst_paise = gst_inclusive_split(total_paise, cgst_rate, sgst_rate)
    doc_title, is_gst = _effective_document_title(tpl.title, tpl.gstin)
    txn_id = payment.provider_payment_id or payment.provider_order_id or f"PAY-{int(payment.id)}"

    tpl_snapshot = {
        "version": int(tpl.version),
        "title": doc_title,
        "brand_name": tpl.brand_name,
        "legal_name": tpl.legal_name,
        "address": tpl.address,
        "email": tpl.email,
        "phone": tpl.contact_phone,
        "gstin": tpl.gstin,
        "cgst_rate": _bps_to_rate(tpl.cgst_bps),
        "sgst_rate": _bps_to_rate(tpl.sgst_bps),
        "accent_color": tpl.accent_color,
        "show_logo": bool(tpl.show_logo),
        "show_transaction_id": bool(tpl.show_transaction_id),
        "show_payment_details": bool(tpl.show_payment_details),
        "notes": tpl.notes,
        "footer_text": tpl.footer_text,
        "logo_url": tpl.logo_url,
    }
    snap_payload = {
        "tax_mode": "GST_INCLUSIVE",
        "note": (
            "GST breakdown is included in the total paid amount."
            if is_gst
            else "GST is not applicable/charged separately: GSTIN is not configured (total matches amount paid)."
        ),
        "plan_role": resolve_payment_role(payment, plan),
        "period_start": sub.start_date.isoformat() if sub and sub.start_date else None,
        "period_end": sub.end_date.isoformat() if sub and sub.end_date else None,
        "razorpay_order_id": payment.provider_order_id,
    }

    row = Invoice(
        invoice_number=f"RS-{issued:%Y}-{int(payment.id):06d}",
        payment_id=int(payment.id),
        user_id=int(payment.user_id),
        subscription_id=int(sub.id) if sub is not None else None,
        template_id=int(tpl.id),
        template_version=int(tpl.version),
        issued_at=issued,
        transaction_id=str(txn_id)[:120],
        provider=str(payment.provider)[:30],
        plan_code=(sub.snapshot_plan_name and plan.code) if (sub and plan) else (plan.code if plan else None),
        plan_name=(sub.snapshot_plan_name if sub and sub.snapshot_plan_name else (plan.name if plan else None)),
        plan_description=plan.description if plan else None,
        customer_name=(user.display_name[:160] if user and user.display_name else None),
        customer_phone=(phone_val[:30] if phone_val else None),
        customer_email=((verified_email or (user.email if user else None) or "")[:254] or None),
        currency=(payment.currency or "INR")[:3],
        gross_paise=total_paise,
        taxable_paise=taxable_paise,
        cgst_bps=int(tpl.cgst_bps or 0),
        sgst_bps=int(tpl.sgst_bps or 0),
        cgst_paise=cgst_paise,
        sgst_paise=sgst_paise,
        total_paise=total_paise,
        is_gst_invoice=is_gst,
        document_title=doc_title,
        template_snapshot=tpl_snapshot,
        snapshot_payload=snap_payload,
        created_at=now,
    )
    sp = db.begin_nested()
    try:
        db.add(row)
        db.flush()
        sp.commit()
        return row
    except IntegrityError:
        sp.rollback()
        return db.query(Invoice).filter(Invoice.payment_id == int(payment.id)).first()


def _delivery_out(d: InvoiceDelivery) -> dict:
    return {
        "id": int(d.id),
        "invoice_id": int(d.invoice_id),
        "channel": d.channel,
        "recipient_email": d.recipient_email,
        "status": d.status,
        "email_outbox_id": int(d.email_outbox_id) if d.email_outbox_id is not None else None,
        "provider_message_id": d.provider_message_id,
        "error_message": d.error_message,
        "initiated_by_admin_id": int(d.initiated_by_admin_id) if d.initiated_by_admin_id is not None else None,
        "created_at": _utc(d.created_at),
        "delivered_at": _utc(d.delivered_at),
    }


def _invoice_out(inv: Invoice, deliveries: list[InvoiceDelivery] | None = None) -> dict:
    return {
        "id": int(inv.id),
        "invoice_number": inv.invoice_number,
        "payment_id": int(inv.payment_id),
        "user_id": int(inv.user_id),
        "subscription_id": int(inv.subscription_id) if inv.subscription_id is not None else None,
        "template_id": int(inv.template_id) if inv.template_id is not None else None,
        "template_version": int(inv.template_version),
        "issued_at": _utc(inv.issued_at),
        "transaction_id": inv.transaction_id,
        "provider": inv.provider,
        "plan_code": inv.plan_code,
        "plan_name": inv.plan_name,
        "plan_description": inv.plan_description,
        "customer_name": inv.customer_name,
        "customer_phone": inv.customer_phone,
        "customer_email": inv.customer_email,
        "currency": inv.currency,
        "gross_paise": int(inv.gross_paise),
        "taxable_paise": int(inv.taxable_paise),
        "cgst_rate": _bps_to_rate(inv.cgst_bps),
        "sgst_rate": _bps_to_rate(inv.sgst_bps),
        "cgst_paise": int(inv.cgst_paise),
        "sgst_paise": int(inv.sgst_paise),
        "total_paise": int(inv.total_paise),
        "is_gst_invoice": bool(inv.is_gst_invoice),
        "document_title": inv.document_title,
        "template_snapshot": dict(inv.template_snapshot or {}),
        "snapshot_payload": dict(inv.snapshot_payload or {}),
        "created_at": _utc(inv.created_at),
        "deliveries": [_delivery_out(d) for d in (deliveries or [])],
    }


def search_invoices(
    db: Session,
    *,
    user_id: int | None = None,
    customer_name: str | None = None,
    transaction_id: str | None = None,
    q: str | None = None,
    provider: str | None = None,
    page: int = 1,
    page_size: int = 20,
) -> dict:
    qry = db.query(Invoice)
    if user_id is not None:
        qry = qry.filter(Invoice.user_id == int(user_id))
    if customer_name and customer_name.strip():
        like = f"%{customer_name.strip()}%"
        qry = qry.filter(or_(Invoice.customer_name.ilike(like), Invoice.customer_phone.ilike(like)))
    if transaction_id and transaction_id.strip():
        txn = f"%{transaction_id.strip()}%"
        qry = qry.filter(or_(Invoice.transaction_id.ilike(txn), Invoice.invoice_number.ilike(txn)))
    if provider and provider.strip():
        qry = qry.filter(Invoice.provider == provider.strip().upper())
    if q and q.strip():
        s = q.strip()
        like = f"%{s}%"
        clauses = [
            Invoice.invoice_number.ilike(like),
            Invoice.transaction_id.ilike(like),
            Invoice.customer_name.ilike(like),
            Invoice.customer_phone.ilike(like),
            Invoice.customer_email.ilike(like),
            Invoice.plan_name.ilike(like),
        ]
        if s.isdigit():
            clauses.append(Invoice.user_id == int(s))
            clauses.append(Invoice.payment_id == int(s))
        qry = qry.filter(or_(*clauses))

    total = qry.count()
    rows = (
        qry.order_by(Invoice.issued_at.desc(), Invoice.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    inv_ids = [int(r.id) for r in rows]
    deliv_map: dict[int, list[InvoiceDelivery]] = {i: [] for i in inv_ids}
    if inv_ids:
        for d in (
            db.query(InvoiceDelivery)
            .filter(InvoiceDelivery.invoice_id.in_(inv_ids))
            .order_by(InvoiceDelivery.id.desc())
            .all()
        ):
            deliv_map.setdefault(int(d.invoice_id), []).append(d)
    return {
        "items": [_invoice_out(r, deliv_map.get(int(r.id), [])) for r in rows],
        "total": int(total),
        "page": page,
        "page_size": page_size,
    }


def _resolve_invoice_or_404(db: Session, invoice_id: int) -> Invoice:
    inv = db.get(Invoice, int(invoice_id))
    if inv is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invoice not found")
    return inv


def get_invoice_detail(db: Session, invoice_id: int) -> dict:
    inv = _resolve_invoice_or_404(db, invoice_id)
    deliveries = (
        db.query(InvoiceDelivery)
        .filter(InvoiceDelivery.invoice_id == int(inv.id))
        .order_by(InvoiceDelivery.id.desc())
        .all()
    )
    out = _invoice_out(inv, deliveries)
    pay = db.get(Payment, int(inv.payment_id))
    if pay is not None:
        out["payment"] = {
            "id": int(pay.id),
            "provider": pay.provider,
            "status": pay.status,
            "provider_payment_id": pay.provider_payment_id,
            "provider_order_id": pay.provider_order_id,
            "amount_paise": int(pay.amount_paise),
            "paid_at": _utc(pay.paid_at),
        }
    return out


def render_invoice_pdf_bytes(db: Session, invoice_id: int) -> tuple[str, bytes]:
    inv = _resolve_invoice_or_404(db, invoice_id)
    data = _invoice_out(inv)
    return f"{inv.invoice_number}.pdf", pdf_svc.render_invoice_pdf(data)


def render_user_payment_invoice_pdf(
    db: Session,
    user_id: int,
    payment_id: int,
    *,
    role: str | None = None,
) -> tuple[str, bytes]:
    row = db.get(Payment, int(payment_id))
    if row is None or row.user_id != user_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    norm_role = normalize_role_filter(role)
    if norm_role is not None:
        plan = db.get(Plan, int(row.plan_id)) if row.plan_id else None
        if resolve_payment_role(row, plan) != norm_role:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    if row.provider in _UNPAID_PROVIDERS or row.status != "SUCCESS":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An invoice is available once the payment has succeeded.",
        )
    inv = ensure_invoice_for_payment(db, row)
    if inv is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invoice not found")
    data = _invoice_out(inv)
    return f"{inv.invoice_number}.pdf", pdf_svc.render_invoice_pdf(data)


def queue_automatic_invoice_email(
    db: Session,
    invoice: Invoice | None,
    *,
    role: str | None = None,
) -> dict:
    """Idempotently queue the verified payment invoice PDF email to the user's
    registered email address. Never raises so payment activation cannot be reversed."""
    if invoice is None:
        return {"queued": False, "reason": "no_invoice"}
    if invoice.provider in _UNPAID_PROVIDERS:
        return {"queued": False, "reason": "unpaid_provider"}
    if not email_providers.get_provider().enabled:
        log.warning("Invoice email skipped for %s: email provider is disabled", invoice.invoice_number)
        return {"queued": False, "reason": "email_disabled"}

    dedupe_key = f"invoice:{int(invoice.id)}:auto_delivery"
    existing = (
        db.query(EmailOutbox)
        .filter(EmailOutbox.user_id == int(invoice.user_id), EmailOutbox.dedupe_key == dedupe_key)
        .first()
    )
    if existing is not None:
        return {"queued": False, "reason": "already_queued", "outbox_id": int(existing.id)}

    verified_email = (
        db.query(UserEmail.email)
        .filter(UserEmail.user_id == int(invoice.user_id), UserEmail.verified_at.isnot(None))
        .order_by(UserEmail.verified_at.desc())
        .scalar()
    )
    user_row = db.get(User, int(invoice.user_id))
    target_email = (verified_email or (user_row.email if user_row else None) or invoice.customer_email or "").strip().lower()
    if not target_email or not _is_valid_email(target_email):
        log.warning("Invoice email skipped for %s: no valid registered email for user %s", invoice.invoice_number, invoice.user_id)
        return {"queued": False, "reason": "no_recipient_email"}

    snap = invoice.snapshot_payload if isinstance(invoice.snapshot_payload, dict) else {}
    resolved_role = (role or snap.get("plan_role") or "").upper()
    role_label = {"BUYER": "Buyer", "OWNER": "Owner", "BROKER": "Dealer"}.get(resolved_role, "Account")
    target_kind = {"BUYER": "BUYER_PLANS", "OWNER": "OWNER_PAYMENTS"}.get(resolved_role, "ACCOUNT")
    amount_rupees = int(invoice.total_paise or 0) / 100.0
    plan_label = invoice.plan_name or invoice.plan_code or "Subscription Plan"
    message = (
        f"Thank you for your {role_label} purchase on RESTAMP. "
        f"Your invoice {invoice.invoice_number} for {plan_label} "
        f"(Payment ref: {invoice.transaction_id or '-'}, Amount: INR {amount_rupees:,.2f}) is attached as a PDF."
    )

    now = _now()
    sp = db.begin_nested()
    try:
        delivery = InvoiceDelivery(
            invoice_id=int(invoice.id),
            user_id=int(invoice.user_id),
            channel="EMAIL",
            recipient_email=target_email[:254],
            status="QUEUED",
            initiated_by_admin_id=None,
            created_at=now,
        )
        db.add(delivery)
        db.flush()

        outbox = EmailOutbox(
            user_id=int(invoice.user_id),
            notification_id=None,
            category="ACCOUNT",
            template="INVOICE_DELIVERY",
            to_email=target_email[:254],
            payload={
                "invoice_id": int(invoice.id),
                "delivery_id": int(delivery.id),
                "message": message,
                "target": target_kind,
            },
            dedupe_key=dedupe_key,
            status="PENDING",
            attempts=0,
            next_attempt_at=now,
            created_at=now,
        )
        db.add(outbox)
        db.flush()

        delivery.email_outbox_id = int(outbox.id)
        db.flush()
        sp.commit()
    except IntegrityError:
        sp.rollback()
        existing_after = (
            db.query(EmailOutbox)
            .filter(EmailOutbox.user_id == int(invoice.user_id), EmailOutbox.dedupe_key == dedupe_key)
            .first()
        )
        return {
            "queued": False,
            "reason": "already_queued",
            "outbox_id": int(existing_after.id) if existing_after is not None else None,
        }
    except Exception as exc:
        sp.rollback()
        log.error("Failed to queue automatic invoice email for %s: %s", invoice.invoice_number, type(exc).__name__)
        return {"queued": False, "reason": "enqueue_error"}

    try:
        from ..worker import wake_email_worker
        wake_email_worker()
    except Exception:
        pass

    return {"queued": True, "delivery_id": int(delivery.id), "outbox_id": int(outbox.id), "recipient_email": target_email[:254]}


def deliver_invoice(
    db: Session,
    invoice_id: int,
    admin_user_id: int,
    *,
    recipient_email: str | None = None,
) -> dict:
    inv = _resolve_invoice_or_404(db, invoice_id)
    if not email_providers.get_provider().enabled:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Email delivery is not configured on the server.",
        )

    target_email = (recipient_email or "").strip().lower()
    if not target_email:
        verified = (
            db.query(UserEmail.email)
            .filter(UserEmail.user_id == int(inv.user_id), UserEmail.verified_at.isnot(None))
            .order_by(UserEmail.verified_at.desc())
            .scalar()
        )
        target_email = (verified or inv.customer_email or "").strip().lower()
    if not target_email or not _is_valid_email(target_email):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Customer does not have a valid email address; provide recipient_email.",
        )

    now = _now()
    delivery = InvoiceDelivery(
        invoice_id=int(inv.id),
        user_id=int(inv.user_id),
        channel="EMAIL",
        recipient_email=target_email[:254],
        status="QUEUED",
        initiated_by_admin_id=admin_user_id,
        created_at=now,
    )
    db.add(delivery)
    db.flush()

    amount_rupees = int(inv.total_paise or 0) / 100.0
    outbox = EmailOutbox(
        user_id=int(inv.user_id),
        notification_id=None,
        category="ACCOUNT",
        template="INVOICE_DELIVERY",
        to_email=target_email[:254],
        payload={
            "invoice_id": int(inv.id),
            "delivery_id": int(delivery.id),
            "message": f"Your payment invoice {inv.invoice_number} for INR {amount_rupees:,.2f} is attached.",
            "target": "ACCOUNT",
        },
        dedupe_key=f"invoice:{int(inv.id)}:deliver:{int(delivery.id)}",
        status="PENDING",
        attempts=0,
        next_attempt_at=now,
        created_at=now,
    )
    db.add(outbox)
    db.flush()

    delivery.email_outbox_id = int(outbox.id)
    db.add(
        AuditLog(
            user_id=admin_user_id,
            action="INVOICE_DELIVERY_QUEUED",
            entity=f"invoice:{inv.id}",
            before_json=None,
            after_json={"delivery_id": int(delivery.id), "invoice_number": inv.invoice_number, "channel": "EMAIL"},
            created_at=now,
        )
    )
    db.flush()

    try:
        from ..worker import wake_email_worker
        wake_email_worker()
    except Exception:
        pass

    return _delivery_out(delivery)


def sync_invoice_delivery_from_outbox(db: Session, outbox_id: int, values: dict) -> None:
    """Update invoice_deliveries when an EmailOutbox row reaches SENT or final FAILED."""
    final_status = values.get("status")
    if final_status not in ("SENT", "FAILED"):
        return
    delivery = (
        db.query(InvoiceDelivery)
        .filter(InvoiceDelivery.email_outbox_id == int(outbox_id))
        .first()
    )
    if delivery is None:
        return
    if final_status == "SENT":
        delivery.status = "SENT"
        delivery.provider_message_id = values.get("provider_message_id")
        delivery.delivered_at = values.get("sent_at") or _now()
        delivery.error_message = None
    else:
        delivery.status = "FAILED"
        err = values.get("last_error")
        delivery.error_message = str(err)[:120] if err else "delivery_failed"
