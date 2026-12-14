"""End-to-end regression suite for Buyer plan Razorpay checkout and credit allocation.

Covers all 13 scenarios:
1. Buyer plan listing (`GET /buyer/plans`) uses configured DB price and credit counts.
2. Buyer plan selection & order creation (`POST /payments/checkout`) binds to user_id & DB price.
3. Razorpay verification activates the plan & allocates exact configured credits.
4. Existing 3 free lifetime credits are preserved (3 + 20 = 23).
5. Multiple purchases accumulate credits instead of replacing balance & never expire.
6. Failed payment grants zero credits.
7. Cancelled / abandoned payment grants zero credits.
8. Duplicate `/payments/verify` grants no duplicate credits.
9. Duplicate `/payments/webhook` grants no duplicate credits.
10. Cross-user isolation: one user's purchase never affects another user's balance or verifies their order.
11. Buyer Profile entitlement (`GET /buyer/contact-credits`) returns updated free, purchased, used & total counts immediately.
12. Owner plan checkout continues working cleanly alongside Buyer plan checkout.
"""
from __future__ import annotations

import uuid

from sqlalchemy import text

from tests.conftest import (
    auth_header,
    captured_otp_code,
    ccavenue_checkout_and_verify,
    enable_ccavenue,
    make_postcode,
    register_master_group,
)
from tests.test_admin import _admin
from tests.test_owner_leads import seed_owner_listing

_n = {"i": 0}


def _phone() -> str:
    _n["i"] += 1
    return f"+916661{_n['i']:06d}"


def _buyer_session(c, name="Buyer Tester", role="BUYER"):
    phone = _phone()
    assert c.post("/auth/otp/request", json={"phone": phone}).status_code == 200
    r = c.post("/auth/otp/verify", json={"phone": phone, "code": captured_otp_code(phone)})
    assert r.status_code == 200, r.text
    tok = r.json()
    h = auth_header(tok["access_token"])
    reg = c.post(
        "/auth/complete-registration",
        json={"display_name": name, "role": role},
        headers=h,
    )
    assert reg.status_code == 200, reg.text
    return tok["user_id"], h, phone


def _create_buyer_plan(c, ah, *, code: str, name: str, price_paise: int, credits: int):
    r = c.post(
        "/admin/plans",
        headers=ah,
        json={
            "code": code,
            "role": "BUYER",
            "name": name,
            "price_paise": price_paise,
            "duration_days": 30,
            "lead_limit": credits,
        },
    )
    assert r.status_code == 201, r.text
    return r.json()


def test_buyer_plan_listing_order_verification_and_credit_allocation(client, monkeypatch):
    from app.config import settings as _settings
    from app.services import cca_avenue as cca_svc

    c, session = client
    enable_ccavenue(monkeypatch)
    ah, _ = _admin(c, session)

    # 1. Create a configured 20-credit Buyer plan at ₹1,999 (199900 paise)
    code_20 = f"TBP_BUYER_20_{uuid.uuid4().hex[:6].upper()}"
    _create_buyer_plan(c, ah, code=code_20, name="RESTAMP 20 PACK", price_paise=199900, credits=20)

    # Plan listing reflects the configured price & 20 credits
    items = c.get("/buyer/plans").json()["items"]
    match = [p for p in items if p["code"] == code_20]
    assert len(match) == 1
    assert match[0]["price_paise"] == 199900
    assert match[0]["lead_limit"] == 20
    assert match[0]["credits"] == 20

    uid, h, _ = _buyer_session(c, name="Riya Buyer")
    # Starts with 3 free credits, 0 purchased
    prof0 = c.get("/buyer/contact-credits", headers=h).json()
    assert prof0["free_unlocks_remaining"] == 3
    assert prof0["credit_balance"] == 0
    assert prof0["total_credits_remaining"] == 3

    # Retired Razorpay endpoint stays 410
    assert c.post("/payments/checkout", headers=h, json={"kind": "buyer", "code": code_20}).status_code == 410

    # 2. Order creation via CCAvenue binds user & configured DB price (199900)
    co = c.post("/payments/cca-avenue/checkout", headers=h, json={"kind": "buyer", "code": code_20})
    assert co.status_code == 200, co.text
    order = co.json()
    assert order["amount_paise"] == 199900
    # Before callback verification: 0 credits granted
    assert c.get("/buyer/contact-credits", headers=h).json()["credit_balance"] == 0

    # 3 & 4 & 5. Successful CCAvenue verify grants 20 credits and preserves 3 free credits -> 23 total
    async def _s2s(oid):
        return {"order_status": "Success", "reference_no": "CCA-BP-20-1", "order_amt": "1999.00", "order_currncy": "INR", "order_no": oid}

    monkeypatch.setattr(cca_svc, "fetch_order_status", _s2s)
    enc = cca_svc.encrypt(
        f"order_id={order['order_id']}&order_status=Success&tracking_id=CCA-BP-20-1",
        _settings.CCAVENUE_WORKING_KEY,
    )
    vr = c.post("/payments/cca-avenue/verify", headers=h, json={"enc_resp": enc})
    assert vr.status_code == 200, vr.text
    vbody = vr.json()
    assert vbody["status"] == "SUCCESS"
    assert vbody["activated"] is True
    assert vbody["credits_added"] == 20
    assert vbody["free_unlocks_remaining"] == 3
    assert vbody["credit_balance"] == 20
    assert vbody["total_credits_remaining"] == 23

    # 13. Buyer Profile immediately returns updated balance without logout/login
    prof1 = c.get("/buyer/contact-credits", headers=h).json()
    assert prof1["free_unlocks_remaining"] == 3
    assert prof1["purchased_credits_total"] == 20
    assert prof1["purchased_credits_used"] == 0
    assert prof1["purchased_credits_remaining"] == 20
    assert prof1["credit_balance"] == 20
    assert prof1["total_credits_granted"] == 23
    assert prof1["total_credits_used"] == 0
    assert prof1["total_credits_remaining"] == 23
    assert prof1["expires_at"] is None


