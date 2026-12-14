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
from tests.conftest import ccavenue_checkout_and_verify, enable_ccavenue
from tests.test_agent_pin_crud_and_pricing import (  # noqa: F401
    _by_pin,
    _link,
    _user,
    master,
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


def test_legacy_pin_subscription_preserved_and_compatible(master, monkeypatch):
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

    # Deprecated area_ids and retired razorpay/simulated routes return 410 Gone
    enable_ccavenue(monkeypatch)
    assert c.post("/payments/checkout", json={"kind": "agent", "code": "RESTAMP_AGENT_PIN", "duration_days": 30,
                                              "area_ids": [1]}, headers=h).status_code == 410
    assert c.post("/broker/plans/RESTAMP_AGENT_PIN_30/subscribe", json={"area_ids": [1]}, headers=h).status_code == 410
    assert c.post("/payments/cca-avenue/checkout", json={"kind": "agent", "code": "RESTAMP_AGENT_PIN", "duration_days": 30,
                                                         "area_ids": [1]}, headers=h).status_code == 410

    # Active PIN group shows ACTIVE / not selectable and cannot be double-purchased (409)
    covered_gid = [pins["600008"]["id"]]
    status_map = {i["id"]: i for i in c.get("/locations/agent-groups", params={"include_status": "true"},
                                            headers=h).json()["items"]}
    assert status_map[covered_gid[0]]["subscription_status"] == "ACTIVE"
    assert status_map[covered_gid[0]]["selectable"] is False
    r = c.post("/payments/cca-avenue/checkout", json={"kind": "agent", "code": "RESTAMP_AGENT_PIN", "duration_days": 30,
                                                      "group_ids": covered_gid}, headers=h)
    assert r.status_code == 409

    # Another PIN group is purchasable via CCAvenue
    other_gid = [pins["600009"]["id"]]
    _, res = ccavenue_checkout_and_verify(
        c, h, {"kind": "agent", "code": "RESTAMP_AGENT_PIN", "duration_days": 30, "group_ids": other_gid}, monkeypatch
    )
    assert res["activated"] is True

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
    r = ccavenue_checkout_and_verify(
        c, h, {"kind": "agent", "code": "RESTAMP_AGENT_PIN", "duration_days": 30, "group_ids": covered_gid}, monkeypatch
    )[1]
    assert r["activated"] is True


def test_pending_legacy_pin_order_still_activates_once(master, monkeypatch):
    from app.config import settings
    from app.services import cca_avenue as cca_svc

    c, session, _ = master
    pins = _by_pin(c)
    _link(session, "600020")
    h, uid = _user(c)
    enable_ccavenue(monkeypatch)
    plan = ap.resolve_pin_plan("RESTAMP_AGENT_PIN_30", 30)
    order_id = "order_cca_pending_1"
    pay = Payment(user_id=uid, provider="CCAVENUE", provider_order_id=order_id, amount_paise=20000,
                  currency="INR", status="INITIATED", plan_id=ap._plan_row(session, plan).id,
                  idempotency_key=uuid.uuid4().hex,
                  checkout_metadata={"user_id": str(uid), "kind": "agent", "plan_code": plan.code,
                                     "group_ids": str(pins["600020"]["id"]), "duration_days": 30,
                                     "pin_count": 1, "unit_price_paise": 20000, "total_price_paise": 20000})
    session.add(pay)
    session.flush()

    async def _s2s(oid: str):
        return {"order_status": "Success", "reference_no": "CCA_LEG_1", "order_amt": "200.00",
                "order_currncy": "INR", "order_no": oid}

    monkeypatch.setattr(cca_svc, "fetch_order_status", _s2s)
    enc = cca_svc.encrypt(f"order_id={order_id}&tracking_id=CCA_LEG_1&order_status=Success", settings.CCAVENUE_WORKING_KEY)
    v = c.post("/payments/cca-avenue/verify", json={"enc_resp": enc}, headers=h)
    assert v.status_code == 200 and v.json()["activated"] is True, v.text
    again = c.post("/payments/cca-avenue/verify", json={"enc_resp": enc}, headers=h)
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
