"""Comprehensive backend tests for RESTAMP Buyer flow and multi-role switching.

Covers all 20 required scenarios:
1. First-time registration with Name + optional Email + Buyer -> lands in Buyer
2. First-time registration with Name + optional Email + Owner -> lands in Owner (not Buyer)
3. First-time registration with Name + optional Email + Dealer -> lands in Dealer (not Buyer)
4. Subsequent login with single Buyer role -> BUYER only
5. Subsequent login with single Owner role -> OWNER only
6. Subsequent login with single Dealer role -> BROKER only
7. Subsequent login with Buyer + Owner -> available_roles == [BUYER, OWNER]
8. Subsequent login with Buyer + Dealer -> available_roles == [BUYER, BROKER]
9. Subsequent login with Owner + Dealer -> available_roles == [OWNER, BROKER]
10. Subsequent login with Buyer + Owner + Dealer -> available_roles == [BUYER, OWNER, BROKER]
11. New user activating Buyer receives 3 free credits once (not reset on re-login)
12. Purchased Buyer credits add to balance accurately (no time expiry)
13. First-time reveal consumes 1 credit; repeat consumes 0; zero balance blocks new reveals
14. Switching Dealer -> logout -> login -> Owner works without error
15. Switching Owner -> logout -> login -> Dealer works without error
16. Only Owners can post properties (Buyers & Dealers blocked unless holding Owner access)
17. Owner & Dealer plans can coexist and switch cleanly
18. Buyer Menu plans (Buyer, Owner, Dealer) remain exposed via public catalogue endpoints
19. Role purchase isolation between users
20. Role switching preserves user profile, plans, contact credits, wishlist, enquiries, and properties
"""
from __future__ import annotations

import hmac
import hashlib
import json

from sqlalchemy import text

from tests.conftest import auth_header, captured_otp_code, fresh_pincode
from tests.test_admin import _admin
from tests.test_owner_leads import seed_owner_listing
from tests.test_payments import _checkout_sig, fake_rzp, razorpay  # noqa: F401
from tests.test_viewed_properties import _seed_listing

_n = {"i": 0}
_p = {"i": 0}


def _phone():
    _n["i"] += 1
    return f"+916771{_n['i']:06d}"


def _otp_login(c, phone: str):
    assert c.post("/auth/otp/request", json={"phone": phone}).status_code == 200
    r = c.post("/auth/otp/verify", json={"phone": phone, "code": captured_otp_code(phone)})
    assert r.status_code == 200, r.text
    tok = r.json()
    return tok, auth_header(tok["access_token"])


def _complete_reg(c, h, display_name: str, role: str, email: str | None = None):
    payload = {"display_name": display_name, "role": role}
    if email is not None:
        payload["email"] = email
    return c.post("/auth/complete-registration", json=payload, headers=h)


def _plan(c, ah, role: str, *, listing_limit: int | None = None, location_limit: int | None = None) -> str:
    _p["i"] += 1
    body = {
        "code": f"TBF_{role[:2]}_{_p['i']:04d}",
        "role": role,
        "name": f"Test {role} {_p['i']}",
        "price_paise": 99900,
        "duration_days": 30,
    }
    if role == "OWNER":
        body["listing_limit"] = listing_limit if listing_limit is not None else 5
    elif role == "BROKER":
        body["location_limit"] = location_limit if location_limit is not None else 3
    else:
        body["lead_limit"] = 10
    r = c.post("/admin/plans", json=body, headers=ah)
    assert r.status_code == 201, r.text
    return r.json()["code"]


def _assign(c, ah, uid: int, code: str):
    return c.post(f"/admin/users/{uid}/subscription", json={"plan_code": code, "reason": "buyer flow test"}, headers=ah)


def _post_listing(c, h, title="Owner Residence"):
    return c.post(
        "/owner/listings",
        headers=h,
        json={"latitude": 13.0827, "longitude": 80.2707,
            "title": title,
            "transaction_type": "BUY",
            "property_type": "APARTMENT",
            "price_rupees": 7500000,
            "locality": "Adyar",
            "city": "Chennai",
            "pincode": fresh_pincode(c),
        },
    )


