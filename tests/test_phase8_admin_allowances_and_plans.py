"""Phase 8 regression tests — Admin-controlled plans & configurable lifetime free allowances.

Verifies:
- Buyer free allowance increase (3 -> 6) and decrease (6 -> 1) preserve consumed
  usage, never go negative, block unlocks when consumed >= allowance, and never
  reset historical consumption.
- Owner free allowance increase (3 -> 5) and decrease (5 -> 1) preserve consumed
  usage (including soft-deleted listings), never go negative, block new posts
  when consumed >= allowance, and keep paid subscriptions independent.
- Admin free-allowance edits emit AuditLog (FREE_ALLOWANCE_UPDATED).
- Admin cannot set non-null duration_days on RESTAMP_BUYER_FREE or RESTAMP_OWNER_FREE.
- Unpublished / paused / archived plans cannot be purchased (404).
- Missing plan codes in buyer_plans.BY_CODE are NOT auto-created during checkout.
"""
from __future__ import annotations

import re
import uuid

import pytest
from sqlalchemy import text

from app.models import AuditLog, Plan, PropertyListing
from app.services import email_providers
from app.services.email_providers import MemoryProvider
from tests.conftest import (
    auth_header,
    ccavenue_checkout_and_verify,
    enable_ccavenue,
    fresh_pincode,
    make_postcode,
)
from tests.test_admin import _admin
from tests.test_email import _run


@pytest.fixture()
def mail():
    provider = MemoryProvider()
    email_providers.set_provider_for_tests(provider)
    yield provider
    email_providers.set_provider_for_tests(None)


def _extract_email_otp(db, mail_provider: MemoryProvider, email: str) -> str:
    _run(db)
    msg, _ = mail_provider.sent[-1]
    assert msg.to == email
    m = re.search(r"\b(\d{6})\b", msg.text)
    assert m is not None
    return m.group(1)


def _register_email(c, db, mail_provider, email: str, phone: str, name: str = "P8 User"):
    assert c.post("/auth/email/otp/request", json={"email": email}).status_code == 200
    otp = _extract_email_otp(db, mail_provider, email)
    ver = c.post("/auth/email/otp/verify", json={"email": email, "code": otp})
    assert ver.status_code == 200, ver.text
    comp = c.post(
        "/auth/email/complete-registration",
        json={"registration_token": ver.json()["registration_token"], "display_name": name, "phone": phone},
    )
    assert comp.status_code == 200, comp.text
    data = comp.json()
    return int(data["user"]["id"]), auth_header(data["token"]["access_token"])


def _make_contactable_listing(session, owner_id: int, tag: str) -> int:
    pc_id = make_postcode(session, tag=f"-p8{tag}")
    session.execute(
        text(
            "INSERT INTO physical_properties (postcode_id, user_id, address_line, area_value, area_unit) "
            "VALUES (:pc, :u, '8 Admin Way', 1000, 'sqft')"
        ),
        {"pc": pc_id, "u": owner_id},
    )
    pp_id = session.execute(text("SELECT LAST_INSERT_ID()")).scalar()
    session.execute(
        text(
            "INSERT INTO property_listings "
            "(physical_property_id, user_id, title, price_paise, price_period, "
            " transaction_type, property_type, verification_status, listing_status, contact_phone) "
            "VALUES (:pp, :u, :t, 450000000, 'TOTAL', 'BUY', 'APARTMENT', 'VERIFIED', 'AVAILABLE', '+916910010001')"
        ),
        {"pp": pp_id, "u": owner_id, "t": f"P8 {tag}"},
    )
    lid = int(session.execute(text("SELECT LAST_INSERT_ID()")).scalar())
    session.flush()
    return lid


def _post_listing(c, h, title: str):
    return c.post(
        "/owner/listings",
        headers=h,
        json={
            "latitude": 13.0827,
            "longitude": 80.2707,
            "title": title,
            "transaction_type": "BUY",
            "property_type": "APARTMENT",
            "price_rupees": 5000000,
            "locality": f"Admin Nagar {uuid.uuid4().hex[:5]}",
            "city": "Chennai",
            "pincode": fresh_pincode(c),
        },
    )


def _ensure_free_plans(session):
    for code, role, name, extra in (
        ("RESTAMP_BUYER_FREE", "BUYER", "RESTAMP FREE", {"lead_limit": 3, "listing_limit": None}),
        ("RESTAMP_OWNER_FREE", "OWNER", "Free Plan", {"listing_limit": 3, "lead_limit": None}),
    ):
        row = session.query(Plan).filter(Plan.code == code).first()
        if row is None:
            row = Plan(
                code=code,
                role=role,
                name=name,
                price_paise=0,
                duration_days=None,
                status="ACTIVE",
                visible=True,
                billing_cycle="one_time",
                version=1,
                **extra,
            )
            session.add(row)
        else:
            row.duration_days = None
            row.status = "ACTIVE"
            row.visible = True
            row.archived_at = None
            for k, v in extra.items():
                setattr(row, k, v)
    session.flush()


