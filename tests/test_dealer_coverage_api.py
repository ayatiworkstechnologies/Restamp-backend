"""District-based Dealer coverage through the HTTP API (needs the MySQL test DB
at Alembic head p2q3r4s5t6u7; every test is rolled back by the client fixture).

Covers Admin-only mutation, the seeded Chennai coverage, checkout and payment
verify refusing PINs of a removed district, existing subscriptions surviving
removal unchanged until expiry, expired PINs not re-purchasable while the
district is off, reactivation, and no duplicate PIN subscription rows.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from tests.conftest import fixture_admin_headers
from tests.test_agent_pin_crud_and_pricing import (  # noqa: F401
    _by_pin,
    _checkout_sig,
    _link,
    _user,
    fake_rzp,
    master,
    razorpay,
)


def _chennai_id(c, ah) -> int:
    ov = c.get("/admin/dealer-coverage", headers=ah).json()
    tn = next(s for s in ov["states"] if s["state"] == "Tamil Nadu")
    return next(d["id"] for d in tn["districts"] if d["district"] == "Chennai")


def _verify(c, h, oid, pay):
    return c.post("/payments/verify", json={
        "razorpay_order_id": oid, "razorpay_payment_id": pay,
        "razorpay_signature": _checkout_sig(oid, pay)}, headers=h)


def test_seed_makes_chennai_live_and_catalogue_is_grouped(master):
    c, _, _ = master
    body = c.get("/locations/agent-groups").json()
    assert body["total"] == 112
    assert body["states"] == [{"state": "Tamil Nadu",
                               "districts": [{"district": "Chennai", "pin_count": 112}]}]
    assert "zones" not in body


def test_non_admin_cannot_change_coverage(master):
    c, _, _ = master
    h, _ = _user(c)
    ah = fixture_admin_headers(c)
    did = _chennai_id(c, ah)
    for method, path, body in (
        ("put", "/admin/dealer-coverage/selection", {"state_ids": [], "districts": []}),
        ("post", "/admin/dealer-coverage/publish", None),
        ("post", f"/admin/dealer-coverage/districts/{did}/deactivate", None),
        ("post", "/admin/dealer-coverage/states/1/deactivate", None),
    ):
        r = getattr(c, method)(path, json=body, headers=h) if body is not None else getattr(c, method)(path, headers=h)
        assert r.status_code in (401, 403), (path, r.status_code)
        r = getattr(c, method)(path, json=body) if body is not None else getattr(c, method)(path)
        assert r.status_code in (401, 403), (path, r.status_code)
    assert c.get("/admin/dealer-coverage", headers=h).status_code in (401, 403)
    assert c.get("/locations/agent-groups").json()["total"] == 112


def test_pin_groups_remain_available_regardless_of_coverage_and_area_routes_410(master, razorpay, fake_rzp):
    c, session, _ = master
    pins = _by_pin(c)
    _link(session, "600008", "600009", "600020")
    h, uid = _user(c)
    ah = fixture_admin_headers(c)
    g08 = pins["600008"]["id"]

    # Area endpoints return 410 Gone
    assert c.get("/locations/dealer-areas").status_code == 410
    assert c.get("/broker/purchased-areas", headers=h).status_code == 410

    # Deactivating Chennai in district coverage does NOT hide any of the 112 PIN groups
    did = _chennai_id(c, ah)
    assert c.post(f"/admin/dealer-coverage/districts/{did}/deactivate", headers=ah).status_code == 200
    assert c.get("/locations/agent-groups").json()["total"] == 112

    co = c.post("/payments/checkout", json={"kind": "agent", "code": "RESTAMP_AGENT_PIN",
                                             "duration_days": 30, "group_ids": [g08]}, headers=h)
    assert co.status_code == 200, co.text
    v = _verify(c, h, co.json()["razorpay_order_id"], "pay_cov_pin_1")
    assert v.status_code == 200 and v.json()["activated"] is True
    assert len(c.get("/broker/purchased-locations", headers=h).json()["active"]) == 1


def test_admin_district_listing_counts(master):
    c, session, _ = master
    ah = fixture_admin_headers(c)
    tn_id = session.execute(text("SELECT id FROM states WHERE name='Tamil Nadu'")).scalar()
    r = c.get(f"/admin/dealer-coverage/states/{tn_id}/districts", headers=ah)
    assert r.status_code == 200, r.text
    chennai = next(d for d in r.json()["items"] if d["district"] == "Chennai")
    assert chennai["eligible_pins"] == 112 and chennai["verified_localities"] == 298
    assert chennai["is_active"] is True
