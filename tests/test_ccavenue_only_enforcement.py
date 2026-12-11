"""Focused tests proving all mock, simulated, Razorpay, and bypass payment paths are permanently disabled."""
from __future__ import annotations

import pytest
from fastapi import HTTPException
from sqlalchemy import text

from app.config import demo_payment_enabled, payment_bypass_enabled, settings
from app.services import agent_plans, buyer_plans, subscriptions
from tests.conftest import auth_header, register_phone


def _phone(seed: int) -> str:
    return f"+916599{seed:06d}"


def test_payment_config_never_exposes_bypass_demo_or_razorpay(client, monkeypatch):
    c, _ = client
    tok = register_phone(c, _phone(10))
    headers = auth_header(tok["access_token"])

    monkeypatch.setattr(settings, "PAYMENT_BYPASS", "1", raising=False)
    monkeypatch.setattr(settings, "DEMO_PAYMENT_ENABLED", "1", raising=False)
    assert payment_bypass_enabled() is False
    assert demo_payment_enabled() is False

    res = c.get("/payments/config", headers=headers)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["bypass_enabled"] is False
    assert body["demo_mode"] is False
    assert body["razorpay_key_id"] is None
    assert body["provider"] in ("ccavenue", "none")


def test_bypass_and_simulated_subscription_endpoints_return_410(client):
    c, db = client
    tok = register_phone(c, _phone(11))
    headers = auth_header(tok["access_token"])
    uid = c.get("/auth/me", headers=headers).json()["id"]

    r1 = c.post(
        "/subscriptions/bypass",
        json={"plan_code": "BUYER_PRO"},
        headers=headers,
    )
    assert r1.status_code == 410, r1.text

    r2 = c.post(
        "/subscriptions/bypass/dealer-pins",
        json={"group_ids": [1], "duration_days": 30},
        headers=headers,
    )
    assert r2.status_code == 410, r2.text

    r3 = c.post("/buyer/plans/BUYER_PRO/subscribe", headers=headers)
    assert r3.status_code == 410, r3.text

    r4 = c.post(
        "/broker/plans/RESTAMP_AGENT_PIN_30/subscribe",
        json={"localities": []},
        headers=headers,
    )
    assert r4.status_code == 410, r4.text

    active_subs = db.execute(
        text("SELECT COUNT(*) FROM subscriptions WHERE user_id = :uid AND status = 'ACTIVE'"),
        {"uid": uid},
    ).scalar_one()
    assert int(active_subs or 0) == 0


def test_retired_razorpay_checkout_verify_and_webhook_return_410(client):
    c, _ = client
    tok = register_phone(c, _phone(12))
    headers = auth_header(tok["access_token"])

    c1 = c.post(
        "/payments/checkout",
        json={"kind": "buyer", "code": "BUYER_PRO"},
        headers=headers,
    )
    assert c1.status_code == 410, c1.text

    c2 = c.post(
        "/payments/verify",
        json={
            "razorpay_order_id": "order_fake",
            "razorpay_payment_id": "pay_fake",
            "razorpay_signature": "sig_fake",
        },
        headers=headers,
    )
    assert c2.status_code == 410, c2.text

    c3 = c.post("/payments/webhook", json={"event": "payment.captured"})
    assert c3.status_code == 410, c3.text


def test_service_level_bypass_and_simulated_helpers_raise_410(client):
    _, db = client
    with pytest.raises(HTTPException) as exc1:
        subscriptions.bypass_activate(db, user_id=1, plan_code="BUYER_PRO")
    assert exc1.value.status_code == 410

    with pytest.raises(HTTPException) as exc2:
        buyer_plans.subscribe_simulated(db, buyer_id=1, code="BUYER_PRO")
    assert exc2.value.status_code == 410

    with pytest.raises(HTTPException) as exc3:
        agent_plans.subscribe_simulated(db, user_id=1, key="RESTAMP_AGENT_PIN_30", localities=[])
    assert exc3.value.status_code == 410

    with pytest.raises(HTTPException) as exc4:
        agent_plans.bypass_purchase_pins(db, user_id=1, duration_days=30, group_ids=[1])
    assert exc4.value.status_code == 410