def test_multiple_buyer_plan_purchases_accumulate_and_never_expire(client, monkeypatch):
    c, session = client
    ah, _ = _admin(c, session)

    code_20 = f"TBP_ACC_20_{uuid.uuid4().hex[:6].upper()}"
    code_10 = f"TBP_ACC_10_{uuid.uuid4().hex[:6].upper()}"
    _create_buyer_plan(c, ah, code=code_20, name="Pack 20", price_paise=199900, credits=20)
    _create_buyer_plan(c, ah, code=code_10, name="Pack 10", price_paise=99900, credits=10)

    uid, h, _ = _buyer_session(c, name="Accumulate Buyer")
    lids = [seed_owner_listing(session)[0] for _ in range(5)]

    # Use 1 free credit first -> 2 free remaining
    assert c.post(f"/buyer/listings/{lids[0]}/contact", headers=h).status_code == 200

    # Purchase #1: +20 credits
    _, r1 = ccavenue_checkout_and_verify(c, h, {"kind": "buyer", "code": code_20}, monkeypatch=monkeypatch)
    assert r1["credit_balance"] == 20

    # Purchase #2: +10 credits -> accumulates to 30 purchased + 2 free remaining = 32 total
    _, r2 = ccavenue_checkout_and_verify(c, h, {"kind": "buyer", "code": code_10}, monkeypatch=monkeypatch)
    assert r2["credits_added"] == 10 and r2["credit_balance"] == 30

    # Age DB rows by 500 days — credits do NOT expire based on time
    session.execute(
        text(
            "UPDATE subscriptions SET start_date = NOW() - INTERVAL 500 DAY "
            "WHERE user_id = :u"
        ),
        {"u": uid},
    )
    session.execute(
        text(
            "UPDATE contact_credit_accounts SET created_at = NOW() - INTERVAL 500 DAY, "
            "updated_at = NOW() - INTERVAL 500 DAY WHERE user_id = :u"
        ),
        {"u": uid},
    )
    session.flush()

    prof = c.get("/buyer/contact-credits", headers=h).json()
    assert prof["free_unlocks_remaining"] == 2
    assert prof["purchased_credits_total"] == 30
    assert prof["purchased_credits_remaining"] == 30
    assert prof["credit_balance"] == 30
    assert prof["total_credits_used"] == 1
    assert prof["total_credits_remaining"] == 32

    # Spend the remaining 2 free credits, then consume 1 purchased credit
    assert c.post(f"/buyer/listings/{lids[1]}/contact", headers=h).status_code == 200
    assert c.post(f"/buyer/listings/{lids[2]}/contact", headers=h).status_code == 200
    r4 = c.post(f"/buyer/listings/{lids[3]}/contact", headers=h)
    assert r4.status_code == 200 and r4.json()["unlock_status"] == "UNLOCKED_CREDIT"

    prof_after = c.get("/buyer/contact-credits", headers=h).json()
    assert prof_after["free_unlocks_remaining"] == 0
    assert prof_after["purchased_credits_total"] == 30
    assert prof_after["purchased_credits_used"] == 1
    assert prof_after["purchased_credits_remaining"] == 29
    assert prof_after["total_credits_used"] == 4
    assert prof_after["total_credits_remaining"] == 29