def _buy_credits_25(c, ah, h, uid):
    # Ensure pack price is configured by admin and buy 25 credits via verified Razorpay webhook/verify.
    r_cfg = c.put("/admin/contact-credits/pack", json={"price_paise": 49900}, headers=ah)
    assert r_cfg.status_code == 200, r_cfg.text
    co = c.post("/payments/checkout", json={"kind": "credits", "code": "RESTAMP_CONTACT_CREDITS_25"}, headers=h)
    assert co.status_code == 200, co.text
    oid = co.json()["razorpay_order_id"]
    pid = f"pay_cc_{uid}_{_p['i']}"
    _p["i"] += 1
    vr = c.post(
        "/payments/verify",
        json={"razorpay_order_id": oid, "razorpay_payment_id": pid, "razorpay_signature": _checkout_sig(oid, pid)},
        headers=h,
    )
    assert vr.status_code == 200, vr.text
    return vr.json()


# --- Scenarios 1-3: First-time registration ------------------------------------


def test_first_time_registration_all_three_roles_independent(client):
    c, _session = client

    # Scenario 1: Buyer
    p1 = _phone()
    tok1, h1 = _otp_login(c, p1)
    assert tok1["profile_completed"] is False
    # Whitespace-only / empty name is refused (name is required).
    assert _complete_reg(c, h1, "   ", "BUYER").status_code == 422
    me1 = _complete_reg(c, h1, "Aarav Buyer", "BUYER", "aarav@example.com")
    assert me1.status_code == 200, me1.text
    b1 = me1.json()
    assert b1["display_name"] == "Aarav Buyer"
    assert b1["email"] == "aarav@example.com"
    assert b1["role"] == "BUYER"
    assert b1["profile_completed"] is True
    assert b1["available_roles"] == ["BUYER"]
    # Second completion attempt is refused so initial registration cannot be overwritten.
    assert _complete_reg(c, h1, "Hack", "OWNER").status_code == 409

    # Scenario 2: Owner (not forced to become a Buyer; email omitted/optional)
    p2 = _phone()
    tok2, h2 = _otp_login(c, p2)
    assert tok2["profile_completed"] is False
    me2 = _complete_reg(c, h2, "Meera Owner", "OWNER", None)
    assert me2.status_code == 200, me2.text
    b2 = me2.json()
    assert b2["display_name"] == "Meera Owner"
    assert b2["email"] is None
    assert b2["role"] == "OWNER"
    assert b2["profile_completed"] is True
    assert b2["available_roles"] == ["OWNER"]

    # Scenario 3: Dealer (DEALER alias -> BROKER, not forced to become a Buyer)
    p3 = _phone()
    _tok3, h3 = _otp_login(c, p3)
    me3 = _complete_reg(c, h3, "Vikram Dealer", "DEALER", "vikram@example.com")
    assert me3.status_code == 200, me3.text
    b3 = me3.json()
    assert b3["role"] == "BROKER"
    assert b3["profile_completed"] is True
    assert b3["available_roles"] == ["BROKER"]


# --- Scenarios 4-10: Subsequent login routing matrix ---------------------------


def test_subsequent_login_single_role_routing_matrix(client):
    c, _s = client
    cases = [
        ("BUYER", "BUYER"),
        ("OWNER", "OWNER"),
        ("DEALER", "BROKER"),
    ]
    for reg_role, expected_role in cases:
        phone = _phone()
        _t, h = _otp_login(c, phone)
        assert _complete_reg(c, h, f"User {reg_role}", reg_role).status_code == 200
        # Subsequent login
        tok_next, h_next = _otp_login(c, phone)
        assert tok_next["profile_completed"] is True
        assert tok_next["available_roles"] == [expected_role]
        me_next = c.get("/auth/me", headers=h_next).json()
        assert me_next["profile_completed"] is True
        assert me_next["available_roles"] == [expected_role]


