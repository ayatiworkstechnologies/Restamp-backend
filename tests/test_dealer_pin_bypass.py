"""Dealer per-PIN plan purchase through the TEMPORARY payment bypass.

POST /subscriptions/bypass/dealer-pins activates Dealer PIN subscriptions
without Razorpay while config.payment_bypass_enabled() (never in production):
server pricing, BROKER role, strict PIN groups, 409 for already-active PINs,
idempotency, and no change to the real gateway flow when the bypass is off.
Disposable test DB only (each test rolls back).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from app.config import settings
from tests.test_location_master import _by_pin, _link, _user, master  # noqa: F401
from tests.test_payments import fake_rzp, razorpay  # noqa: F401

URL = "/subscriptions/bypass/dealer-pins"


def _dealer(c):
    h, uid = _user(c)
    assert c.post("/users/me/role", json={"role": "BROKER"}, headers=h).status_code == 200
    return h, uid


def _price(c, days):
    items = c.get("/broker/pricing").json()["items"]
    return next(int(i["price_per_pin_paise"]) for i in items if int(i["duration_days"]) == days)


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def test_single_and_multi_pin_purchase_30_and_60_days(master):
    c, session, _ = master
    pins = _by_pin(c)
    _link(session, "600008", "600009", "600020")
    h, uid = _dealer(c)

    # 1 PIN, 30 days; client-sent amount is ignored (not even in the schema)
    r = c.post(URL, json={"group_ids": [pins["600008"]["id"]], "duration_days": 30,
                          "idempotency_key": "k1", "amount_paise": 1}, headers=h)
    assert r.status_code == 200, r.text
    b = r.json()
    p30 = _price(c, 30)
    assert b["bypass"] is True and b["already_active"] is False
    assert b["amount_paise"] == p30 and b["purchase"]["total_price_paise"] == p30
    assert b["purchase"]["pin_count"] == 1 and b["purchase"]["pincodes"] == ["600008"]
    expires = datetime.fromisoformat(b["purchase"]["expires_at"])
    assert abs((expires - _now()) - timedelta(days=30)) < timedelta(minutes=2)

    # 2 PINs, 60 days -> 2 x 60-day price, independent expiry
    r = c.post(URL, json={"group_ids": [pins["600009"]["id"], pins["600020"]["id"]],
                          "duration_days": 60, "idempotency_key": "k2"}, headers=h)
    assert r.status_code == 200, r.text
    b2 = r.json()
    assert b2["amount_paise"] == 2 * _price(c, 60) and b2["purchase"]["pin_count"] == 2
    expires60 = datetime.fromisoformat(b2["purchase"]["expires_at"])
    assert abs((expires60 - _now()) - timedelta(days=60)) < timedelta(minutes=2)

    # Purchased locations list all three with their own expiry
    loc = c.get("/broker/purchased-locations", headers=h).json()
    assert loc["active_count"] == 3
    text_dump = str(loc)
    for pin in ("600008", "600009", "600020"):
        assert pin in text_dump
    # Coverage granted, payment is BYPASS / never SUCCESS
    assert session.execute(text("SELECT COUNT(*) FROM broker_postcode_access_current WHERE broker_user_id=:u"),
                           {"u": uid}).scalar() == 3
    rows = session.execute(text("SELECT provider, status FROM payments WHERE user_id=:u"), {"u": uid}).fetchall()
    assert rows and all(tuple(r) == ("BYPASS", "INITIATED") for r in rows)
    # Availability flags show ACTIVE for the bought PIN group
    bought = b["purchase"]["group_ids"][0]
    avail = {i["id"]: i for i in c.get("/locations/agent-groups", params={"include_status": "true"},
                                       headers=h).json()["items"]}
    assert avail[bought]["subscription_status"] == "ACTIVE" and avail[bought]["selectable"] is False


def test_idempotency_and_duplicate_prevention(master):
    c, session, _ = master
    pins = _by_pin(c)
    _link(session, "600008")
    h, uid = _dealer(c)
    body = {"group_ids": [pins["600008"]["id"]], "duration_days": 30, "idempotency_key": "same"}
    first = c.post(URL, json=body, headers=h)
    again = c.post(URL, json=body, headers=h)
    assert first.status_code == again.status_code == 200
    assert again.json()["already_active"] is True
    assert again.json()["purchase"]["subscription_id"] == first.json()["purchase"]["subscription_id"]
    # A different key cannot create a second active subscription for the PIN
    other = c.post(URL, json={**body, "idempotency_key": "other"}, headers=h)
    assert other.status_code == 409
    assert session.execute(text("SELECT COUNT(*) FROM dealer_pin_subscriptions WHERE user_id=:u"),
                           {"u": uid}).scalar() == 1
    assert session.execute(text("SELECT COUNT(*) FROM payments WHERE user_id=:u"), {"u": uid}).scalar() == 1


def test_invalid_groups_duration_and_roles_are_refused(master):
    c, session, _ = master
    pins = _by_pin(c)
    _link(session, "600008")
    h, uid = _dealer(c)
    assert c.post(URL, json={"group_ids": [987654321], "duration_days": 30}, headers=h).status_code == 422
    assert c.post(URL, json={"group_ids": [], "duration_days": 30}, headers=h).status_code == 422
    assert c.post(URL, json={"group_ids": [pins["600008"]["id"]], "duration_days": 45}, headers=h).status_code == 422
    assert c.post(URL, json={"group_ids": [pins["600008"]["id"]], "duration_days": 30}).status_code == 401

    for role in ("BUYER", "OWNER"):
        oh, _ = _user(c)
        assert c.post("/users/me/role", json={"role": role}, headers=oh).status_code == 200
        r = c.post(URL, json={"group_ids": [pins["600008"]["id"]], "duration_days": 30}, headers=oh)
        assert r.status_code == 403 and r.json()["detail"] == "BROKER role required"


def test_bypass_disabled_keeps_gateway_flow(master, razorpay, fake_rzp, monkeypatch):
    c, session, _ = master
    pins = _by_pin(c)
    _link(session, "600008")
    h, _uid = _dealer(c)
    monkeypatch.setenv("RESTAMP_PAYMENT_BYPASS", "0")
    r = c.post(URL, json={"group_ids": [pins["600008"]["id"]], "duration_days": 30}, headers=h)
    assert r.status_code == 403
    assert c.get("/payments/config", headers=h).json()["bypass_enabled"] is False
    # The real checkout still works (gateway configured by the razorpay fixture)
    co = c.post("/payments/checkout", json={"kind": "agent", "code": "RESTAMP_AGENT_PIN", "duration_days": 30,
                                            "group_ids": [pins["600008"]["id"]]}, headers=h)
    assert co.status_code == 200, co.text
    monkeypatch.delenv("RESTAMP_PAYMENT_BYPASS")
    assert c.get("/payments/config", headers=h).json()["bypass_enabled"] is True


def test_area_purchase_is_deprecated_410(master):
    c, session, _ = master
    pins = _by_pin(c)
    _link(session, "600008")
    h, _uid = _dealer(c)
    # area_ids alone and mixed area_ids + group_ids both return 410 Gone
    assert c.post(URL, json={"area_ids": [1], "duration_days": 30}, headers=h).status_code == 410
    assert c.post(URL, json={"area_ids": [1], "group_ids": [pins["600008"]["id"]], "duration_days": 30}, headers=h).status_code == 410


def test_bypass_never_available_in_production(master, monkeypatch):
    c, session, _ = master
    pins = _by_pin(c)
    _link(session, "600008")
    h, _uid = _dealer(c)
    monkeypatch.setattr(settings, "ENV", "production")
    r = c.post(URL, json={"group_ids": [pins["600008"]["id"]], "duration_days": 30}, headers=h)
    assert r.status_code == 403
