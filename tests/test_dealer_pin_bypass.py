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
from tests.conftest import ccavenue_checkout_and_verify, enable_ccavenue
from tests.test_location_master import _by_pin, _link, _user, master  # noqa: F401
from tests.conftest import grant_test_role

URL = "/subscriptions/bypass/dealer-pins"


def _dealer(c):
    h, uid = _user(c)
    grant_test_role(c, uid, "BROKER")
    assert c.post("/users/me/role", json={"role": "BROKER"}, headers=h).status_code == 200
    return h, uid


def _price(c, days):
    items = c.get("/broker/pricing").json()["items"]
    return next(int(i["price_per_pin_paise"]) for i in items if int(i["duration_days"]) == days)


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def test_single_and_multi_pin_purchase_30_and_60_days(master, monkeypatch):
    c, session, _ = master
    pins = _by_pin(c)
    _link(session, "600008", "600009", "600020")
    h, uid = _dealer(c)

    # Retired bypass permanently returns 410 Gone
    assert c.post(URL, json={"group_ids": [pins["600008"]["id"]], "duration_days": 30,
                             "idempotency_key": "k1", "amount_paise": 1}, headers=h).status_code == 410

    # 1 PIN, 30 days through CCAvenue; client-sent amount is ignored
    co, b = ccavenue_checkout_and_verify(
        c, h, {"kind": "agent", "code": "RESTAMP_AGENT_PIN", "duration_days": 30,
               "group_ids": [pins["600008"]["id"]]}, monkeypatch
    )
    p30 = _price(c, 30)
    assert b["activated"] is True and co["amount_paise"] == p30 and b["total_price_paise"] == p30
    assert b["pin_count"] == 1 and b["unit_price_paise"] == p30

    # 2 PINs, 60 days -> 2 x 60-day price, independent expiry
    co2, b2 = ccavenue_checkout_and_verify(
        c, h, {"kind": "agent", "code": "RESTAMP_AGENT_PIN", "duration_days": 60,
               "group_ids": [pins["600009"]["id"], pins["600020"]["id"]]}, monkeypatch
    )
    assert co2["amount_paise"] == 2 * _price(c, 60) and b2["pin_count"] == 2

    # Purchased locations list all three with their own expiry
    loc = c.get("/broker/purchased-locations", headers=h).json()
    assert loc["active_count"] == 3
    by_pin_loc = {item["pincode"]: item for item in loc["active"]}
    expires30 = datetime.fromisoformat(by_pin_loc["600008"]["expires_at"].replace("Z", "+00:00")).replace(tzinfo=None)
    assert abs((expires30 - _now()) - timedelta(days=30)) < timedelta(minutes=2)
    expires60 = datetime.fromisoformat(by_pin_loc["600009"]["expires_at"].replace("Z", "+00:00")).replace(tzinfo=None)
    assert abs((expires60 - _now()) - timedelta(days=60)) < timedelta(minutes=2)
    text_dump = str(loc)
    for pin in ("600008", "600009", "600020"):
        assert pin in text_dump
    # Coverage granted, payment is CCAVENUE SUCCESS
    assert session.execute(text("SELECT COUNT(*) FROM broker_postcode_access_current WHERE broker_user_id=:u"),
                           {"u": uid}).scalar() == 3
    rows = session.execute(text("SELECT provider, status FROM payments WHERE user_id=:u"), {"u": uid}).fetchall()
    assert rows and all(tuple(r) == ("CCAVENUE", "SUCCESS") for r in rows)
    # Availability flags show ACTIVE for the bought PIN group
    bought = pins["600008"]["id"]
    avail = {i["id"]: i for i in c.get("/locations/agent-groups", params={"include_status": "true"},
                                       headers=h).json()["items"]}
    assert avail[bought]["subscription_status"] == "ACTIVE" and avail[bought]["selectable"] is False


