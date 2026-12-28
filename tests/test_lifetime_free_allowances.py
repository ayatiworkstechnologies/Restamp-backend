"""Regression tests for confirmed lifetime free allowances:

- Buyer: 3 lifetime free contact credits, no expiry, no duplicate free subs,
  no reset on re-login/role switch/reconciliation, 4th unlock -> 402, paid
  purchase adds credits cleanly after exhaustion.
- Owner: 3 lifetime free property listings, no expiry, free listings not
  linked to RESTAMP_OWNER_FREE subscription_id, legacy linked rows still count
  as free, soft-delete does not restore free slots, 4th listing -> 402,
  no reset on re-login/role switch/reconciliation, paid Owner plan allows
  additional listings cleanly, Admin free_allowances stats match.
- Cross-role: Buyer credits & Owner listings stay independent across switches
  and paid purchases.
"""
from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from app.models import Plan, PropertyListing, Subscription
from app.services import email_providers, free_allowances, users_roles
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


def _register_email(c, db, mail_provider, email: str, phone: str, name: str = "Lifetime User"):
    assert c.post("/auth/email/otp/request", json={"email": email}).status_code == 200
    otp = _extract_email_otp(db, mail_provider, email)
    ver = c.post(
        "/auth/email/otp/verify",
        json={"email": email, "code": otp},
    )
    assert ver.status_code == 200, ver.text
    reg_token = ver.json()["registration_token"]
    comp = c.post(
        "/auth/email/complete-registration",
        json={"registration_token": reg_token, "display_name": name, "phone": phone},
    )
    assert comp.status_code == 200, comp.text
    data = comp.json()
    headers = auth_header(data["token"]["access_token"])
    uid = data["user"]["id"]
    return int(uid), headers, data


def _relogin_email(c, db, mail_provider, email: str):
    assert c.post("/auth/email/otp/request", json={"email": email}).status_code == 200
    otp = _extract_email_otp(db, mail_provider, email)
    ver = c.post(
        "/auth/email/otp/verify",
        json={"email": email, "code": otp},
    )
    assert ver.status_code == 200, ver.text
    v = ver.json()
    tok = v["token"]["access_token"] if "token" in v else v["access_token"]
    return auth_header(tok)


def _seed_verified_listing(c, owner_headers, title: str):
    r = c.post(
        "/owner/listings",
        headers=owner_headers,
        json={
            "latitude": 13.0827,
            "longitude": 80.2707,
            "title": title,
            "transaction_type": "BUY",
            "property_type": "APARTMENT",
            "price_rupees": 5500000,
            "locality": f"Life Nagar {uuid.uuid4().hex[:5]}",
            "city": "Chennai",
            "pincode": fresh_pincode(c),
        },
    )
    return r


def _make_public_listing(session, owner_id: int, tag: str) -> int:
    pc_id = make_postcode(session, tag=f"-lf{tag}")
    session.execute(
        text(
            "INSERT INTO physical_properties (postcode_id, user_id, address_line, area_value, area_unit) "
            "VALUES (:pc, :u, '12 Life Rd', 1100, 'sqft')"
        ),
        {"pc": pc_id, "u": owner_id},
    )
    pp_id = session.execute(text("SELECT LAST_INSERT_ID()")).scalar()
    session.execute(
        text(
            "INSERT INTO property_listings "
            "(physical_property_id, user_id, title, price_paise, price_period, "
            " transaction_type, property_type, verification_status, listing_status, contact_phone) "
            "VALUES (:pp, :u, :t, 500000000, 'TOTAL', 'BUY', 'APARTMENT', 'VERIFIED', 'AVAILABLE', '+916900010001')"
        ),
        {"pp": pp_id, "u": owner_id, "t": f"Public {tag}"},
    )
    lid = int(session.execute(text("SELECT LAST_INSERT_ID()")).scalar())
    session.flush()
    return lid