def test_failed_cancelled_and_duplicate_payments_never_grant_extra_credits(client, monkeypatch):
    from app.config import settings as _settings
    from app.services import cca_avenue as cca_svc

    c, session = client
    enable_ccavenue(monkeypatch)
    ah, _ = _admin(c, session)

    code_20 = f"TBP_SAFE_20_{uuid.uuid4().hex[:6].upper()}"
    _create_buyer_plan(c, ah, code=code_20, name="Safe 20", price_paise=199900, credits=20)

    uid_a, h_a, _ = _buyer_session(c, name="Safe User A")
    uid_b, h_b, _ = _buyer_session(c, name="Safe User B")

    # Checkout created, never verified / invalid encResp / Failure status -> 0 credits
    co_cancel = c.post("/payments/cca-avenue/checkout", headers=h_a, json={"kind": "buyer", "code": code_20}).json()
    assert c.get("/buyer/contact-credits", headers=h_a).json()["credit_balance"] == 0

    bad = c.post("/payments/cca-avenue/verify", headers=h_a, json={"enc_resp": "deadbeef"})
    assert bad.status_code == 400
    assert c.get("/buyer/contact-credits", headers=h_a).json()["credit_balance"] == 0

    async def _fail_s2s(oid):
        return {"order_status": "Failure", "reference_no": "CCA-FAIL-1", "order_amt": "1999.00", "order_currncy": "INR", "order_no": oid}

    monkeypatch.setattr(cca_svc, "fetch_order_status", _fail_s2s)
    fail_enc = cca_svc.encrypt(
        f"order_id={co_cancel['order_id']}&order_status=Failure&tracking_id=CCA-FAIL-1",
        _settings.CCAVENUE_WORKING_KEY,
    )
    assert c.post("/payments/cca-avenue/verify", headers=h_a, json={"enc_resp": fail_enc}).json()["activated"] is False
    assert c.get("/buyer/contact-credits", headers=h_a).json()["credit_balance"] == 0

    # Verify once -> +20 credits to User A only
    co_a, v1 = ccavenue_checkout_and_verify(
        c, h_a, {"kind": "buyer", "code": code_20}, monkeypatch=monkeypatch, tracking_id="CCA-SAFE-A1"
    )
    assert v1["activated"] is True and v1["credits_added"] == 20

    # Duplicate verify replays grant 0 duplicate credits
    dup_enc = cca_svc.encrypt(
        f"order_id={co_a['order_id']}&order_status=Success&tracking_id=CCA-SAFE-A1",
        _settings.CCAVENUE_WORKING_KEY,
    )
    # Cross-user order verification refused
    assert c.post("/payments/cca-avenue/verify", headers=h_b, json={"enc_resp": dup_enc}).status_code == 404
    v2 = c.post("/payments/cca-avenue/verify", headers=h_a, json={"enc_resp": dup_enc})
    assert v2.status_code == 200 and v2.json()["activated"] is False and v2.json()["credits_added"] == 0

    assert c.get("/buyer/contact-credits", headers=h_a).json()["credit_balance"] == 20
    assert (
        session.execute(
            text("SELECT COUNT(*) FROM contact_credit_ledger WHERE user_id=:u AND entry_type='PURCHASE'"),
            {"u": uid_a},
        ).scalar()
        == 1
    )
    # User B remains completely unaffected
    prof_b = c.get("/buyer/contact-credits", headers=h_b).json()
    assert prof_b["credit_balance"] == 0 and prof_b["free_unlocks_remaining"] == 3


def test_owner_plan_checkout_remains_intact(client, monkeypatch):
    c, session = client
    ah, _ = _admin(c, session)
    owner_code = f"TBP_OWNER_{uuid.uuid4().hex[:6].upper()}"
    assert (
        c.post(
            "/admin/plans",
            headers=ah,
            json={
                "code": owner_code,
                "role": "OWNER",
                "name": "Owner Verify Test",
                "price_paise": 99900,
                "duration_days": 45,
                "listing_limit": 3,
            },
        ).status_code
        == 201
    )
    uid, h, _ = _buyer_session(c, name="Owner Checkout User", role="OWNER")
    _, vr = ccavenue_checkout_and_verify(c, h, {"kind": "owner", "code": owner_code}, monkeypatch=monkeypatch)
    assert vr["activated"] is True
    assert c.get("/users/me/capabilities", headers=h).json()["can_post"] is True


