"""Module 2 tests: Admin Free-Plan Allowance Management (Owner, Buyer, Dealer).

Covers:
- RBAC (401/403 non-admins and read-only admin roles).
- Seeded initial defaults (OWNER=2, BUYER=3, BROKER=1).
- Increasing & decreasing Buyer free credits (existing & new users, consumed
  history preserved, no duplicate credits, no negative balances, existing
  purchased credit_balance untouched, > new limit capped cleanly).
- Increasing & decreasing Owner free posts (existing & new Owners, expired
  paid Owners regain remaining free allowance without counting paid posts,
  decreasing below existing posts blocks new free posts without deleting).
- Increasing & decreasing Dealer free PIN-group slots (existing & new Dealers
  via POST /broker/trial, paid PIN grants never revoked, over-limit blocks new
  free selections without deleting existing grants).
- Concurrent allowance updates & validation rejections.
"""
import threading
import uuid

import pytest
from sqlalchemy import text

from app.db import SessionLocal
from app.services import free_allowances as fa_svc
from tests.conftest import (
    auth_header,
    captured_otp_code,
    ccavenue_checkout_and_verify,
    fresh_pincode,
    grant_test_role,
    make_postcode,
    register_master_group,
    register_phone,
)
from tests.test_admin import _admin, _user
from tests.test_owner_leads import seed_owner_listing

_n = {"i": 0}


def _phone():
    _n["i"] += 1
    return f"+916991{_n['i']:06d}"


def _register_role(c, account_type: str):
    phone = _phone()
    assert c.post("/auth/otp/request", json={"phone": phone}).status_code == 200
    r = c.post(
        "/auth/otp/verify",
        json={"phone": phone, "code": captured_otp_code(phone), "account_type": account_type},
    )
    assert r.status_code == 200, r.text
    tok = r.json()
    norm = "BROKER" if account_type == "DEALER" else account_type
    grant_test_role(c, tok["user_id"], norm)
    c.post("/users/me/role", json={"role": norm}, headers=auth_header(tok["access_token"]))
    return tok


def _fresh_area(session):
    pid = make_postcode(session, tag=f"FA{uuid.uuid4().hex[:6]}")
    name = session.execute(
        text("SELECT l.name FROM postcodes p JOIN localities l ON l.id=p.locality_id WHERE p.id=:p"),
        {"p": pid},
    ).scalar()
    gid = register_master_group(session, pid, name)
    return name, pid, gid


def _post_listing(c, h, pincode=None):
    _n["i"] += 1
    return c.post(
        "/owner/listings",
        headers=h,
        json={
            "latitude": 13.0827,
            "longitude": 80.2707,
            "title": f"FA Prop {_n['i']}",
            "transaction_type": "BUY",
            "property_type": "APARTMENT",
            "price_rupees": 5500000,
            "locality": f"FA Locality {_n['i']}",
            "city": "Chennai",
            "pincode": pincode or fresh_pincode(c),
        },
    )


def test_free_allowances_rbac_and_validation(client):
    c, session = client
    assert c.get("/admin/free-allowances").status_code == 401
    assert c.put("/admin/free-allowances", json={"buyer_free_credits": 5}).status_code == 401
    bh, _ = _user(c, "BUYER")
    assert c.get("/admin/free-allowances", headers=bh).status_code == 403
    assert c.put("/admin/free-allowances", headers=bh, json={"buyer_free_credits": 5}).status_code == 403
    rh, _ = _admin(c, session, "LISTING_REVIEWER")
    assert c.get("/admin/free-allowances", headers=rh).status_code == 403
    assert c.put("/admin/free-allowances", headers=rh, json={"buyer_free_credits": 5}).status_code == 403

    ah, _ = _admin(c, session)
    r0 = c.get("/admin/free-allowances", headers=ah)
    assert r0.status_code == 200
    by_role = {i["role"]: i for i in r0.json()["items"]}
    assert by_role["BUYER"]["allowance_limit"] == 3
    assert by_role["OWNER"]["allowance_limit"] == 2
    assert by_role["BROKER"]["allowance_limit"] == 1

    assert c.put("/admin/free-allowances", headers=ah, json={}).status_code == 422
    assert c.put("/admin/free-allowances", headers=ah, json={"buyer_free_credits": -1}).status_code == 422
    assert c.put("/admin/free-allowances", headers=ah, json={"owner_free_posts": 1001}).status_code == 422


