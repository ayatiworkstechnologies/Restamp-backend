"""Regression tests verifying OWNER mode blocks Buyer contact/lead actions while keeping browsing open."""
from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from app.models import Plan
from app.services import email_providers
from app.services.email_providers import MemoryProvider
from tests.conftest import auth_header, fresh_pincode, make_postcode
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


def _register_dual(c, db, mail_provider, email: str, phone: str, name: str):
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


def _ensure_free_plans(session):
    for code, role, name, extra in (
        ("RESTAMP_BUYER_FREE", "BUYER", "RESTAMP FREE", {"lead_limit": 3, "listing_limit": None}),
        ("RESTAMP_OWNER_FREE", "OWNER", "Free Plan", {"listing_limit": 3, "lead_limit": None}),
    ):
        row = session.query(Plan).filter(Plan.code == code).first()
        if row is None:
            session.add(
                Plan(
                    code=code, role=role, name=name, price_paise=0, duration_days=None,
                    status="ACTIVE", visible=True, billing_cycle="one_time", version=1, **extra,
                )
            )
    session.flush()


def _make_contactable_listing(session, owner_id: int, tag: str) -> int:
    pc_id = make_postcode(session, tag=f"-om{tag}")
    session.execute(
        text(
            "INSERT INTO physical_properties (postcode_id, user_id, address_line, area_value, area_unit) "
            "VALUES (:pc, :u, '1 Mode Rd', 1000, 'sqft')"
        ),
        {"pc": pc_id, "u": owner_id},
    )
    pp_id = session.execute(text("SELECT LAST_INSERT_ID()")).scalar()
    session.execute(
        text(
            "INSERT INTO property_listings "
            "(physical_property_id, user_id, title, price_paise, price_period, "
            " transaction_type, property_type, verification_status, listing_status, contact_phone) "
            "VALUES (:pp, :u, :t, 500000000, 'TOTAL', 'BUY', 'APARTMENT', 'VERIFIED', 'AVAILABLE', '+916920010001')"
        ),
        {"pp": pp_id, "u": owner_id, "t": f"Mode {tag}"},
    )
    lid = int(session.execute(text("SELECT LAST_INSERT_ID()")).scalar())
    session.flush()
    return lid


def test_owner_mode_blocks_buyer_actions_without_consuming_credits_and_keeps_browsing(client, mail):
    c, session = client
    _ensure_free_plans(session)

    seller_uid, _ = _register_dual(c, session, mail, f"oms.{uuid.uuid4().hex[:6]}@example.com", "+916920010001", "Seller")
    lid = _make_contactable_listing(session, seller_uid, uuid.uuid4().hex[:6])

    _uid, h = _register_dual(c, session, mail, f"omb.{uuid.uuid4().hex[:6]}@example.com", "+916920010002", "Dual")
    future_iso = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()

    # A. In BUYER mode: visit creation & saving work (also creates rows to test OWNER blocks)
    assert c.get("/users/me/role", headers=h).json()["role"] == "BUYER"
    v_ok = c.post("/buyer/visits", headers=h, json={"property_listing_id": lid, "scheduled_at": future_iso})
    assert v_ok.status_code == 201, v_ok.text
    vid = v_ok.json()["id"]
    assert c.post(f"/buyer/saved/{lid}", headers=h).status_code in (200, 201)

    # B. Switch to OWNER mode: browsing & reading saved history stay allowed; ALL Buyer mutations blocked (403 BUYER_MODE_REQUIRED)
    assert c.post("/users/me/role", headers=h, json={"role": "OWNER"}).status_code == 200
    assert c.get("/buyer/listings", headers=h).status_code == 200
    assert c.get(f"/buyer/listings/{lid}", headers=h).status_code == 200
    assert c.get("/buyer/saved", headers=h).status_code == 200
    assert c.get("/buyer/saved", headers=h).json()["total"] == 1
    assert c.get("/buyer/contact-credits", headers=h).json()["free_unlocks_remaining"] == 3

    for method, url, payload in (
        ("POST", f"/buyer/listings/{lid}/contact", None),
        ("POST", "/buyer/enquiries", {"property_listing_id": lid, "message": "Hi"}),
        ("POST", "/buyer/visits", {"property_listing_id": lid, "scheduled_at": future_iso}),
        ("PATCH", f"/buyer/visits/{vid}", {"status": "CANCELLED"}),
        ("POST", f"/buyer/listings/{lid}/call-events", None),
        ("POST", f"/buyer/saved/{lid}", None),
        ("DELETE", f"/buyer/saved/{lid}", None),
    ):
        resp = c.request(method, url, headers=h, json=payload) if payload is not None else c.request(method, url, headers=h)
        assert resp.status_code == 403, (method, url, resp.text)
        assert resp.json()["detail"]["code"] == "BUYER_MODE_REQUIRED"

    # Existing saved property preserved after blocked OWNER DELETE
    assert c.get("/buyer/saved", headers=h).json()["total"] == 1
    # Zero credits consumed by blocked OWNER requests
    assert c.get("/buyer/contact-credits", headers=h).json()["free_unlocks_remaining"] == 3

    # Owner listing creation continues working normally in OWNER mode
    r_own = c.post(
        "/owner/listings",
        headers=h,
        json={
            "latitude": 13.0827,
            "longitude": 80.2707,
            "title": "Owner Listing Still Works",
            "transaction_type": "BUY",
            "property_type": "APARTMENT",
            "price_rupees": 4500000,
            "locality": f"Mode Nagar {uuid.uuid4().hex[:5]}",
            "city": "Chennai",
            "pincode": fresh_pincode(c),
        },
    )
    assert r_own.status_code == 201, r_own.text

    # C. Switch back to BUYER mode: contact reveal, enquiry, call-event, visit cancel, unsave, and save all work again
    assert c.post("/users/me/role", headers=h, json={"role": "BUYER"}).status_code == 200
    assert c.post(f"/buyer/listings/{lid}/contact", headers=h).status_code == 200
    assert c.post("/buyer/enquiries", headers=h, json={"property_listing_id": lid, "message": "Hello"}).status_code in (200, 201)
    assert c.post(f"/buyer/listings/{lid}/call-events", headers=h).status_code in (200, 201)
    assert c.patch(f"/buyer/visits/{vid}", headers=h, json={"status": "CANCELLED"}).status_code == 200
    assert c.delete(f"/buyer/saved/{lid}", headers=h).status_code == 204
    assert c.get("/buyer/saved", headers=h).json()["total"] == 0
    assert c.post(f"/buyer/saved/{lid}", headers=h).status_code == 201
    assert c.get("/buyer/saved", headers=h).json()["total"] == 1
    assert c.get("/buyer/contact-credits", headers=h).json()["free_unlocks_remaining"] == 2