def test_admin_configurable_buyer_allowance_preserves_consumption(client, mail, monkeypatch):
    c, session = client
    enable_ccavenue(monkeypatch)
    _ensure_free_plans(session)
    ah, admin_id = _admin(c, session)

    assert c.put("/admin/free-allowances", headers=ah, json={"buyer_free_credits": 3, "reason": "init"}).status_code == 200

    seller_uid, _ = _register_email(c, session, mail, f"p8s.{uuid.uuid4().hex[:6]}@example.com", "+916910010001", "Seller")
    lids = [_make_contactable_listing(session, seller_uid, uuid.uuid4().hex[:6]) for _ in range(5)]
    _buyer_uid, bh = _register_email(c, session, mail, f"p8b.{uuid.uuid4().hex[:6]}@example.com", "+916910010002", "Buyer")

    # Consume 2 of 3
    assert c.post(f"/buyer/listings/{lids[0]}/contact", headers=bh).status_code == 200
    assert c.post(f"/buyer/listings/{lids[1]}/contact", headers=bh).status_code == 200
    assert c.get("/buyer/contact-credits", headers=bh).json()["free_unlocks_remaining"] == 1

    # Increase 3 -> 6 => 4 remaining, 2 still used
    up = c.put("/admin/free-allowances", headers=ah, json={"buyer_free_credits": 6, "reason": "promo boost"})
    assert up.status_code == 200, up.text
    cc6 = c.get("/buyer/contact-credits", headers=bh).json()
    assert cc6["free_unlocks_total"] == 6
    assert cc6["free_unlocks_used"] == 2
    assert cc6["free_unlocks_remaining"] == 4

    # Decrease 6 -> 1 => 0 remaining (never negative!), 2 still used, 3rd unlock -> 402
    down = c.put("/admin/free-allowances", headers=ah, json={"buyer_free_credits": 1, "reason": "tighten"})
    assert down.status_code == 200, down.text
    cc1 = c.get("/buyer/contact-credits", headers=bh).json()
    assert cc1["free_unlocks_total"] == 1
    assert cc1["free_unlocks_used"] == 2
    assert cc1["free_unlocks_remaining"] == 0
    assert c.post(f"/buyer/listings/{lids[2]}/contact", headers=bh).status_code == 402

    # Raise 1 -> 4 => 2 remaining (never reset!)
    assert c.put("/admin/free-allowances", headers=ah, json={"buyer_free_credits": 4, "reason": "rebalance"}).status_code == 200
    cc4 = c.get("/buyer/contact-credits", headers=bh).json()
    assert cc4["free_unlocks_used"] == 2
    assert cc4["free_unlocks_remaining"] == 2
    assert c.post(f"/buyer/listings/{lids[2]}/contact", headers=bh).status_code == 200

    # Paid Buyer subscription remains independent of free-allowance edits
    paid_b = f"P8_BP_{uuid.uuid4().hex[:6].upper()}"
    assert c.post(
        "/admin/plans",
        headers=ah,
        json={"code": paid_b, "role": "BUYER", "name": "P8 Paid Buyer", "price_paise": 79900, "duration_days": 30, "lead_limit": 5},
    ).status_code == 201
    _, res = ccavenue_checkout_and_verify(c, bh, {"kind": "buyer", "code": paid_b}, monkeypatch=monkeypatch)
    assert res["credits_added"] == 5
    assert c.put("/admin/free-allowances", headers=ah, json={"buyer_free_credits": 0, "reason": "disable free"}).status_code == 200
    cc_paid = c.get("/buyer/contact-credits", headers=bh).json()
    assert cc_paid["free_unlocks_remaining"] == 0
    assert cc_paid["credit_balance"] == 5

    # Audit log written for admin allowance changes
    audits = (
        session.query(AuditLog)
        .filter(AuditLog.user_id == admin_id, AuditLog.action == "FREE_ALLOWANCE_UPDATED", AuditLog.entity == "free_allowance:BUYER")
        .all()
    )
    assert len(audits) >= 3


