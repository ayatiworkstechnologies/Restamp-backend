"""Dealer independent per-PIN subscription lifecycle, duplicate prevention & history tests.

Covers:
1. First purchase of a PIN code succeeds with accurate 30d/60d expiry.
2. Duplicate active purchase is rejected with HTTP 409 (and creates no Razorpay order).
3. Another PIN code can still be purchased independently without wiping/changing the first PIN.
4. Expired subscription allows repurchase (starts a new 30d/60d period; keeps expired history).
5. Failed or abandoned payments do not block the PIN code.
6. Concurrent / racing duplicate purchases cannot both activate the same PIN code.
7. Duplicate Razorpay webhook delivery does not create duplicate access.
8. Different dealers can independently purchase the same PIN code.
9. Dealers cannot read another dealer's subscriptions (`GET /broker/purchased-locations`).
10. Expiry calculations, remaining days, nearest-expiry sorting, and availability flags.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from tests.test_agent_pin_crud_and_pricing import (  # noqa: F401
    _by_pin,
    _captured_payload,
    _checkout_sig,
    _link,
    _user,
    _webhook,
    fake_rzp,
    master,
    razorpay,
)


def test_per_pin_lifecycle_duplicate_409_independent_expiry_and_repurchase(
    master, razorpay, fake_rzp
):
    c, session, _ = master
    pins = _by_pin(c)
    pin_egmore = pins["600008"]
    pin_fort = pins["600009"]
    pin_adyar = pins["600020"]
    _link(session, "600008", "600009", "600020")

    agent_h, agent_uid = _user(c)

    # 1. First purchase of Egmore 600008 (30 days) succeeds via Razorpay checkout/verify
    co1 = c.post(
        "/payments/checkout",
        json={"kind": "agent", "code": "RESTAMP_AGENT_PIN", "duration_days": 30, "group_ids": [pin_egmore["id"]]},
        headers=agent_h,
    )
    assert co1.status_code == 200, co1.text
    oid1 = co1.json()["razorpay_order_id"]
    v1 = c.post(
        "/payments/verify",
        json={
            "razorpay_order_id": oid1,
            "razorpay_payment_id": "pay_egmore_1",
            "razorpay_signature": _checkout_sig(oid1, "pay_egmore_1"),
        },
        headers=agent_h,
    )
    assert v1.status_code == 200 and v1.json()["activated"] is True

    avail = {
        i["pincode"]: i
        for i in c.get("/locations/agent-groups", params={"include_status": "true"}, headers=agent_h).json()["items"]
    }
    assert avail["600008"]["subscription_status"] == "ACTIVE"
    assert avail["600008"]["is_active_subscription"] is True
    assert avail["600008"]["selectable"] is False
    assert avail["600008"]["remaining_days"] == 30
    assert "already active in your subscription until" in avail["600008"]["blocked_reason"]
    assert avail["600009"]["subscription_status"] == "AVAILABLE"
    assert avail["600009"]["selectable"] is True

    # Public endpoint without include_status keeps the exact public 7-key contract
    pub_keys = set(c.get("/locations/agent-groups").json()["items"][0].keys())
    assert pub_keys == {"id", "pincode", "primary_name", "zone", "localities", "locality_count", "display_name"}

    # 2. Duplicate active purchase is rejected with HTTP 409 BEFORE creating any Razorpay order
    orders_before = len(fake_rzp.orders)
    dup_co = c.post(
        "/payments/checkout",
        json={"kind": "agent", "code": "RESTAMP_AGENT_PIN", "duration_days": 30, "group_ids": [pin_egmore["id"]]},
        headers=agent_h,
    )
    assert dup_co.status_code == 409
    assert "This location is already active in your subscription until" in dup_co.json()["detail"]
    assert len(fake_rzp.orders) == orders_before

    # Simulated subscribe is also blocked with HTTP 409
    dup_sim = c.post(
        "/broker/plans/RESTAMP_AGENT_PIN_30/subscribe",
        json={"group_ids": [pin_egmore["id"]]},
        headers=agent_h,
    )
    assert dup_sim.status_code == 409

    # 3. Purchasing another PIN (Fort St George 600009) for 60 days succeeds and preserves Egmore's independent expiry
    co2 = c.post(
        "/payments/checkout",
        json={"kind": "agent", "code": "RESTAMP_AGENT_PIN", "duration_days": 60, "group_ids": [pin_fort["id"]]},
        headers=agent_h,
    )
    assert co2.status_code == 200, co2.text
    oid2 = co2.json()["razorpay_order_id"]
    v2 = c.post(
        "/payments/verify",
        json={
            "razorpay_order_id": oid2,
            "razorpay_payment_id": "pay_fort_60",
            "razorpay_signature": _checkout_sig(oid2, "pay_fort_60"),
        },
        headers=agent_h,
    )
    assert v2.status_code == 200 and v2.json()["activated"] is True

    # Adyar still unpurchased; Fort expires in 60 days; Egmore still expires in 30 days (sorted nearest expiry first)
    purchased = c.get("/broker/purchased-locations", headers=agent_h).json()
    assert purchased["active_count"] == 2 and purchased["expired_count"] == 0
    assert [i["pincode"] for i in purchased["active"]] == ["600008", "600009"]
    assert purchased["active"][0]["duration_days"] == 30
    assert purchased["active"][1]["duration_days"] == 60
    assert purchased["active"][1]["remaining_days"] == 60
    assert avail["600020"]["selectable"] is True

    # 4. Simulate natural expiry of Egmore 600008 (31 days in the past)
    past_purchase = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0) - timedelta(days=31)
    past_expiry = past_purchase + timedelta(days=30)
    session.execute(
        text(
            "UPDATE dealer_pin_subscriptions SET purchased_at = :p, expires_at = :e "
            "WHERE user_id = :u AND pincode = '600008'"
        ),
        {"p": past_purchase, "e": past_expiry, "u": agent_uid},
    )
    session.execute(
        text(
            "UPDATE broker_postcode_access_current bp JOIN postcodes pc ON pc.id = bp.postcode_id "
            "SET bp.expires_at = :e WHERE bp.broker_user_id = :u AND pc.pincode = '600008'"
        ),
        {"e": past_expiry, "u": agent_uid},
    )
    session.flush()

    purchased_mid = c.get("/broker/purchased-locations", headers=agent_h).json()
    assert purchased_mid["active_count"] == 1 and [i["pincode"] for i in purchased_mid["active"]] == ["600009"]
    assert purchased_mid["expired_count"] == 1 and [i["pincode"] for i in purchased_mid["expired"]] == ["600008"]

    avail_after_exp = {
        i["pincode"]: i
        for i in c.get("/locations/agent-groups", params={"include_status": "true"}, headers=agent_h).json()["items"]
    }
    assert avail_after_exp["600008"]["subscription_status"] == "EXPIRED"
    assert avail_after_exp["600008"]["selectable"] is True
    assert avail_after_exp["600009"]["subscription_status"] == "ACTIVE"
    assert avail_after_exp["600009"]["selectable"] is False

    # Repurchase Egmore 600008 for 60 days -> new period starts now; expired record stays in history
    repurchase = c.post(
        "/broker/plans/RESTAMP_AGENT_PIN_60/subscribe",
        json={"group_ids": [pin_egmore["id"]]},
        headers=agent_h,
    )
    assert repurchase.status_code == 200, repurchase.text

    purchased_final = c.get("/broker/purchased-locations", headers=agent_h).json()
    assert purchased_final["active_count"] == 2
    assert purchased_final["expired_count"] == 1
    assert set(i["pincode"] for i in purchased_final["active"]) == {"600008", "600009"}
    egmore_new = next(i for i in purchased_final["active"] if i["pincode"] == "600008")
    assert egmore_new["duration_days"] == 60
    assert egmore_new["remaining_days"] == 60


def test_failed_and_abandoned_payments_do_not_block_pin(master, razorpay, fake_rzp):
    c, session, _ = master
    pins = _by_pin(c)
    pin_adyar = pins["600020"]
    _link(session, "600020")

    agent_h, agent_uid = _user(c)

    # Abandoned checkout (remains INITIATED)
    abandoned = c.post(
        "/payments/checkout",
        json={"kind": "agent", "code": "RESTAMP_AGENT_PIN_30", "group_ids": [pin_adyar["id"]]},
        headers=agent_h,
    )
    assert abandoned.status_code == 200

    # Failed payment checkout + payment.failed webhook
    failed_co = c.post(
        "/payments/checkout",
        json={"kind": "agent", "code": "RESTAMP_AGENT_PIN_30", "group_ids": [pin_adyar["id"]]},
        headers=agent_h,
    ).json()
    oid_fail = failed_co["razorpay_order_id"]
    wh_fail = _webhook(
        c,
        {"event": "payment.failed", "payload": {"payment": {"entity": {"id": "pay_fail_1", "order_id": oid_fail, "amount": 20000, "status": "failed"}}}},
        event_id="evt_fail_adyar",
    )
    assert wh_fail.status_code == 200

    # Must NOT block Adyar
    assert c.get("/broker/purchased-locations", headers=agent_h).json()["active_count"] == 0
    retry_co = c.post(
        "/payments/checkout",
        json={"kind": "agent", "code": "RESTAMP_AGENT_PIN_30", "group_ids": [pin_adyar["id"]]},
        headers=agent_h,
    )
    assert retry_co.status_code == 200
    oid_ok = retry_co.json()["razorpay_order_id"]
    ok = c.post(
        "/payments/verify",
        json={
            "razorpay_order_id": oid_ok,
            "razorpay_payment_id": "pay_ok_after_fail",
            "razorpay_signature": _checkout_sig(oid_ok, "pay_ok_after_fail"),
        },
        headers=agent_h,
    )
    assert ok.status_code == 200 and ok.json()["activated"] is True


def test_concurrent_orders_duplicate_webhook_dealer_isolation_and_privacy(
    master, razorpay, fake_rzp
):
    c, session, _ = master
    pins = _by_pin(c)
    pin_egmore = pins["600008"]
    _link(session, "600008")

    d1_h, d1_uid = _user(c)
    d2_h, d2_uid = _user(c)

    # 6. Two checkout orders created before either is paid; first verifies, second verify refuses (409)
    co_a = c.post(
        "/payments/checkout",
        json={"kind": "agent", "code": "RESTAMP_AGENT_PIN_30", "group_ids": [pin_egmore["id"]]},
        headers=d1_h,
    ).json()
    co_b = c.post(
        "/payments/checkout",
        json={"kind": "agent", "code": "RESTAMP_AGENT_PIN_30", "group_ids": [pin_egmore["id"]]},
        headers=d1_h,
    ).json()

    va = c.post(
        "/payments/verify",
        json={
            "razorpay_order_id": co_a["razorpay_order_id"],
            "razorpay_payment_id": "pay_conc_a",
            "razorpay_signature": _checkout_sig(co_a["razorpay_order_id"], "pay_conc_a"),
        },
        headers=d1_h,
    )
    assert va.status_code == 200 and va.json()["activated"] is True

    vb = c.post(
        "/payments/verify",
        json={
            "razorpay_order_id": co_b["razorpay_order_id"],
            "razorpay_payment_id": "pay_conc_b",
            "razorpay_signature": _checkout_sig(co_b["razorpay_order_id"], "pay_conc_b"),
        },
        headers=d1_h,
    )
    assert vb.status_code == 409
    assert (
        session.execute(
            text("SELECT COUNT(*) FROM dealer_pin_subscriptions WHERE user_id = :u AND pincode = '600008'"),
            {"u": d1_uid},
        ).scalar()
        == 1
    )

    # 7. Duplicate Razorpay webhook (same event id + verify replay) does not duplicate records
    wh_dup1 = _webhook(
        c,
        _captured_payload(co_b["razorpay_order_id"], 20000, "pay_conc_wh_dup"),
        event_id="evt_conc_wh_1",
    )
    assert wh_dup1.status_code == 200 and wh_dup1.json() == {"status": "ok", "activation_failed": True}
    wh_dup2 = _webhook(
        c,
        _captured_payload(co_b["razorpay_order_id"], 20000, "pay_conc_wh_dup"),
        event_id="evt_conc_wh_1",
    )
    assert wh_dup2.status_code == 200 and wh_dup2.json() == {"status": "ok", "duplicate": True}

    # Same payment webhook replay on already-activated order A
    wh_a1 = _webhook(c, _captured_payload(co_a["razorpay_order_id"], 20000, "pay_conc_a"), event_id="evt_a_1")
    wh_a2 = _webhook(c, _captured_payload(co_a["razorpay_order_id"], 20000, "pay_conc_a"), event_id="evt_a_1")
    assert wh_a1.status_code == 200 and wh_a2.json() == {"status": "ok", "duplicate": True}
    assert (
        session.execute(
            text("SELECT COUNT(*) FROM dealer_pin_subscriptions WHERE user_id = :u AND pincode = '600008'"),
            {"u": d1_uid},
        ).scalar()
        == 1
    )

    # 8. Different dealer (d2) can independently purchase the exact same PIN (600008)
    d2_sub = c.post(
        "/broker/plans/RESTAMP_AGENT_PIN_60/subscribe",
        json={"group_ids": [pin_egmore["id"]]},
        headers=d2_h,
    )
    assert d2_sub.status_code == 200
    assert c.get("/broker/purchased-locations", headers=d2_h).json()["active"][0]["duration_days"] == 60

    # 9. Dealer isolation: unauthenticated gets 401; d1 only sees d1's records even if query param tampered
    assert c.get("/broker/purchased-locations").status_code == 401
    d1_rows = c.get(f"/broker/purchased-locations?user_id={d2_uid}", headers=d1_h).json()
    assert d1_rows["active_count"] == 1
    assert d1_rows["active"][0]["duration_days"] == 30