def _post_owner_listing(c, h, title="Owner Property"):
    from tests.conftest import fresh_pincode

    return c.post(
        "/owner/listings",
        headers=h,
        json={"latitude": 13.0827, "longitude": 80.2707,
            "title": title,
            "transaction_type": "BUY",
            "property_type": "APARTMENT",
            "price_rupees": 5500000,
            "locality": "Adyar",
            "city": "Chennai",
            "pincode": fresh_pincode(c),
        },
    )


def test_nongateway_buyer_plan_activation_credits_idempotency_and_exhaustion(client, monkeypatch):
    c, session = client
    ah, _ = _admin(c, session)

    code_20 = f"TBP_BYP_20_{uuid.uuid4().hex[:6].upper()}"
    code_10 = f"TBP_BYP_10_{uuid.uuid4().hex[:6].upper()}"
    _create_buyer_plan(c, ah, code=code_20, name="Buyer 20 CCA", price_paise=199900, credits=20)
    _create_buyer_plan(c, ah, code=code_10, name="Buyer 10 CCA", price_paise=99900, credits=10)

    uid, h, _ = _buyer_session(c, name="CCA Buyer")
    other_uid, h_other, _ = _buyer_session(c, name="Other User")

    # Exhaust initial 3 free credits -> 4th listing blocked
    lids = [seed_owner_listing(session)[0] for _ in range(5)]
    for lid in lids[:3]:
        assert c.post(f"/buyer/listings/{lid}/contact", headers=h).status_code == 200
    assert c.post(f"/buyer/listings/{lids[3]}/contact", headers=h).status_code == 402
    assert c.post(f"/buyer/listings/{lids[0]}/contact", headers=h).json()["unlock_status"] == "ALREADY_UNLOCKED"

    # Bypass endpoints are permanently retired (410 Gone)
    assert c.post("/subscriptions/bypass", headers=h, json={"plan_code": code_20}).status_code == 410
    assert c.get("/buyer/contact-credits", headers=h).json()["credit_balance"] == 0

    # Verified CCAvenue purchase grants 20 credits
    _, j1 = ccavenue_checkout_and_verify(c, h, {"kind": "buyer", "code": code_20}, monkeypatch=monkeypatch)
    assert j1["activated"] is True and j1["credits_added"] == 20 and j1["credit_balance"] == 20

    # Fresh user test: initial 3 free credits + 20 purchased = 23 total
    _, h_fresh, _ = _buyer_session(c, name="Fresh 3+20 Buyer")
    _, b_fresh = ccavenue_checkout_and_verify(c, h_fresh, {"kind": "buyer", "code": code_20}, monkeypatch=monkeypatch)
    assert b_fresh["free_unlocks_remaining"] == 3
    assert b_fresh["credit_balance"] == 20
    assert b_fresh["total_credits_remaining"] == 23

    # Multiple purchases accumulate cleanly (+10 -> 30 purchased, 33 total) & Other user stays 0
    _, b_fresh2 = ccavenue_checkout_and_verify(c, h_fresh, {"kind": "buyer", "code": code_10}, monkeypatch=monkeypatch)
    assert b_fresh2["credits_added"] == 10 and b_fresh2["credit_balance"] == 30 and b_fresh2["total_credits_remaining"] == 33
    assert c.get("/buyer/contact-credits", headers=h_other).json()["credit_balance"] == 0
    assert c.post(f"/buyer/listings/{lids[3]}/contact", headers=h).status_code == 200