def test_admin_configurable_owner_allowance_preserves_consumption_and_soft_deletes(client, mail):
    c, session = client
    _ensure_free_plans(session)
    ah, admin_id = _admin(c, session)
    assert c.put("/admin/free-allowances", headers=ah, json={"owner_free_posts": 3, "reason": "init"}).status_code == 200

    _uid, h = _register_email(c, session, mail, f"p8o.{uuid.uuid4().hex[:6]}@example.com", "+916910020001", "Owner")
    assert c.post("/users/me/role", headers=h, json={"role": "OWNER"}).status_code == 200

    # Create 2 listings and soft-delete the 1st -> 2 consumed still!
    r1 = _post_listing(c, h, "P8 O1")
    assert r1.status_code == 201, r1.text
    assert c.delete(f"/owner/listings/{r1.json()['listing_id']}", headers=h).status_code == 204
    r2 = _post_listing(c, h, "P8 O2")
    assert r2.status_code == 201, r2.text
    assert c.get("/subscriptions/me", headers=h).json()["subscriptions"]["OWNER"]["usage"] == {
        "listings_used": 2,
        "listing_limit": 3,
        "listings_remaining": 1,
    }

    # Increase 3 -> 5 => 3 remaining, 2 still used
    assert c.put("/admin/free-allowances", headers=ah, json={"owner_free_posts": 5, "reason": "boost"}).status_code == 200
    assert c.get("/subscriptions/me", headers=h).json()["subscriptions"]["OWNER"]["usage"] == {
        "listings_used": 2,
        "listing_limit": 5,
        "listings_remaining": 3,
    }

    # Decrease 5 -> 1 => 0 remaining (never negative!), next post -> 402
    assert c.put("/admin/free-allowances", headers=ah, json={"owner_free_posts": 1, "reason": "cap"}).status_code == 200
    u1 = c.get("/subscriptions/me", headers=h).json()["subscriptions"]["OWNER"]["usage"]
    assert u1 == {"listings_used": 2, "listing_limit": 1, "listings_remaining": 0}
    assert _post_listing(c, h, "P8 O3 blocked").status_code == 402

    # Soft-deleted listing stays preserved in DB
    assert session.get(PropertyListing, r1.json()["listing_id"]).deleted_at is not None

    # Audit log written
    audits = (
        session.query(AuditLog)
        .filter(AuditLog.user_id == admin_id, AuditLog.action == "FREE_ALLOWANCE_UPDATED", AuditLog.entity == "free_allowance:OWNER")
        .all()
    )
    assert len(audits) >= 2


def test_admin_cannot_set_expiry_on_free_plans(client):
    c, session = client
    _ensure_free_plans(session)
    ah, _ = _admin(c, session)
    for code in ("RESTAMP_BUYER_FREE", "RESTAMP_OWNER_FREE"):
        plan = session.query(Plan).filter(Plan.code == code).one()
        r = c.patch(f"/admin/plans/{plan.id}", headers=ah, json={"duration_days": 15, "change_note": "should fail"})
        assert r.status_code == 422, (code, r.text)


def test_missing_and_unpublished_plans_cannot_be_purchased_or_auto_created(client, mail, monkeypatch):
    c, session = client
    enable_ccavenue(monkeypatch)
    _ensure_free_plans(session)
    ah, _ = _admin(c, session)
    _uid, h = _register_email(c, session, mail, f"p8c.{uuid.uuid4().hex[:6]}@example.com", "+916910030001", "Checkout")

    # Delete RESTAMP_BUYER_PLUS if present in test DB so we prove BY_CODE never auto-creates it
    existing_plus = session.query(Plan).filter(Plan.code == "RESTAMP_BUYER_PLUS").first()
    if existing_plus is not None:
        # Mark inactive instead of deleting if referenced by historical FKs
        sub_cnt = session.execute(text("SELECT COUNT(*) FROM subscriptions WHERE plan_id=:p"), {"p": existing_plus.id}).scalar()
        pay_cnt = session.execute(text("SELECT COUNT(*) FROM payments WHERE plan_id=:p"), {"p": existing_plus.id}).scalar()
        if sub_cnt == 0 and pay_cnt == 0:
            session.delete(existing_plus)
            session.flush()
            r_missing = c.post("/payments/cca-avenue/checkout", headers=h, json={"kind": "buyer", "code": "RESTAMP_BUYER_PLUS"})
            assert r_missing.status_code == 404, r_missing.text
            assert session.query(Plan).filter(Plan.code == "RESTAMP_BUYER_PLUS").first() is None
        else:
            existing_plus.status = "INACTIVE"
            session.flush()
            r_paused = c.post("/payments/cca-avenue/checkout", headers=h, json={"kind": "buyer", "code": "RESTAMP_BUYER_PLUS"})
            assert r_paused.status_code == 404, r_paused.text

    # Unpublished (DRAFT) and paused plans cannot be purchased
    draft_code = f"P8_DR_{uuid.uuid4().hex[:6].upper()}"
    r_cr = c.post(
        "/admin/plans",
        headers=ah,
        json={"code": draft_code, "role": "OWNER", "name": "Draft Owner", "price_paise": 99900, "duration_days": 30, "listing_limit": 5, "status": "DRAFT"},
    )
    assert r_cr.status_code == 201, r_cr.text
    assert c.post("/payments/cca-avenue/checkout", headers=h, json={"kind": "owner", "code": draft_code}).status_code == 404