def test_subsequent_login_multi_role_combinations(client, razorpay, fake_rzp):
    c, session = client
    ah, _ = _admin(c, session)

    # Scenario 7: Buyer + Owner
    p_bo = _phone()
    tok, h = _otp_login(c, p_bo)
    _complete_reg(c, h, "Buyer Plus Owner", "BUYER")
    assert _assign(c, ah, tok["user_id"], _plan(c, ah, "OWNER")).status_code == 200
    tok2, _ = _otp_login(c, p_bo)
    assert set(tok2["available_roles"]) == {"BUYER", "OWNER"}

    # Scenario 8: Buyer + Dealer
    p_bd = _phone()
    tok, h = _otp_login(c, p_bd)
    _complete_reg(c, h, "Buyer Plus Dealer", "BUYER")
    assert _assign(c, ah, tok["user_id"], _plan(c, ah, "BROKER")).status_code == 200
    tok2, _ = _otp_login(c, p_bd)
    assert set(tok2["available_roles"]) == {"BUYER", "BROKER"}

    # Scenario 9: Owner + Dealer (NO Buyer plan yet -> only OWNER + BROKER)
    p_od = _phone()
    tok, h = _otp_login(c, p_od)
    _complete_reg(c, h, "Owner Plus Dealer", "OWNER")
    assert _assign(c, ah, tok["user_id"], _plan(c, ah, "BROKER")).status_code == 200
    tok2, _ = _otp_login(c, p_od)
    assert set(tok2["available_roles"]) == {"OWNER", "BROKER"}

    # Scenario 10: Buyer + Owner + Dealer (via Owner + Dealer + Buyer credits or plan)
    p_all = _phone()
    tok, h = _otp_login(c, p_all)
    _complete_reg(c, h, "All Three Roles", "OWNER")
    assert _assign(c, ah, tok["user_id"], _plan(c, ah, "BROKER")).status_code == 200
    assert _assign(c, ah, tok["user_id"], _plan(c, ah, "BUYER")).status_code == 200
    tok2, _ = _otp_login(c, p_all)
    assert set(tok2["available_roles"]) == {"BUYER", "OWNER", "BROKER"}
    # Free Buyer credit pack purchase also grants BUYER onto Owner+Dealer account
    p_od_cc = _phone()
    t_cc, h_cc = _otp_login(c, p_od_cc)
    _complete_reg(c, h_cc, "Owner Dealer Credits", "DEALER")
    assert _assign(c, ah, t_cc["user_id"], _plan(c, ah, "OWNER")).status_code == 200
    _buy_credits_25(c, ah, h_cc, t_cc["user_id"])
    t_cc2, _ = _otp_login(c, p_od_cc)
    assert set(t_cc2["available_roles"]) == {"BUYER", "OWNER", "BROKER"}


# --- Scenarios 11-13: Buyer credits lifecycle ----------------------------------


def test_buyer_credits_grant_consume_repeat_and_zero_balance(client, razorpay, fake_rzp):
    c, session = client
    ah, _ = _admin(c, session)

    phone = _phone()
    tok, h = _otp_login(c, phone)
    _complete_reg(c, h, "Credit Buyer", "BUYER")

    # Scenario 11: 3 free credits granted once; no expiry; not re-granted on re-login
    ent0 = c.get("/buyer/contact-credits", headers=h).json()
    assert ent0["free_unlocks_total"] == 3
    assert ent0["free_unlocks_remaining"] == 3
    assert ent0["total_credits_granted"] == 3
    assert ent0["total_credits_used"] == 0
    assert ent0["total_credits_remaining"] == 3
    assert ent0["expires_at"] is None

    lids = [seed_owner_listing(session)[0] for _ in range(5)]

    # Scenario 13a: first reveal consumes 1 free credit; repeat reveal consumes 0
    r1 = c.post(f"/buyer/listings/{lids[0]}/contact", headers=h)
    assert r1.status_code == 200
    assert c.get("/buyer/contact-credits", headers=h).json()["total_credits_remaining"] == 2
    r1_repeat = c.post(f"/buyer/listings/{lids[0]}/contact", headers=h)
    assert r1_repeat.status_code == 200
    assert c.get("/buyer/contact-credits", headers=h).json()["total_credits_remaining"] == 2

    # Consume remaining 2 free credits
    assert c.post(f"/buyer/listings/{lids[1]}/contact", headers=h).status_code == 200
    assert c.post(f"/buyer/listings/{lids[2]}/contact", headers=h).status_code == 200

    # Re-login does NOT grant 3 more free credits
    _tok2, h2 = _otp_login(c, phone)
    ent_zero = c.get("/buyer/contact-credits", headers=h2).json()
    assert ent_zero["free_unlocks_remaining"] == 0
    assert ent_zero["total_credits_used"] == 3
    assert ent_zero["total_credits_remaining"] == 0

    # Scenario 13c: Zero balance blocks new reveal (402), repeat reveal stays free
    blocked = c.post(f"/buyer/listings/{lids[3]}/contact", headers=h2)
    assert blocked.status_code == 402
    assert c.post(f"/buyer/listings/{lids[0]}/contact", headers=h2).status_code == 200

    # Scenario 12: Purchased credits add cleanly & are accounted accurately
    _buy_credits_25(c, ah, h2, tok["user_id"])
    ent_paid = c.get("/buyer/contact-credits", headers=h2).json()
    assert ent_paid["credit_balance"] == 25
    assert ent_paid["purchased_credits_total"] == 25
    assert ent_paid["purchased_credits_used"] == 0
    assert ent_paid["purchased_credits_remaining"] == 25
    assert ent_paid["total_credits_granted"] == 28
    assert ent_paid["total_credits_used"] == 3
    assert ent_paid["total_credits_remaining"] == 25
    assert ent_paid["expires_at"] is None

    # Reveal 4th listing consumes 1 purchased credit; repeat consumes 0
    assert c.post(f"/buyer/listings/{lids[3]}/contact", headers=h2).status_code == 200
    ent_after = c.get("/buyer/contact-credits", headers=h2).json()
    assert ent_after["credit_balance"] == 24
    assert ent_after["purchased_credits_total"] == 25
    assert ent_after["purchased_credits_used"] == 1
    assert ent_after["purchased_credits_remaining"] == 24
    assert ent_after["total_credits_used"] == 4
    assert ent_after["total_credits_remaining"] == 24
    assert c.post(f"/buyer/listings/{lids[3]}/contact", headers=h2).status_code == 200
    assert c.get("/buyer/contact-credits", headers=h2).json()["credit_balance"] == 24


