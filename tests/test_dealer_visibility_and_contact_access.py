"""Focused tests for Dealer Home Page property visibility & PIN-group contact access.

Verifies:
1. Dealers with 0 or 1 purchased PINs see ALL eligible properties (never unpublished/rejected).
2. `contact_accessible` & `contact_access_reason='AREA_NOT_PURCHASED'` reflect active PIN entitlements.
3. Contact reveal (`POST /broker/listings/{id}/contact` & `POST /buyer/listings/{id}/contact`)
   succeeds for active purchased PINs and rejects unpurchased, expired, or suspended PINs with 402
   `AREA_NOT_PURCHASED` (no phone leaked).
4. Dealer contact reveals never consume Buyer credits, while Buyer credit rules remain unchanged.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from app.models import DealerPinSubscription, Payment, Plan, Subscription
from tests.conftest import (
    admin_verify,
    auth_header,
    fresh_pincode,
    grant_test_posting_plan,
    paired_locality,
    register_master_group,
    register_phone,
)


def _create_verified_listing(c, owner_h: dict, title: str, pincode: str) -> int:
    r = c.post(
        "/owner/listings",
        json={
            "title": title,
            "transaction_type": "BUY",
            "property_type": "APARTMENT",
            "price_rupees": 7_500_000,
            "area_value": 1200,
            "area_unit": "SQFT",
            "bedrooms": 2,
            "bathrooms": 2,
            "address_line": f"10 Main Rd {pincode}",
            "locality": paired_locality(c, pincode),
            "city": "Chennai",
            "pincode": pincode,
            "contact_phone": "+919840410001",
            "latitude": 13.0827,
            "longitude": 80.2707,
        },
        headers=owner_h,
    )
    assert r.status_code == 201, r.text
    lid = r.json()["listing_id"]
    assert admin_verify(c, lid).status_code == 200
    return lid


def _grant_pin_subscription(
    session,
    dealer_uid: int,
    pincode: str,
    *,
    expires_at: datetime,
    sub_status: str = "ACTIVE",
    suspended_at: datetime | None = None,
) -> None:
    plan = session.query(Plan).filter(Plan.code == "RESTAMP_AGENT_PIN_30").first()
    if plan is None:
        plan = Plan(
            code="RESTAMP_AGENT_PIN_30",
            name="Agent PIN 30 Days",
            role="BROKER",
            price_paise=49900,
            duration_days=30,
            status="ACTIVE",
        )
        session.add(plan)
        session.flush()
    pay = Payment(
        user_id=dealer_uid,
        provider="TEST",
        amount_paise=49900,
        status="SUCCESS",
        plan_id=plan.id,
        idempotency_key=f"test-pin-{dealer_uid}-{pincode}",
    )
    session.add(pay)
    session.flush()
    sub = Subscription(
        user_id=dealer_uid,
        plan_id=plan.id,
        payment_id=pay.id,
        status=sub_status,
        start_date=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=1),
        end_date=expires_at,
        suspended_at=suspended_at,
    )
    session.add(sub)
    session.flush()
    group_id = session.execute(
        text("SELECT id FROM agent_location_groups WHERE pincode = :p LIMIT 1"), {"p": pincode}
    ).scalar()
    if group_id is None:
        pc_id = session.execute(
            text("SELECT id FROM postcodes WHERE pincode = :p LIMIT 1"), {"p": pincode}
        ).scalar()
        if pc_id is not None:
            group_id = register_master_group(session, int(pc_id))
        else:
            group_id = session.execute(text("SELECT id FROM agent_location_groups LIMIT 1")).scalar()
    session.add(
        DealerPinSubscription(
            user_id=dealer_uid,
            group_id=group_id,
            pincode=pincode,
            subscription_id=sub.id,
            payment_id=pay.id,
            duration_days=30,
            unit_price_paise=49900,
            purchased_at=sub.start_date,
            expires_at=expires_at,
        )
    )
    session.flush()


def test_dealer_sees_all_eligible_properties_and_contact_requires_active_pin(client):
    c, session = client

    # Owner creates 2 verified listings in distinct PINs + 1 unverified draft
    owner = register_phone(c, "+919840410001")
    oh = auth_header(owner["access_token"])
    grant_test_posting_plan(c, oh, "OWNER")
    assert c.post("/users/me/role", json={"role": "OWNER"}, headers=oh).status_code == 200

    pins = [
        r[0]
        for r in session.execute(
            text("SELECT DISTINCT pincode FROM postcodes WHERE pincode IS NOT NULL LIMIT 2")
        ).fetchall()
    ]
    while len(pins) < 2:
        p = fresh_pincode(c)
        paired_locality(c, p, f"DVis{len(pins)}")
        if p not in pins:
            pins.append(p)
    assert len(pins) == 2
    pin_a, pin_b = pins[0], pins[1]
    lid_a = _create_verified_listing(c, oh, "DealerVis PinA", pin_a)
    lid_b = _create_verified_listing(c, oh, "DealerVis PinB", pin_b)

    draft = c.post(
        "/owner/listings",
        json={
            "title": "DealerVis Draft",
            "transaction_type": "BUY",
            "property_type": "APARTMENT",
            "price_rupees": 5_000_000,
            "area_value": 1000,
            "area_unit": "SQFT",
            "bedrooms": 2,
            "bathrooms": 2,
            "address_line": "Draft Street",
            "locality": paired_locality(c, pin_a),
            "city": "Chennai",
            "pincode": pin_a,
            "latitude": 13.0827,
            "longitude": 80.2707,
        },
        headers=oh,
    )
    assert draft.status_code == 201
    lid_draft = draft.json()["listing_id"]

    # Dealer with 0 purchased PINs
    from tests.conftest import grant_test_role

    dealer = register_phone(c, "+919840410002")
    dh = auth_header(dealer["access_token"])
    grant_test_role(c, dealer["user_id"], "BROKER")
    assert c.post("/users/me/role", json={"role": "BROKER"}, headers=dh).status_code == 200

    # 1) Dealer sees ALL eligible properties (both PinA and PinB), never drafts
    broker_res = c.get("/broker/listings", params={"q": "DealerVis", "page_size": 50}, headers=dh)
    assert broker_res.status_code == 200, broker_res.text
    by_id = {item["listing_id"]: item for item in broker_res.json()["items"]}
    assert {lid_a, lid_b} <= set(by_id.keys())
    assert lid_draft not in by_id
    assert by_id[lid_a]["contact_accessible"] is False
    assert by_id[lid_a]["contact_access_reason"] == "AREA_NOT_PURCHASED"
    assert by_id[lid_b]["contact_accessible"] is False
    assert by_id[lid_b]["contact_access_reason"] == "AREA_NOT_PURCHASED"

    # Buyer endpoint for BROKER also returns all eligible properties with contact_accessible=False
    buyer_feed = c.get("/buyer/listings", params={"q": "DealerVis", "page_size": 50}, headers=dh)
    assert buyer_feed.status_code == 200
    b_by_id = {item["listing_id"]: item for item in buyer_feed.json()["items"]}
    assert {lid_a, lid_b} <= set(b_by_id.keys())
    assert b_by_id[lid_a]["contact_accessible"] is False

    # Detail is viewable without 402, but exact location is stripped and contact_accessible=False
    detail_a = c.get(f"/broker/listings/{lid_a}", headers=dh)
    assert detail_a.status_code == 200
    assert detail_a.json()["contact_accessible"] is False
    assert detail_a.json()["contact_access_reason"] == "AREA_NOT_PURCHASED"
    assert detail_a.json()["formatted_address"] is None

    # Direct contact API refuses unpurchased area with 402 AREA_NOT_PURCHASED and no phone
    c_broker = c.post(f"/broker/listings/{lid_a}/contact", headers=dh)
    assert c_broker.status_code == 402
    assert c_broker.json()["detail"]["code"] == "AREA_NOT_PURCHASED"
    assert "phone" not in c_broker.json()["detail"]

    c_buyer_route = c.post(f"/buyer/listings/{lid_a}/contact", headers=dh)
    assert c_buyer_route.status_code == 402
    assert c_buyer_route.json()["detail"]["code"] == "AREA_NOT_PURCHASED"

    # 2) Grant active PIN subscription for pin_a only -> dealer still sees BOTH PinA & PinB,
    #    contact is unlocked ONLY for PinA, and Buyer credits remain untouched.
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    _grant_pin_subscription(session, dealer["user_id"], pin_a, expires_at=now + timedelta(days=30))
    session.commit()

    after_purchase = c.get("/broker/listings", params={"q": "DealerVis", "page_size": 50}, headers=dh)
    assert after_purchase.status_code == 200
    after_map = {item["listing_id"]: item for item in after_purchase.json()["items"]}
    assert after_map[lid_a]["contact_accessible"] is True
    assert after_map[lid_a]["contact_access_reason"] is None
    assert after_map[lid_b]["contact_accessible"] is False
    assert after_map[lid_b]["contact_access_reason"] == "AREA_NOT_PURCHASED"

    # Contact reveal succeeds for PinA, returns phone, and does not consume Buyer credits
    reveal_a = c.post(f"/broker/listings/{lid_a}/contact", headers=dh)
    assert reveal_a.status_code == 200, reveal_a.text
    assert reveal_a.json()["phone"] == "+919840410001"
    assert reveal_a.json()["unlock_status"] == "DEALER_AREA"

    # PinB still blocked
    assert c.post(f"/broker/listings/{lid_b}/contact", headers=dh).status_code == 402

    # Verify 0 Buyer credits consumed
    grant_test_role(c, dealer["user_id"], "BUYER")
    assert c.post("/users/me/role", json={"role": "BUYER"}, headers=dh).status_code == 200
    credits = c.get("/buyer/contact-credits", headers=dh).json()
    assert credits["free_unlocks_used"] == 0

    # Switch back to BROKER for expiry/suspension checks
    assert c.post("/users/me/role", json={"role": "BROKER"}, headers=dh).status_code == 200

    # 3) Suspended subscription blocks contact access
    session.execute(
        text("UPDATE subscriptions SET suspended_at = :now WHERE user_id = :u"),
        {"now": now, "u": dealer["user_id"]},
    )
    session.commit()
    assert c.post(f"/broker/listings/{lid_a}/contact", headers=dh).status_code == 402

    # 4) Unsuspend, then expire PIN subscription -> blocks contact access
    session.execute(
        text("UPDATE subscriptions SET suspended_at = NULL WHERE user_id = :u"),
        {"u": dealer["user_id"]},
    )
    session.execute(
        text("UPDATE dealer_pin_subscriptions SET expires_at = :past WHERE user_id = :u"),
        {"past": now - timedelta(minutes=5), "u": dealer["user_id"]},
    )
    session.commit()
    assert c.post(f"/broker/listings/{lid_a}/contact", headers=dh).status_code == 402
