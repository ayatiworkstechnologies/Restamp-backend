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

from tests.conftest import auth_header, captured_otp_code
from tests.test_admin import _admin
from tests.test_owner_leads import seed_owner_listing
from tests.test_payments import (  # noqa: F401
    _captured_payload,
    _checkout_sig,
    _webhook,
    fake_rzp,
    razorpay,
)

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


def test_buyer_plan_listing_order_verification_and_credit_allocation(client, razorpay, fake_rzp):
    c, session = client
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

    # 2. Order creation binds authenticated user_id and actual configured DB price (199900)
    co = c.post("/payments/checkout", headers=h, json={"kind": "buyer", "code": code_20})
    assert co.status_code == 200, co.text
    order = co.json()
    assert order["amount_paise"] == 199900
    assert order["plan"]["code"] == code_20
    assert fake_rzp.orders[order["razorpay_order_id"]]["notes"]["user_id"] == str(uid)
    # Before verification: 0 credits granted
    assert c.get("/buyer/contact-credits", headers=h).json()["credit_balance"] == 0

    # 3 & 4 & 5. Successful Razorpay verify grants 20 credits and preserves 3 free credits -> 23 total
    pay_id = "pay_BP_20_1"
    vr = c.post(
        "/payments/verify",
        headers=h,
        json={
            "razorpay_order_id": order["razorpay_order_id"],
            "razorpay_payment_id": pay_id,
            "razorpay_signature": _checkout_sig(order["razorpay_order_id"], pay_id),
        },
    )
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


def test_multiple_buyer_plan_purchases_accumulate_and_never_expire(client, razorpay, fake_rzp):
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
    co1 = c.post("/payments/checkout", headers=h, json={"kind": "buyer", "code": code_20}).json()
    pid1 = "pay_ACC_1"
    r1 = c.post(
        "/payments/verify",
        headers=h,
        json={
            "razorpay_order_id": co1["razorpay_order_id"],
            "razorpay_payment_id": pid1,
            "razorpay_signature": _checkout_sig(co1["razorpay_order_id"], pid1),
        },
    )
    assert r1.status_code == 200 and r1.json()["credit_balance"] == 20

    # Purchase #2: +10 credits -> accumulates to 30 purchased + 2 free remaining = 32 total
    co2 = c.post("/payments/checkout", headers=h, json={"kind": "buyer", "code": code_10}).json()
    pid2 = "pay_ACC_2"
    r2 = c.post(
        "/payments/verify",
        headers=h,
        json={
            "razorpay_order_id": co2["razorpay_order_id"],
            "razorpay_payment_id": pid2,
            "razorpay_signature": _checkout_sig(co2["razorpay_order_id"], pid2),
        },
    )
    assert r2.status_code == 200 and r2.json()["credits_added"] == 10 and r2.json()["credit_balance"] == 30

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