# --- Scenarios 14-17: Dealer <-> Owner, coexistence & Owner-only posting --------


def test_dealer_and_owner_switching_coexistence_and_logout_login(client):
    c, session = client
    ah, _ = _admin(c, session)

    # Scenario 14 & 15 & 17: Dual Owner + Dealer account switches freely and survives logout/login
    phone = _phone()
    tok, h = _otp_login(c, phone)
    _complete_reg(c, h, "Dual User", "DEALER")
    uid = tok["user_id"]
    assert _assign(c, ah, uid, _plan(c, ah, "BROKER")).status_code == 200
    assert _assign(c, ah, uid, _plan(c, ah, "OWNER")).status_code == 200

    # Dealer -> logout -> login -> switch to Owner
    assert c.post("/auth/logout", headers=h).status_code == 204
    tok2, h2 = _otp_login(c, phone)
    assert set(tok2["available_roles"]) == {"OWNER", "BROKER"}
    assert c.post("/users/me/role", json={"role": "OWNER"}, headers=h2).status_code == 200
    assert c.get("/auth/me", headers=h2).json()["role"] == "OWNER"

    # Owner -> logout -> login -> switch to Dealer
    assert c.post("/auth/logout", headers=h2).status_code == 204
    _tok3, h3 = _otp_login(c, phone)
    assert c.post("/users/me/role", json={"role": "BROKER"}, headers=h3).status_code == 200
    assert c.get("/auth/me", headers=h3).json()["role"] == "BROKER"
    caps = c.get("/users/me/capabilities", headers=h3).json()
    assert caps["owner"] is True and caps["dealer"] is True


def test_only_owners_can_post_properties(client):
    c, session = client
    ah, _ = _admin(c, session)

    # Buyer cannot post (403 in BUYER mode; 402 if switched to OWNER without Owner plan)
    _tb, hb = _otp_login(c, _phone())
    _complete_reg(c, hb, "Pure Buyer", "BUYER")
    assert _post_listing(c, hb).status_code == 403
    assert c.post("/users/me/role", json={"role": "OWNER"}, headers=hb).status_code == 200
    assert _post_listing(c, hb).status_code == 402

    # Dealer with active Dealer plan (no Owner plan) cannot post
    td, hd = _otp_login(c, _phone())
    _complete_reg(c, hd, "Pure Dealer", "DEALER")
    assert _assign(c, ah, td["user_id"], _plan(c, ah, "BROKER")).status_code == 200
    assert _post_listing(c, hd).status_code == 403
    assert c.post("/users/me/role", json={"role": "OWNER"}, headers=hd).status_code == 200
    assert _post_listing(c, hd).status_code == 402

    # Owner with active Owner plan CAN post
    to, ho = _otp_login(c, _phone())
    _complete_reg(c, ho, "Verified Owner", "OWNER")
    assert _assign(c, ah, to["user_id"], _plan(c, ah, "OWNER")).status_code == 200
    r = _post_listing(c, ho, title="Owner Exclusive Villa")
    assert r.status_code == 201, r.text


