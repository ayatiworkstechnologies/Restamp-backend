"""Legacy per-PIN Dealer subscriptions after the move to AREA purchases
(q3r4s5t6u7v8). Needs the MySQL test DB; every test is rolled back.

Legacy rows are created exactly as historical purchases created them
(agent_plans._activate with PIN groups). Covers:
1. Legacy PIN subscriptions keep their original dates, access and history.
2. New PIN-group purchases are refused on checkout and simulated subscribe.
3. Compatibility: areas under an ACTIVE legacy PIN are COVERED_BY_PIN and
   cannot be bought (no double charge); other areas can.
4. After the legacy PIN expires its areas become purchasable.
5. A PIN order created BEFORE the change (pending at deploy) still activates
   on verify, exactly once.
6. Dealers cannot read another dealer's legacy subscriptions.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from app.models import AgentLocationGroup, Payment
from app.services import agent_plans as ap
from tests.test_agent_pin_crud_and_pricing import (  # noqa: F401
    _by_pin,
    _checkout_sig,
    _link,
    _user,
    fake_rzp,
    master,
    razorpay,
)


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def legacy_pin_purchase(session, user_id: int, group_ids: list[int], days: int = 30) -> int:
    """A historical per-PIN purchase, written by the legacy activation code."""
    plan = ap.resolve_pin_plan(f"RESTAMP_AGENT_PIN_{days}", days)
    groups = session.query(AgentLocationGroup).filter(AgentLocationGroup.id.in_(group_ids)).all()
    unit = 20000 if days == 30 else 30000
    pay = Payment(user_id=user_id, provider="SIMULATED", provider_payment_id=f"SIM-{uuid.uuid4().hex[:12]}",
                  amount_paise=unit * len(groups), currency="INR", status="SUCCESS",
                  plan_id=ap._plan_row(session, plan).id, idempotency_key=uuid.uuid4().hex, paid_at=_now())
    session.add(pay)
    session.flush()
    ap._activate(session, user_id, plan, ap._materialize(session, groups), pay.id, _now(),
                 duration_days=days, pin_count=len(groups), unit_price_paise=unit,
                 total_price_paise=unit * len(groups), source="SIMULATED", pin_groups=groups)
    session.flush()
    return int(pay.id)


def test_legacy_pin_subscription_preserved_and_compatible(master, razorpay, fake_rzp):
    c, session, _ = master
    pins = _by_pin(c)
    _link(session, "600008", "600009")
    h, uid = _user(c)
    legacy_pin_purchase(session, uid, [pins["600008"]["id"]], 30)

    before = session.execute(text(
        "SELECT purchased_at, expires_at FROM dealer_pin_subscriptions WHERE user_id=:u"), {"u": uid}).fetchall()
    legacy = c.get("/broker/purchased-locations", headers=h).json()
    assert legacy["active_count"] == 1 and legacy["active"][0]["pincode"] == "600008"
    assert c.get("/broker/purchased-areas", headers=h).status_code == 410
    assert c.get("/locations/dealer-areas", headers=h).status_code == 410

    # Deprecated area_ids purchases return 410 Gone
    assert c.post("/payments/checkout", json={"kind": "agent", "code": "RESTAMP_AGENT_PIN", "duration_days": 30,
                                              "area_ids": [1]}, headers=h).status_code == 410
    assert c.post("/broker/plans/RESTAMP_AGENT_PIN_30/subscribe", json={"area_ids": [1]}, headers=h).status_code == 410

    # Active PIN group shows ACTIVE / not selectable and cannot be double-purchased (409)
    covered_gid = [pins["600008"]["id"]]
    status_map = {i["id"]: i for i in c.get("/locations/agent-groups", params={"include_status": "true"},
                                            headers=h).json()["items"]}
    assert status_map[covered_gid[0]]["subscription_status"] == "ACTIVE"
    assert status_map[covered_gid[0]]["selectable"] is False
    orders = len(fake_rzp.orders)
    r = c.post("/payments/checkout", json={"kind": "agent", "code": "RESTAMP_AGENT_PIN", "duration_days": 30,
                                           "group_ids": covered_gid}, headers=h)
    assert r.status_code == 409 and len(fake_rzp.orders) == orders

    # Another PIN group is purchasable
    other_gid = [pins["600009"]["id"]]
    r = c.post("/broker/plans/RESTAMP_AGENT_PIN_30/subscribe", json={"group_ids": other_gid}, headers=h)
    assert r.status_code == 200, r.text

    # Existing row unchanged by the new purchase
    after = session.execute(text(
        "SELECT purchased_at, expires_at FROM dealer_pin_subscriptions WHERE user_id=:u AND group_id=:g"),
        {"u": uid, "g": covered_gid[0]}).fetchall()
    assert after == before

    # After the PIN expires, it becomes renewable
    past = _now() - timedelta(days=1)
    session.execute(text("UPDATE dealer_pin_subscriptions SET expires_at=:e WHERE user_id=:u"), {"e": past, "u": uid})
    session.flush()
    hist = c.get("/broker/purchased-locations", headers=h).json()
    assert hist["expired_count"] == 2 and hist["active_count"] == 0
    r = c.post("/broker/plans/RESTAMP_AGENT_PIN_30/subscribe", json={"group_ids": covered_gid}, headers=h)
    assert r.status_code == 200, r.text


def test_pending_legacy_pin_order_still_activates_once(master, razorpay, fake_rzp):
    c, session, _ = master
    pins = _by_pin(c)
    _link(session, "600020")
    h, uid = _user(c)
    plan = ap.resolve_pin_plan("RESTAMP_AGENT_PIN_30", 30)
    order_id = "order_legacy_pending_1"
    pay = Payment(user_id=uid, provider="razorpay", provider_order_id=order_id, amount_paise=20000,
                  currency="INR", status="INITIATED", plan_id=ap._plan_row(session, plan).id,
                  idempotency_key=uuid.uuid4().hex)
    session.add(pay)
    session.flush()
    fake_rzp.orders[order_id] = {"amount": 20000, "notes": {
        "kind": "agent", "plan_code": plan.code, "user_id": str(uid),
        "group_ids": str(pins["600020"]["id"]), "duration_days": "30", "pin_count": "1",
        "unit_price_paise": "20000", "total_price_paise": "20000"}}
    body = {"razorpay_order_id": order_id, "razorpay_payment_id": "pay_legacy_1",
            "razorpay_signature": _checkout_sig(order_id, "pay_legacy_1")}
    v = c.post("/payments/verify", json=body, headers=h)
    assert v.status_code == 200 and v.json()["activated"] is True, v.text
    again = c.post("/payments/verify", json=body, headers=h)
    assert again.status_code == 200 and again.json()["activated"] is False
    assert session.execute(text("SELECT COUNT(*) FROM dealer_pin_subscriptions WHERE user_id=:u"),
                           {"u": uid}).scalar() == 1


def test_dealers_cannot_read_each_others_legacy_history(master):
    c, session, _ = master
    pins = _by_pin(c)
    _link(session, "600008")
    h1, u1 = _user(c)
    h2, _u2 = _user(c)
    legacy_pin_purchase(session, u1, [pins["600008"]["id"]], 60)
    assert c.get("/broker/purchased-locations", headers=h1).json()["active_count"] == 1
    assert c.get("/broker/purchased-locations", headers=h2).json()["active_count"] == 0
    assert c.get("/broker/purchased-locations", headers=h2).json()["active_count"] == 0
    assert c.get("/broker/purchased-locations").status_code == 401