def test_failed_cancelled_and_duplicate_payments_never_grant_extra_credits(client, razorpay, fake_rzp):
    c, session = client
    ah, _ = _admin(c, session)

    code_20 = f"TBP_SAFE_20_{uuid.uuid4().hex[:6].upper()}"
    _create_buyer_plan(c, ah, code=code_20, name="Safe 20", price_paise=199900, credits=20)

    uid_a, h_a, _ = _buyer_session(c, name="Safe User A")
    uid_b, h_b, _ = _buyer_session(c, name="Safe User B")

    # 7 & 8: Checkout created, never verified (cancelled checkout), or bad sig, or failed webhook -> 0 credits
    co_cancel = c.post("/payments/checkout", headers=h_a, json={"kind": "buyer", "code": code_20}).json()
    assert c.get("/buyer/contact-credits", headers=h_a).json()["credit_balance"] == 0

    bad = c.post(
        "/payments/verify",
        headers=h_a,
        json={
            "razorpay_order_id": co_cancel["razorpay_order_id"],
            "razorpay_payment_id": "pay_BAD",
            "razorpay_signature": "0" * 64,
        },
    )
    assert bad.status_code == 400
    assert c.get("/buyer/contact-credits", headers=h_a).json()["credit_balance"] == 0

    failed_evt = {
        "event": "payment.failed",
        "payload": {
            "payment": {
                "entity": {
                    "id": "pay_FAIL_1",
                    "order_id": co_cancel["razorpay_order_id"],
                    "amount": 199900,
                    "status": "failed",
                }
            }
        },
    }
    assert _webhook(c, failed_evt, event_id=f"evt_fail_{uuid.uuid4().hex[:6]}").status_code == 200
    assert c.get("/buyer/contact-credits", headers=h_a).json()["credit_balance"] == 0

    # Cross-user order verification refused (User B cannot verify User A's order)
    co_a = c.post("/payments/checkout", headers=h_a, json={"kind": "buyer", "code": code_20}).json()
    pid_a = "pay_SAFE_A1"
    sig_a = _checkout_sig(co_a["razorpay_order_id"], pid_a)
    assert (
        c.post(
            "/payments/verify",
            headers=h_b,
            json={
                "razorpay_order_id": co_a["razorpay_order_id"],
                "razorpay_payment_id": pid_a,
                "razorpay_signature": sig_a,
            },
        ).status_code
        == 404
    )

    # Verify once -> +20 credits to User A only
    v1 = c.post(
        "/payments/verify",
        headers=h_a,
        json={
            "razorpay_order_id": co_a["razorpay_order_id"],
            "razorpay_payment_id": pid_a,
            "razorpay_signature": sig_a,
        },
    )
    assert v1.status_code == 200 and v1.json()["activated"] is True and v1.json()["credits_added"] == 20

    # 10. Duplicate verification grants 0 duplicate credits
    v2 = c.post(
        "/payments/verify",
        headers=h_a,
        json={
            "razorpay_order_id": co_a["razorpay_order_id"],
            "razorpay_payment_id": pid_a,
            "razorpay_signature": sig_a,
        },
    )
    assert v2.status_code == 200 and v2.json()["activated"] is False and v2.json()["credits_added"] == 0

    # 11. Duplicate webhook deliveries grant 0 duplicate credits
    cap_payload = _captured_payload(co_a["razorpay_order_id"], 199900, pid_a)
    for tag in ("d1", "d2"):
        assert _webhook(c, cap_payload, event_id=f"evt_dup_{tag}_{pid_a}").status_code == 200
    # Same event id replay
    assert _webhook(c, cap_payload, event_id=f"evt_dup_d1_{pid_a}").json().get("duplicate") is True

    assert c.get("/buyer/contact-credits", headers=h_a).json()["credit_balance"] == 20
    assert (
        session.execute(
            text("SELECT COUNT(*) FROM contact_credit_ledger WHERE user_id=:u AND entry_type='PURCHASE'"),
            {"u": uid_a},
        ).scalar()
        == 1
    )
    # 12. User B remains completely unaffected
    prof_b = c.get("/buyer/contact-credits", headers=h_b).json()
    assert prof_b["credit_balance"] == 0 and prof_b["free_unlocks_remaining"] == 3


def test_owner_plan_checkout_remains_intact(client, razorpay, fake_rzp):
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
    co = c.post("/payments/checkout", headers=h, json={"kind": "owner", "code": owner_code})
    assert co.status_code == 200
    oid = co.json()["razorpay_order_id"]
    pid = "pay_OWN_OK"
    vr = c.post(
        "/payments/verify",
        headers=h,
        json={
            "razorpay_order_id": oid,
            "razorpay_payment_id": pid,
            "razorpay_signature": _checkout_sig(oid, pid),
        },
    )
    assert vr.status_code == 200 and vr.json()["activated"] is True
    assert c.get("/users/me/capabilities", headers=h).json()["can_post"] is True


# --- Non-gateway Buyer plan activation & Owner plan purchase restrictions ------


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