# --- Scenarios 18-20: Plans visibility, isolation, state preservation -----------


def test_all_three_plan_catalogues_accessible(client):
    c, _s = client
    assert c.get("/buyer/plans").status_code == 200
    assert len(c.get("/buyer/plans").json()["items"]) >= 1
    assert c.get("/subscriptions/plans?role=OWNER").status_code == 200
    assert c.get("/broker/plans").status_code == 200


def test_role_purchase_isolation_between_users(client, razorpay, fake_rzp):
    c, session = client
    ah, _ = _admin(c, session)

    pa, pb = _phone(), _phone()
    ta, ha = _otp_login(c, pa)
    tb, hb = _otp_login(c, pb)
    _complete_reg(c, ha, "User A", "BUYER")
    _complete_reg(c, hb, "User B", "BUYER")

    # User A purchases Owner plan, Dealer plan, and Contact Credits
    assert _assign(c, ah, ta["user_id"], _plan(c, ah, "OWNER")).status_code == 200
    assert _assign(c, ah, ta["user_id"], _plan(c, ah, "BROKER")).status_code == 200
    _buy_credits_25(c, ah, ha, ta["user_id"])

    # User B remains BUYER-only with 0 purchased credits
    me_b = c.get("/auth/me", headers=hb).json()
    assert me_b["available_roles"] == ["BUYER"]
    assert me_b["capabilities"]["owner"] is False
    assert me_b["capabilities"]["dealer"] is False
    assert c.get("/buyer/contact-credits", headers=hb).json()["credit_balance"] == 0


def test_role_switching_preserves_profile_plans_credits_wishlist_enquiries_and_properties(client, razorpay, fake_rzp):
    c, session = client
    ah, _ = _admin(c, session)
    other_lid, _, _ = seed_owner_listing(session)

    phone = _phone()
    tok, h = _otp_login(c, phone)
    _complete_reg(c, h, "Persistent Multi Role", "BUYER", "persist@example.com")
    uid = tok["user_id"]
    owner_code = _plan(c, ah, "OWNER", listing_limit=5)
    broker_code = _plan(c, ah, "BROKER")
    assert _assign(c, ah, uid, owner_code).status_code == 200
    assert _assign(c, ah, uid, broker_code).status_code == 200
    _buy_credits_25(c, ah, h, uid)

    # Buyer activity: wishlist + enquiry + contact reveal
    assert c.post(f"/buyer/saved/{other_lid}", headers=h).status_code == 201
    assert c.post("/buyer/enquiries", headers=h, json={"property_listing_id": other_lid, "message": "Interested"}).status_code == 201
    assert c.post(f"/buyer/listings/{other_lid}/contact", headers=h).status_code == 200

    # Switch to Owner and post a property
    assert c.post("/users/me/role", json={"role": "OWNER"}, headers=h).status_code == 200
    own_r = _post_listing(c, h, title="Kept Across Switches")
    assert own_r.status_code == 201
    own_lid = own_r.json()["listing_id"]

    # Switch Owner -> Dealer -> Buyer -> Owner -> check nothing was lost
    assert c.post("/users/me/role", json={"role": "BROKER"}, headers=h).status_code == 200
    assert c.post("/users/me/role", json={"role": "BUYER"}, headers=h).status_code == 200

    me = c.get("/auth/me", headers=h).json()
    assert me["display_name"] == "Persistent Multi Role"
    assert me["email"] == "persist@example.com"
    assert set(me["available_roles"]) == {"BUYER", "OWNER", "BROKER"}

    credits = c.get("/buyer/contact-credits", headers=h).json()
    assert credits["credit_balance"] == 25  # first reveal used 1 free credit, 25 purchased intact
    assert credits["free_unlocks_remaining"] == 2
    saved_ids = [item["listing_id"] for item in c.get("/buyer/saved", headers=h).json()["items"]]
    assert other_lid in saved_ids
    enq_ids = [item["property_listing_id"] for item in c.get("/buyer/enquiries", headers=h).json()["items"]]
    assert other_lid in enq_ids

    assert c.post("/users/me/role", json={"role": "OWNER"}, headers=h).status_code == 200
    own_ids = [item["listing_id"] for item in c.get("/owner/listings", headers=h).json()["items"]]
    assert own_lid in own_ids