def test_buyer_free_allowance_increase_decrease_and_reconciliation(client):
    c, session = client
    ah, _ = _admin(c, session)

    # Existing buyer consumes 2 of 3 free unlocks; also hold 10 paid credits untouched
    bh_existing, b_exist_id = _user(c, "BUYER")
    lids = [seed_owner_listing(session)[0] for _ in range(12)]
    for lid in lids[:2]:
        assert c.post(f"/buyer/listings/{lid}/contact", headers=bh_existing).status_code == 200
    session.execute(
        text("UPDATE contact_credit_accounts SET credit_balance=10 WHERE user_id=:u"),
        {"u": b_exist_id},
    )
    session.flush()

    # Increase Buyer free allowance: 3 -> 7
    up = c.put(
        "/admin/free-allowances",
        headers=ah,
        json={"buyer_free_credits": 7, "reason": "Promo boost"},
    )
    assert up.status_code == 200
    ent_exist = c.get("/buyer/contact-credits", headers=bh_existing).json()
    assert ent_exist["free_unlocks_total"] == 7
    assert ent_exist["free_unlocks_used"] == 2
    assert ent_exist["free_unlocks_remaining"] == 5  # +4 delta, NOT +7 duplicate!
    assert ent_exist["credit_balance"] == 10

    # New buyer immediately gets 7 free unlocks
    bh_new, _ = _user(c, "BUYER")
    ent_new = c.get("/buyer/contact-credits", headers=bh_new).json()
    assert ent_new["free_unlocks_total"] == 7 and ent_new["free_unlocks_remaining"] == 7
    for lid in lids[:6]:
        assert c.post(f"/buyer/listings/{lid}/contact", headers=bh_new).status_code == 200
    assert c.get("/buyer/contact-credits", headers=bh_new).json()["free_unlocks_remaining"] == 1

    # Decrease Buyer free allowance: 7 -> 5 (bh_new has already consumed 6 > 5!)
    down = c.put(
        "/admin/free-allowances",
        headers=ah,
        json={"buyer_free_credits": 5, "reason": "Normalize"},
    )
    assert down.status_code == 200
    ent_over = c.get("/buyer/contact-credits", headers=bh_new).json()
    assert ent_over["free_unlocks_total"] == 5
    assert ent_over["free_unlocks_used"] == 6  # preserved, never erased
    assert ent_over["free_unlocks_remaining"] == 0  # never negative
    # Next unlock blocked with 402 (consumed > new limit)
    blocked = c.post(f"/buyer/listings/{lids[6]}/contact", headers=bh_new)
    assert blocked.status_code == 402 and blocked.json()["detail"]["code"] == "BUYER_PLAN_REQUIRED"

    # Existing buyer who consumed 2 now has 5 - 2 = 3 remaining and credit_balance untouched
    ent_exist2 = c.get("/buyer/contact-credits", headers=bh_existing).json()
    assert ent_exist2["free_unlocks_remaining"] == 3 and ent_exist2["credit_balance"] == 10
    assert c.get("/buyer/plan", headers=bh_existing).json()["leads_remaining"] == 3

    audits = session.execute(
        text("SELECT COUNT(*) FROM audit_logs WHERE action='FREE_ALLOWANCE_UPDATED' AND entity='free_allowance:BUYER'")
    ).scalar()
    assert audits >= 2


def test_owner_free_allowance_increase_decrease_and_expired_paid(client):
    c, session = client
    ah, _ = _admin(c, session)

    # Register free owner (initial allowance = 2): post 2 properties -> 3rd blocked
    tok1 = _register_role(c, "OWNER")
    oh1 = auth_header(tok1["access_token"])
    assert _post_listing(c, oh1).status_code == 201
    assert _post_listing(c, oh1).status_code == 201
    assert _post_listing(c, oh1).status_code == 402

    # Increase Owner allowance: 2 -> 4 -> existing owner can post 2 more; new owner gets 4
    assert c.put("/admin/free-allowances", headers=ah, json={"owner_free_posts": 4}).status_code == 200
    assert _post_listing(c, oh1).status_code == 201
    me1 = c.get("/subscriptions/me", headers=oh1).json()["subscriptions"]["OWNER"]["usage"]
    assert me1 == {"listings_used": 3, "listing_limit": 4, "listings_remaining": 1}

    tok2 = _register_role(c, "OWNER")
    oh2 = auth_header(tok2["access_token"])
    assert c.get("/subscriptions/me", headers=oh2).json()["subscriptions"]["OWNER"]["usage"]["listing_limit"] == 4

    # Decrease Owner allowance: 4 -> 1 -> oh1 (already 3) cannot post more, existing listings kept
    assert c.put("/admin/free-allowances", headers=ah, json={"owner_free_posts": 1}).status_code == 200
    r_over = _post_listing(c, oh1)
    assert r_over.status_code == 402 and r_over.json()["detail"]["code"] == "OWNER_PLAN_LIMIT"
    assert c.get("/owner/listings", headers=oh1).json()["total"] == 3

    # Expired paid Owner becomes eligible for remaining free allowance (0 free used + 1 paid post)
    assert c.put("/admin/free-allowances", headers=ah, json={"owner_free_posts": 2}).status_code == 200
    tok3 = _register_role(c, "OWNER")
    oh3, uid3 = auth_header(tok3["access_token"]), tok3["user_id"]
    p = c.post(
        "/admin/plans",
        headers=ah,
        json={"code": f"FA_OW_{uuid.uuid4().hex[:6].upper()}", "role": "OWNER", "name": "Paid 1", "price_paise": 50000, "duration_days": 30, "listing_limit": 1},
    ).json()
    assert c.post(f"/admin/users/{uid3}/subscription", headers=ah, json={"plan_code": p["code"], "reason": "test"}).status_code == 200
    assert _post_listing(c, oh3).status_code == 201  # paid listing
    assert _post_listing(c, oh3).status_code == 402  # paid limit exhausted
    session.execute(text("UPDATE subscriptions SET end_date = NOW() - INTERVAL 1 DAY WHERE user_id=:u"), {"u": uid3})
    session.flush()
    # Paid plan expired -> now eligible for 2 free posts (paid listing was NOT counted as free!)
    assert _post_listing(c, oh3).status_code == 201
    assert _post_listing(c, oh3).status_code == 201
    assert _post_listing(c, oh3).status_code == 402