def test_nongateway_buyer_plan_activation_credits_idempotency_and_exhaustion(client):
    c, session = client
    ah, _ = _admin(c, session)

    code_20 = f"TBP_BYP_20_{uuid.uuid4().hex[:6].upper()}"
    code_10 = f"TBP_BYP_10_{uuid.uuid4().hex[:6].upper()}"
    _create_buyer_plan(c, ah, code=code_20, name="Buyer 20 NonGW", price_paise=199900, credits=20)
    _create_buyer_plan(c, ah, code=code_10, name="Buyer 10 NonGW", price_paise=99900, credits=10)

    uid, h, _ = _buyer_session(c, name="NonGW Buyer")
    other_uid, h_other, _ = _buyer_session(c, name="Other User")

    # Exhaust initial 3 free credits -> 4th listing blocked
    lids = [seed_owner_listing(session)[0] for _ in range(5)]
    for lid in lids[:3]:
        assert c.post(f"/buyer/listings/{lid}/contact", headers=h).status_code == 200
    assert c.post(f"/buyer/listings/{lids[3]}/contact", headers=h).status_code == 402
    # Previously revealed listing remains free on repeat views
    assert c.post(f"/buyer/listings/{lids[0]}/contact", headers=h).json()["unlock_status"] == "ALREADY_UNLOCKED"

    # Invalid / unauthenticated bypass activation grants zero credits
    assert c.post("/subscriptions/bypass", json={"plan_code": code_20}).status_code == 401
    assert c.post("/subscriptions/bypass", headers=h, json={"plan_code": "RESTAMP_BUYER_FREE"}).status_code == 422
    assert c.post("/subscriptions/bypass", headers=h, json={"plan_code": "NO_SUCH_PLAN"}).status_code == 404
    assert c.get("/buyer/contact-credits", headers=h).json()["credit_balance"] == 0

    # Non-gateway Pay Now activation (no Razorpay required/configured!)
    b1 = c.post(
        "/subscriptions/bypass",
        headers=h,
        json={"plan_code": code_20, "idempotency_key": "ck_buyer_1"},
    )
    assert b1.status_code == 200, b1.text
    j1 = b1.json()
    assert j1["already_active"] is False and j1["credits_added"] == 20 and j1["credit_balance"] == 20

    # Duplicate activation with same idempotency_key grants 0 duplicate credits
    b1_dup = c.post(
        "/subscriptions/bypass",
        headers=h,
        json={"plan_code": code_20, "idempotency_key": "ck_buyer_1"},
    )
    assert b1_dup.status_code == 200
    assert b1_dup.json()["already_active"] is True and b1_dup.json()["credits_added"] == 0
    assert c.get("/buyer/contact-credits", headers=h).json()["credit_balance"] == 20

    # Fresh user test: initial 3 free credits + 20 purchased = 23 total
    _, h_fresh, _ = _buyer_session(c, name="Fresh 3+20 Buyer")
    b_fresh = c.post(
        "/subscriptions/bypass",
        headers=h_fresh,
        json={"plan_code": code_20, "idempotency_key": "ck_fresh_1"},
    ).json()
    assert b_fresh["free_unlocks_remaining"] == 3
    assert b_fresh["credit_balance"] == 20
    assert b_fresh["total_credits_remaining"] == 23

    # Multiple purchases accumulate cleanly (+10 -> 30 purchased, 33 total) & Other user stays 0
    b_fresh2 = c.post(
        "/subscriptions/bypass",
        headers=h_fresh,
        json={"plan_code": code_10, "idempotency_key": "ck_fresh_2"},
    ).json()
    assert b_fresh2["credits_added"] == 10 and b_fresh2["credit_balance"] == 30 and b_fresh2["total_credits_remaining"] == 33
    assert c.get("/buyer/contact-credits", headers=h_other).json()["credit_balance"] == 0
    # Can now reveal previously blocked listing on h
    assert c.post(f"/buyer/listings/{lids[3]}/contact", headers=h).status_code == 200


