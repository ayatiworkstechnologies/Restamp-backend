"""PIN-group Dealer subscriptions through the HTTP API (area endpoints deprecated 410).

Needs the MySQL test DB at Alembic head; every test is rolled back.
Covers:
- 112 PIN-code groups from /locations/agent-groups
- 410 Gone on deprecated /locations/dealer-areas, /broker/purchased-areas, and area_ids
- Multi-PIN pricing (Rs 200 / Rs 300 per PIN group, server computed)
- Checkout, signature-verified activation, duplicate prevention, expiry, renewal, and authorization
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from tests.test_agent_pin_crud_and_pricing import (  # noqa: F401
    _by_pin,
    _checkout_sig,
    _link,
    _seed_listing,
    _user,
    fake_rzp,
    master,
    razorpay,
)


def _groups(c, **params):
    r = c.get("/locations/agent-groups", params=params)
    assert r.status_code == 200, r.text
    return r.json()


def _group_ids(c, n):
    return [i["id"] for i in _groups(c)["items"][:n]]


def _checkout(c, h, ids, days=30, **extra):
    return c.post(
        "/payments/checkout",
        json={"kind": "agent", "code": "RESTAMP_AGENT_PIN", "duration_days": days, "group_ids": ids, **extra},
        headers=h,
    )


def _verify(c, h, oid, pay):
    return c.post(
        "/payments/verify",
        json={
            "razorpay_order_id": oid,
            "razorpay_payment_id": pay,
            "razorpay_signature": _checkout_sig(oid, pay),
        },
        headers=h,
    )


def test_catalogue_is_112_pin_groups_and_area_endpoint_returns_410(master):
    c, _, _ = master
    assert c.get("/locations/dealer-areas").status_code == 410
    assert c.get("/broker/purchased-areas").status_code in (401, 410)
    body = _groups(c)
    assert body["total"] == 112
    assert len(body["items"]) == 112


@pytest.mark.parametrize("n,days,total", [(1, 30, 20000), (2, 30, 40000), (3, 60, 90000), (5, 30, 100000),
                                          (10, 60, 300000)])
def test_multi_pin_pricing_is_server_side(master, razorpay, fake_rzp, n, days, total):
    c, _, _ = master
    h, _uid = _user(c)
    ids = _group_ids(c, n)
    co = _checkout(c, h, ids, days, amount_paise=1, total_price_paise=1)
    assert co.status_code == 200, co.text
    body = co.json()
    assert body["amount_paise"] == total and body["plan"]["pin_count"] == n
    assert body["plan"]["unit_price_paise"] == (20000 if days == 30 else 30000)
    assert fake_rzp.orders[body["razorpay_order_id"]]["amount"] == total


def test_verify_activates_pin_groups_once_and_grants_access(master, razorpay, fake_rzp):
    c, session, _ = master
    h, _uid = _user(c)
    pins = _by_pin(c)
    _link(session, "600008", "600009", "600020")
    g08 = pins["600008"]["id"]
    g09 = pins["600009"]["id"]
    pc_id = session.execute(text("SELECT id FROM postcodes WHERE pincode='600008'")).scalar()
    listing_id = _seed_listing(session, pc_id, "Royapettah Flat")

    co = _checkout(c, h, [g08, g09], 30)
    assert co.status_code == 200, co.text
    oid = co.json()["razorpay_order_id"]
    v = _verify(c, h, oid, "pay_pin_ok_1")
    assert v.status_code == 200 and v.json()["activated"] is True

    purchased = c.get("/broker/purchased-locations", headers=h).json()
    assert purchased["active_count"] == 2
    assert {i["group_id"] for i in purchased["active"]} == {g08, g09}
    # Duplicate active purchase rejected with 409
    assert _checkout(c, h, [g08], 30).status_code == 409
    r_listings = c.get("/broker/listings", headers=h)
    assert r_listings.status_code == 200
    assert any(item.get("listing_id", item.get("id")) == listing_id for item in r_listings.json()["items"])


def test_area_ids_rejected_with_410_across_purchase_endpoints(master, razorpay):
    c, _, _ = master
    h, _ = _user(c)
    assert c.post(
        "/payments/checkout",
        json={"kind": "agent", "code": "RESTAMP_AGENT_PIN", "duration_days": 30, "area_ids": [1]},
        headers=h,
    ).status_code == 410
    assert c.post("/broker/trial", json={"area_id": 1}, headers=h).status_code == 410


def test_expiry_and_renewal_keep_pin_history(master, razorpay, fake_rzp):
    c, session, _ = master
    h, uid = _user(c)
    gid = _group_ids(c, 1)[0]

    co = _checkout(c, h, [gid], 30)
    assert co.status_code == 200
    assert _verify(c, h, co.json()["razorpay_order_id"], "pay_pin_exp_1").json()["activated"] is True

    past = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0) - timedelta(days=1)
    session.execute(
        text("UPDATE dealer_pin_subscriptions SET expires_at=:e WHERE user_id=:u AND group_id=:g"),
        {"e": past, "u": uid, "g": gid},
    )
    session.flush()

    hist = c.get("/broker/purchased-locations", headers=h).json()
    assert hist["active_count"] == 0 and hist["expired_count"] == 1

    # Can renew expired PIN group
    co2 = _checkout(c, h, [gid], 60)
    assert co2.status_code == 200
    assert _verify(c, h, co2.json()["razorpay_order_id"], "pay_pin_exp_2").json()["activated"] is True
    hist2 = c.get("/broker/purchased-locations", headers=h).json()
    assert hist2["active_count"] == 1 and hist2["expired_count"] == 1