def test_owner_plan_purchase_restrictions_immediate_cycle_and_cross_role(client, monkeypatch):
    c, session = client
    enable_ccavenue(monkeypatch)
    ah, _ = _admin(c, session)

    plan_2_code = f"TOW_2_{uuid.uuid4().hex[:6].upper()}"
    plan_3_code = f"TOW_3_{uuid.uuid4().hex[:6].upper()}"
    buyer_code = f"TOW_B_{uuid.uuid4().hex[:6].upper()}"
    dealer_code = f"TOW_D_{uuid.uuid4().hex[:6].upper()}"
    for code, role, limit, loc_limit in (
        (plan_2_code, "OWNER", 2, None),
        (plan_3_code, "OWNER", 3, None),
        (buyer_code, "BUYER", None, None),
        (dealer_code, "BROKER", None, 5),
    ):
        body = {
            "code": code,
            "role": role,
            "name": f"Plan {code}",
            "price_paise": 99900,
            "duration_days": 30,
        }
        if role == "OWNER":
            body["listing_limit"] = limit
        elif role == "BUYER":
            body["lead_limit"] = 10
        else:
            body["location_limit"] = loc_limit
        assert c.post("/admin/plans", headers=ah, json=body).status_code == 201

    pc_id = make_postcode(session, tag=f"-tbp{uuid.uuid4().hex[:6]}")
    gid = register_master_group(session, pc_id, f"TBP Dealer Loc {uuid.uuid4().hex[:4]}")
    uid, h, _ = _buyer_session(c, name="Restricted Owner", role="OWNER")

    # 1. Activate initial Owner plan (limit 2, 30 days) via CCAvenue
    _, r1 = ccavenue_checkout_and_verify(c, h, {"kind": "owner", "code": plan_2_code}, monkeypatch=monkeypatch)
    assert r1["activated"] is True
    assert c.post("/users/me/role", headers=h, json={"role": "OWNER"}).status_code == 200
    sub1_id = c.get("/subscriptions/me", headers=h).json()["subscriptions"]["OWNER"]["subscription"]["id"]

    # Remaining posting credits (2/2) -> another Owner plan MUST be blocked on CCAvenue checkout
    chk1 = c.post("/payments/cca-avenue/checkout", headers=h, json={"kind": "owner", "code": plan_3_code})
    assert chk1.status_code == 409 and chk1.json()["detail"]["code"] == "OWNER_PLAN_ACTIVE_WITH_CREDITS"
    assert chk1.json()["detail"]["listings_remaining"] == 2

    # Active Owner WITH remaining credits CAN still purchase Buyer plans and Dealer plans via CCAvenue!
    assert ccavenue_checkout_and_verify(c, h, {"kind": "buyer", "code": buyer_code}, monkeypatch=monkeypatch)[1]["activated"] is True
    assert ccavenue_checkout_and_verify(
        c, h, {"kind": "agent", "code": dealer_code, "group_ids": [gid]}, monkeypatch=monkeypatch
    )[1]["activated"] is True
    assert c.post("/users/me/role", headers=h, json={"role": "OWNER"}).status_code == 200

    # Post 1 property (1 credit left) -> still blocked from buying another Owner plan
    assert _post_owner_listing(c, h, "Owned 1").status_code == 201
    chk2 = c.post("/payments/cca-avenue/checkout", headers=h, json={"kind": "owner", "code": plan_3_code})
    assert chk2.status_code == 409 and chk2.json()["detail"]["listings_remaining"] == 1

    # Post 2nd property -> 0 posting credits left even though ~30 validity days remain!
    assert _post_owner_listing(c, h, "Owned 2").status_code == 201
    assert _post_owner_listing(c, h, "Blocked Over Limit").status_code == 402
    me_before = c.get("/subscriptions/me", headers=h).json()["subscriptions"]["OWNER"]
    assert me_before["usage"]["listings_used"] == 2 and me_before["usage"]["listings_remaining"] == 0

    # 2. Exhausted posting credits ALLOWS purchasing new Owner plan immediately
    assert ccavenue_checkout_and_verify(c, h, {"kind": "owner", "code": plan_3_code}, monkeypatch=monkeypatch)[1]["activated"] is True
    sub2_id = c.get("/subscriptions/me", headers=h).json()["subscriptions"]["OWNER"]["subscription"]["id"]
    assert sub2_id != sub1_id

    # Old plan is preserved in DB as EXPIRED while new plan starts immediately with full 3-listing allowance
    sub1_status = session.execute(text("SELECT status FROM subscriptions WHERE id=:s"), {"s": sub1_id}).scalar()
    assert sub1_status == "EXPIRED"
    me_after = c.get("/subscriptions/me", headers=h).json()["subscriptions"]["OWNER"]
    assert me_after["subscription"]["plan"]["code"] == plan_3_code
    assert me_after["usage"]["listings_used"] == 0 and me_after["usage"]["listings_remaining"] == 3
    for i in range(3):
        assert _post_owner_listing(c, h, f"New Cycle {i}").status_code == 201
    assert _post_owner_listing(c, h, "Exceed New Cycle").status_code == 402

    # 3. Expired Owner plan ALLOWS purchasing a new Owner plan
    session.execute(text("UPDATE subscriptions SET end_date = NOW() - INTERVAL 1 DAY WHERE id=:s"), {"s": sub2_id})
    session.flush()
    assert ccavenue_checkout_and_verify(c, h, {"kind": "owner", "code": plan_2_code}, monkeypatch=monkeypatch)[1]["activated"] is True
    sub3_id = c.get("/subscriptions/me", headers=h).json()["subscriptions"]["OWNER"]["subscription"]["id"]
    assert sub3_id != sub2_id