def test_owner_plan_purchase_restrictions_immediate_cycle_and_cross_role(client, razorpay, fake_rzp):
    c, session = client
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

    uid, h, _ = _buyer_session(c, name="Restricted Owner", role="OWNER")

    # 1. Activate initial Owner plan (limit 2, 30 days)
    r1 = c.post("/subscriptions/bypass", headers=h, json={"plan_code": plan_2_code, "idempotency_key": "ow_1"})
    assert r1.status_code == 200, r1.text
    sub1_id = r1.json()["id"]

    # Remaining posting credits (2/2) -> another Owner plan MUST be blocked on bypass & checkout
    blk1 = c.post("/subscriptions/bypass", headers=h, json={"plan_code": plan_3_code, "idempotency_key": "ow_2"})
    assert blk1.status_code == 409 and blk1.json()["detail"]["code"] == "OWNER_PLAN_ACTIVE_WITH_CREDITS"
    assert blk1.json()["detail"]["listings_remaining"] == 2
    chk1 = c.post("/payments/checkout", headers=h, json={"kind": "owner", "code": plan_3_code})
    assert chk1.status_code == 409 and chk1.json()["detail"]["code"] == "OWNER_PLAN_ACTIVE_WITH_CREDITS"

    # Active Owner WITH remaining credits CAN still purchase Buyer plans and Dealer plans!
    assert c.post("/subscriptions/bypass", headers=h, json={"plan_code": buyer_code, "idempotency_key": "ow_buyer"}).status_code == 200
    assert c.post("/users/me/role", headers=h, json={"role": "BROKER"}).status_code == 200
    assert c.post("/subscriptions/bypass", headers=h, json={"plan_code": dealer_code, "idempotency_key": "ow_dealer"}).status_code == 200
    assert c.post("/users/me/role", headers=h, json={"role": "OWNER"}).status_code == 200

    # Post 1 property (1 credit left) -> still blocked from buying another Owner plan
    assert _post_owner_listing(c, h, "Owned 1").status_code == 201
    blk2 = c.post("/subscriptions/bypass", headers=h, json={"plan_code": plan_3_code, "idempotency_key": "ow_3"})
    assert blk2.status_code == 409 and blk2.json()["detail"]["listings_remaining"] == 1

    # Post 2nd property -> 0 posting credits left even though ~30 validity days remain!
    assert _post_owner_listing(c, h, "Owned 2").status_code == 201
    assert _post_owner_listing(c, h, "Blocked Over Limit").status_code == 402
    me_before = c.get("/subscriptions/me", headers=h).json()["subscriptions"]["OWNER"]
    assert me_before["usage"]["listings_used"] == 2 and me_before["usage"]["listings_remaining"] == 0

    # 2. Exhausted posting credits ALLOWS purchasing new Owner plan immediately
    r2 = c.post("/subscriptions/bypass", headers=h, json={"plan_code": plan_3_code, "idempotency_key": "ow_4"})
    assert r2.status_code == 200, r2.text
    j2 = r2.json()
    assert j2["id"] != sub1_id and j2["status"] == "ACTIVE"

    # Old plan is preserved in DB as EXPIRED while new plan starts immediately with full 3-listing allowance
    sub1_status = session.execute(text("SELECT status FROM subscriptions WHERE id=:s"), {"s": sub1_id}).scalar()
    assert sub1_status == "EXPIRED"
    me_after = c.get("/subscriptions/me", headers=h).json()["subscriptions"]["OWNER"]
    assert me_after["subscription"]["plan"]["code"] == plan_3_code
    assert me_after["usage"]["listings_used"] == 0 and me_after["usage"]["listings_remaining"] == 3
    for i in range(3):
        assert _post_owner_listing(c, h, f"New Cycle {i}").status_code == 201
    assert _post_owner_listing(c, h, "Exceed New Cycle").status_code == 402

    # 3. Expired Owner plan (even with credits remaining on it) ALLOWS purchasing a new Owner plan
    session.execute(text("UPDATE subscriptions SET end_date = NOW() - INTERVAL 1 DAY WHERE id=:s"), {"s": j2["id"]})
    session.flush()
    r3 = c.post("/subscriptions/bypass", headers=h, json={"plan_code": plan_2_code, "idempotency_key": "ow_5"})
    assert r3.status_code == 200 and r3.json()["id"] != j2["id"]