def test_idempotency_and_duplicate_prevention(master, monkeypatch):
    from app.services import cca_avenue as cca_svc

    c, session, _ = master
    pins = _by_pin(c)
    _link(session, "600008")
    h, uid = _dealer(c)
    enable_ccavenue(monkeypatch)
    co = c.post("/payments/cca-avenue/checkout", json={"kind": "agent", "code": "RESTAMP_AGENT_PIN", "duration_days": 30,
                                                       "group_ids": [pins["600008"]["id"]]}, headers=h).json()

    async def _s2s(oid: str):
        return {"order_status": "Success", "reference_no": "CCA_DUP_1", "order_amt": f"{co['amount_paise'] / 100:.2f}",
                "order_currncy": "INR", "order_no": oid}

    monkeypatch.setattr(cca_svc, "fetch_order_status", _s2s)
    enc = cca_svc.encrypt(f"order_id={co['order_id']}&tracking_id=CCA_DUP_1&order_status=Success", settings.CCAVENUE_WORKING_KEY)
    first = c.post("/payments/cca-avenue/verify", json={"enc_resp": enc}, headers=h)
    again = c.post("/payments/cca-avenue/verify", json={"enc_resp": enc}, headers=h)
    assert first.status_code == again.status_code == 200
    assert first.json()["activated"] is True and again.json()["activated"] is False
    # A new checkout cannot create a second active subscription for the PIN
    other = c.post("/payments/cca-avenue/checkout", json={"kind": "agent", "code": "RESTAMP_AGENT_PIN", "duration_days": 30,
                                                          "group_ids": [pins["600008"]["id"]]}, headers=h)
    assert other.status_code == 409
    assert session.execute(text("SELECT COUNT(*) FROM dealer_pin_subscriptions WHERE user_id=:u"),
                           {"u": uid}).scalar() == 1


def test_invalid_groups_duration_and_roles_are_refused(master, monkeypatch):
    c, session, _ = master
    pins = _by_pin(c)
    _link(session, "600008")
    h, uid = _dealer(c)
    enable_ccavenue(monkeypatch)
    assert c.post("/payments/cca-avenue/checkout", json={"kind": "agent", "code": "RESTAMP_AGENT_PIN", "group_ids": [987654321], "duration_days": 30}, headers=h).status_code == 422
    assert c.post("/payments/cca-avenue/checkout", json={"kind": "agent", "code": "RESTAMP_AGENT_PIN", "group_ids": [], "duration_days": 30}, headers=h).status_code == 422
    assert c.post("/payments/cca-avenue/checkout", json={"kind": "agent", "code": "RESTAMP_AGENT_PIN", "group_ids": [pins["600008"]["id"]], "duration_days": 45}, headers=h).status_code == 422
    assert c.post("/payments/cca-avenue/checkout", json={"kind": "agent", "code": "RESTAMP_AGENT_PIN", "group_ids": [pins["600008"]["id"]], "duration_days": 30}).status_code == 401
    assert c.post(URL, json={"group_ids": [pins["600008"]["id"]], "duration_days": 30}, headers=h).status_code == 410


def test_bypass_disabled_keeps_gateway_flow(master, monkeypatch):
    c, session, _ = master
    pins = _by_pin(c)
    _link(session, "600008")
    h, _uid = _dealer(c)
    enable_ccavenue(monkeypatch)
    assert c.post(URL, json={"group_ids": [pins["600008"]["id"]], "duration_days": 30}, headers=h).status_code == 410
    assert c.get("/payments/config", headers=h).json()["bypass_enabled"] is False
    co = c.post("/payments/cca-avenue/checkout", json={"kind": "agent", "code": "RESTAMP_AGENT_PIN", "duration_days": 30,
                                                       "group_ids": [pins["600008"]["id"]]}, headers=h)
    assert co.status_code == 200, co.text


def test_area_purchase_is_deprecated_410(master):
    c, session, _ = master
    pins = _by_pin(c)
    _link(session, "600008")
    h, _uid = _dealer(c)
    assert c.post(URL, json={"area_ids": [1], "duration_days": 30}, headers=h).status_code == 410
    assert c.post(URL, json={"area_ids": [1], "group_ids": [pins["600008"]["id"]], "duration_days": 30}, headers=h).status_code == 410


def test_bypass_never_available_in_production(master, monkeypatch):
    c, session, _ = master
    pins = _by_pin(c)
    _link(session, "600008")
    h, _uid = _dealer(c)
    monkeypatch.setattr(settings, "ENV", "production")
    assert c.post(URL, json={"group_ids": [pins["600008"]["id"]], "duration_days": 30}, headers=h).status_code == 410