def _ensure_free_plans(session, *, buyer_duration_days=15, owner_limit=3):
    bp = session.query(Plan).filter(Plan.code == "RESTAMP_BUYER_FREE").first()
    if bp is None:
        bp = Plan(
            code="RESTAMP_BUYER_FREE",
            role="BUYER",
            name="RESTAMP FREE",
            description="0 - 3 leads",
            price_paise=0,
            duration_days=buyer_duration_days,
            lead_limit=3,
            status="ACTIVE",
            visible=True,
            billing_cycle="one_time",
            version=1,
        )
        session.add(bp)
    else:
        bp.duration_days = buyer_duration_days
        bp.lead_limit = 3
        bp.status = "ACTIVE"
        bp.visible = True
        bp.archived_at = None

    op = session.query(Plan).filter(Plan.code == "RESTAMP_OWNER_FREE").first()
    if op is None:
        op = Plan(
            code="RESTAMP_OWNER_FREE",
            role="OWNER",
            name="Free Plan",
            description=f"{owner_limit} free property posts",
            price_paise=0,
            duration_days=None,
            listing_limit=owner_limit,
            status="ACTIVE",
            visible=True,
            billing_cycle="one_time",
            version=1,
        )
        session.add(op)
    else:
        op.duration_days = None
        op.listing_limit = owner_limit
        op.status = "ACTIVE"
        op.visible = True
        op.archived_at = None
    session.flush()
    return bp, op


def test_buyer_lifetime_credits_no_expiry_even_with_stale_plan_duration(client, mail, monkeypatch):
    c, session = client
    enable_ccavenue(monkeypatch)
    bp, _ = _ensure_free_plans(session, buyer_duration_days=15, owner_limit=3)
    ah, _ = _admin(c, session)

    # Seller user owns 4 verified listings for buyer to unlock
    seller_uid, seller_h, _ = _register_email(c, session, mail, f"seller.{uuid.uuid4().hex[:6]}@example.com", "+916900010001", "Seller")
    # Make seller contactable
    session.execute(
        text(
            "INSERT INTO auth_identities (user_id, provider, provider_identifier) "
            "VALUES (:u, 'phone', '+916900010001') "
            "ON DUPLICATE KEY UPDATE provider_identifier = provider_identifier"
        ),
        {"u": seller_uid},
    )
    session.flush()
    lids = [_make_public_listing(session, seller_uid, uuid.uuid4().hex[:6]) for _ in range(4)]

    # Buyer registers while DB still has stale RESTAMP_BUYER_FREE.duration_days=15
    email = f"buyer.{uuid.uuid4().hex[:6]}@example.com"
    buyer_uid, bh, _ = _register_email(c, session, mail, email, "+916900010002", "Lifetime Buyer")

    # Public plan list never leaks stale 15-day duration
    pub_buyer = c.get("/subscriptions/plans?role=BUYER").json()["items"]
    free_pub = next(p for p in pub_buyer if p["code"] == "RESTAMP_BUYER_FREE")
    assert free_pub["duration_days"] is None

    # New Buyer free sub has end_date=None and snapshot_duration_days=None
    bsub = (
        session.query(Subscription)
        .filter(Subscription.user_id == buyer_uid, Subscription.plan_id == bp.id)
        .one()
    )
    assert bsub.end_date is None
    assert bsub.snapshot_duration_days is None

    # Consume 3 lifetime free credits -> 2, 1, 0 remaining
    cc0 = c.get("/buyer/contact-credits", headers=bh).json()
    assert cc0["free_unlocks_total"] == 3
    assert cc0["free_unlocks_remaining"] == 3
    assert cc0["expires_at"] is None

    for expected_rem, lid in ((2, lids[0]), (1, lids[1]), (0, lids[2])):
        r = c.post(f"/buyer/listings/{lid}/contact", headers=bh)
        assert r.status_code == 200, r.text
        assert r.json()["free_unlocks_remaining"] == expected_rem

    # 4th distinct unlock returns 402
    r4 = c.post(f"/buyer/listings/{lids[3]}/contact", headers=bh)
    assert r4.status_code == 402, r4.text

    # Simulate legacy 15-day expiry timestamp in DB (> 15 days in the past)
    past_start = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=30)
    past_end = past_start + timedelta(days=15)
    bsub.start_date = past_start
    bsub.end_date = past_end
    bsub.snapshot_duration_days = 15
    session.flush()

    # /subscriptions/me STILL reports ACTIVE with end_date=None, 0 remaining
    me = c.get("/subscriptions/me", headers=bh).json()["subscriptions"]["BUYER"]
    assert me["has_active_subscription"] is True
    assert me["subscription_state"] == "ACTIVE_FREE"
    assert me["subscription"]["status"] == "ACTIVE"
    assert me["subscription"]["end_date"] is None
    assert me["subscription"]["duration_days"] is None
    assert me["usage"]["leads_used"] == 3
    assert me["usage"]["leads_remaining"] == 0

    # Re-activating free plan is idempotent (no duplicate row, no credit reset)
    act = c.post("/subscriptions/free/activate", headers=bh, json={"role": "BUYER", "plan_code": "RESTAMP_BUYER_FREE"})
    assert act.status_code == 200, act.text
    assert act.json()["already_active"] is True
    assert session.query(Subscription).filter(Subscription.user_id == buyer_uid, Subscription.plan_id == bp.id).count() == 1

    # Re-login + role switch + reconcile never restore credits
    bh2 = _relogin_email(c, session, mail, email)
    assert c.post("/users/me/role", headers=bh2, json={"role": "OWNER"}).status_code == 200
    assert c.post("/users/me/role", headers=bh2, json={"role": "BUYER"}).status_code == 200
    users_roles.reconcile_user_dual_roles(session, buyer_uid)
    session.flush()

    cc_after = c.get("/buyer/contact-credits", headers=bh2).json()
    assert cc_after["free_unlocks_used"] == 3
    assert cc_after["free_unlocks_remaining"] == 0
    assert c.post(f"/buyer/listings/{lids[3]}/contact", headers=bh2).status_code == 402

    # Paid Buyer plan purchase works after exhaustion and grants credits cleanly
    paid_code = f"LF_BUY_{uuid.uuid4().hex[:6].upper()}"
    assert c.post(
        "/admin/plans",
        headers=ah,
        json={"code": paid_code, "role": "BUYER", "name": "Paid Buyer 5", "price_paise": 99900, "duration_days": 30, "lead_limit": 5},
    ).status_code == 201
    _, res = ccavenue_checkout_and_verify(c, bh2, {"kind": "buyer", "code": paid_code}, monkeypatch=monkeypatch)
    assert res["activated"] is True
    assert res["credits_added"] == 5
    r4_paid = c.post(f"/buyer/listings/{lids[3]}/contact", headers=bh2)
    assert r4_paid.status_code == 200, r4_paid.text
    assert r4_paid.json()["free_unlocks_remaining"] == 0
    assert r4_paid.json()["credit_balance"] == 4