def test_dealer_free_pin_allowance_increase_decrease_and_paid_protection(client, monkeypatch):
    c, session = client
    ah, _ = _admin(c, session)
    a1, pc1, g1 = _fresh_area(session)
    a2, pc2, g2 = _fresh_area(session)
    a3, pc3, g3 = _fresh_area(session)
    a4, pc4, g4 = _fresh_area(session)

    tok = _register_role(c, "DEALER")
    dh, duid = auth_header(tok["access_token"]), tok["user_id"]

    # Initial BROKER free allowance = 1
    t1 = c.post("/broker/trial", headers=dh, json={"group_id": g1})
    assert t1.status_code == 200 and t1.json()["free_slots_total"] == 1 and t1.json()["free_slots_remaining"] == 0
    assert c.post("/broker/trial", headers=dh, json={"group_id": g2}).status_code == 409

    # Dealer buys a paid PIN (g4) via CCAvenue -> must NEVER be revoked by free-allowance changes
    assert c.post("/subscriptions/bypass/dealer-pins", headers=dh, json={"group_ids": [g4], "duration_days": 30}).status_code == 410
    _, buy = ccavenue_checkout_and_verify(
        c, dh, {"kind": "agent", "code": "RESTAMP_AGENT_PIN", "duration_days": 30, "group_ids": [g4]}, monkeypatch
    )
    assert buy["activated"] is True

    # Admin increases BROKER free allowance: 1 -> 3 -> existing dealer can pick g2 & g3
    assert c.put("/admin/free-allowances", headers=ah, json={"dealer_free_pin_slots": 3}).status_code == 200
    t2 = c.post("/broker/trial", headers=dh, json={"group_id": g2})
    assert t2.status_code == 200 and t2.json()["free_slots_used"] == 2 and t2.json()["free_slots_remaining"] == 1

    # New dealer gets 3 free slots immediately
    tok_new = _register_role(c, "DEALER")
    dh_new = auth_header(tok_new["access_token"])
    assert c.get("/broker/plan", headers=dh_new).json()["free_slots_total"] == 3

    # Decrease BROKER free allowance: 3 -> 1 -> dh (already used 2) blocked on g3, keeps g1/g2 AND paid g4!
    assert c.put("/admin/free-allowances", headers=ah, json={"dealer_free_pin_slots": 1}).status_code == 200
    assert c.post("/broker/trial", headers=dh, json={"group_id": g3}).status_code == 409
    paid_count = session.execute(
        text("SELECT COUNT(*) FROM dealer_pin_subscriptions WHERE user_id=:u AND revoked_at IS NULL"),
        {"u": duid},
    ).scalar()
    assert paid_count == 1
    free_grants = session.execute(
        text("SELECT COUNT(*) FROM dealer_free_pin_grants WHERE user_id=:u AND revoked_at IS NULL"),
        {"u": duid},
    ).scalar()
    assert free_grants == 2


def test_concurrent_allowance_updates_clean():
    """Verify two concurrent update_allowances calls serialize cleanly without deadlock."""
    import os
    if os.environ.get("RESTAMP_TEST_REQUIRE_DISPOSABLE") != "1":
        pytest.skip("runs only against disposable DB")

    from app.models import AdminAccount, User
    with SessionLocal() as s:
        admin_user = s.query(User).join(AdminAccount, AdminAccount.user_id == User.id).first()
        if admin_user is None:
            pytest.skip("no seeded admin account")
        aid = int(admin_user.id)
        orig = {i["role"]: i["allowance_limit"] for i in fa_svc.list_allowances(s)["items"]}

    barrier = threading.Barrier(2, timeout=15)
    errors = []

    def worker(val):
        with SessionLocal() as s:
            try:
                barrier.wait()
                fa_svc.update_allowances(s, aid, {"BUYER": val, "OWNER": val})
                s.commit()
            except Exception as exc:
                s.rollback()
                errors.append(exc)

    try:
        threads = [threading.Thread(target=worker, args=(v,)) for v in (6, 8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(20)
        assert not errors, errors
    finally:
        with SessionLocal() as s:
            fa_svc.update_allowances(s, aid, orig, reason="restore test defaults")
            s.commit()