def test_owner_lifetime_free_listings_enforced_and_legacy_linked_counted(client, mail, monkeypatch):
    c, session = client
    enable_ccavenue(monkeypatch)
    _ensure_free_plans(session, buyer_duration_days=None, owner_limit=3)
    ah, _ = _admin(c, session)

    email = f"owner.{uuid.uuid4().hex[:6]}@example.com"
    owner_uid, h, _ = _register_email(c, session, mail, email, "+916900020001", "Lifetime Owner")
    assert c.post("/users/me/role", headers=h, json={"role": "OWNER"}).status_code == 200

    # Verify Owner free sub is active with no expiry
    owner_sub_info = c.get("/subscriptions/me", headers=h).json()["subscriptions"]["OWNER"]
    assert owner_sub_info["subscription_state"] == "ACTIVE_FREE"
    assert owner_sub_info["subscription"]["end_date"] is None
    assert owner_sub_info["usage"] == {"listings_used": 0, "listing_limit": 3, "listings_remaining": 3}
    free_sub_id = owner_sub_info["subscription"]["id"]

    # 1st listing: 2 remaining, NOT linked to RESTAMP_OWNER_FREE subscription_id
    r1 = _seed_verified_listing(c, h, "Free 1")
    assert r1.status_code == 201, r1.text
    lid1 = r1.json()["listing_id"]
    assert session.get(PropertyListing, lid1).subscription_id is None
    assert c.get("/subscriptions/me", headers=h).json()["subscriptions"]["OWNER"]["usage"] == {
        "listings_used": 1,
        "listing_limit": 3,
        "listings_remaining": 2,
    }

    # 2nd listing: 1 remaining (simulate legacy bug by pointing it at free_sub_id!)
    r2 = _seed_verified_listing(c, h, "Free 2")
    assert r2.status_code == 201, r2.text
    lid2 = r2.json()["listing_id"]
    session.get(PropertyListing, lid2).subscription_id = free_sub_id
    session.flush()
    assert c.get("/subscriptions/me", headers=h).json()["subscriptions"]["OWNER"]["usage"] == {
        "listings_used": 2,
        "listing_limit": 3,
        "listings_remaining": 1,
    }

    # 3rd listing: 0 remaining
    r3 = _seed_verified_listing(c, h, "Free 3")
    assert r3.status_code == 201, r3.text
    lid3 = r3.json()["listing_id"]
    assert c.get("/subscriptions/me", headers=h).json()["subscriptions"]["OWNER"]["usage"] == {
        "listings_used": 3,
        "listing_limit": 3,
        "listings_remaining": 0,
    }

    # 4th listing rejected with 402 OWNER_PLAN_LIMIT
    r4 = _seed_verified_listing(c, h, "Free 4")
    assert r4.status_code == 402, r4.text
    assert r4.json()["detail"]["code"] == "OWNER_PLAN_LIMIT"

    # Soft-deleting listing 1 does NOT restore allowance
    assert c.delete(f"/owner/listings/{lid1}", headers=h).status_code == 204
    assert c.get("/subscriptions/me", headers=h).json()["subscriptions"]["OWNER"]["usage"] == {
        "listings_used": 3,
        "listing_limit": 3,
        "listings_remaining": 0,
    }
    assert _seed_verified_listing(c, h, "Free 5 after delete").status_code == 402

    # Admin free-allowances stats count both NULL and legacy free-sub listings (incl. deleted)
    stats = free_allowances.list_allowances(session)
    owner_stat = next(i for i in stats["items"] if i["role"] == "OWNER")
    assert owner_stat["total_free_consumed"] >= 3

    # Re-login + role switch + reconcile never restore Owner listings
    h2 = _relogin_email(c, session, mail, email)
    assert c.post("/users/me/role", headers=h2, json={"role": "BUYER"}).status_code == 200
    assert c.post("/users/me/role", headers=h2, json={"role": "OWNER"}).status_code == 200
    users_roles.reconcile_user_dual_roles(session, owner_uid)
    session.flush()
    assert c.get("/subscriptions/me", headers=h2).json()["subscriptions"]["OWNER"]["usage"]["listings_remaining"] == 0
    assert _seed_verified_listing(c, h2, "Free 6 after relogin").status_code == 402

    # Buyer credits remained completely untouched (3 free remaining)
    assert c.get("/buyer/contact-credits", headers=h2).json()["free_unlocks_remaining"] == 3

    # Paid Owner plan purchase after exhaustion allows additional listings
    paid_owner = f"LF_OWN_{uuid.uuid4().hex[:6].upper()}"
    assert c.post(
        "/admin/plans",
        headers=ah,
        json={"code": paid_owner, "role": "OWNER", "name": "Paid Owner 2", "price_paise": 99900, "duration_days": 30, "listing_limit": 2},
    ).status_code == 201
    _, res = ccavenue_checkout_and_verify(c, h2, {"kind": "owner", "code": paid_owner}, monkeypatch=monkeypatch)
    assert res["activated"] is True
    assert _seed_verified_listing(c, h2, "Paid 1").status_code == 201
    assert _seed_verified_listing(c, h2, "Paid 2").status_code == 201
    assert _seed_verified_listing(c, h2, "Paid 3 over limit").status_code == 402
    assert c.get("/buyer/contact-credits", headers=h2).json()["free_unlocks_remaining"] == 3

    # Existing free listings (lid2, lid3) remain preserved
    assert session.get(PropertyListing, lid2).deleted_at is None
    assert session.get(PropertyListing, lid3).deleted_at is None


def test_buyer_cancelled_free_plan_cannot_be_reactivated(client, mail):
    c, session = client
    bp, _ = _ensure_free_plans(session, buyer_duration_days=15, owner_limit=3)
    uid, bh, _ = _register_email(c, session, mail, f"cancel.{uuid.uuid4().hex[:6]}@example.com", "+916900030001", "Cancel Buyer")
    bsub = (
        session.query(Subscription)
        .filter(Subscription.user_id == uid, Subscription.plan_id == bp.id)
        .one()
    )
    bsub.status = "CANCELLED"
    session.flush()

    act = c.post("/subscriptions/free/activate", headers=bh, json={"role": "BUYER", "plan_code": "RESTAMP_BUYER_FREE"})
    assert act.status_code == 409
    assert act.json()["detail"]["code"] == "FREE_PLAN_ALREADY_USED"
    assert session.query(Subscription).filter(Subscription.user_id == uid, Subscription.plan_id == bp.id).count() == 1
