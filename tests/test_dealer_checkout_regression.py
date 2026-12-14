"""Regression tests for production Dealer 60d/30d CCAvenue checkout (404 prevention)."""
from __future__ import annotations

from datetime import datetime, timezone

from app.config import settings
from app.models import AgentPinPricing, Payment, Plan
from app.services import cca_avenue as cca_svc, users_roles
from tests.conftest import (
    auth_header,
    make_postcode,
    mint_admin_headers,
    register_master_group,
    register_phone,
)


def _phone(seed: int) -> str:
    return f"+916599{seed:06d}"


def _enable_ccavenue(monkeypatch):
    monkeypatch.setattr(settings, "CCAVENUE_ENABLED", True)
    monkeypatch.setattr(settings, "CCAVENUE_SANDBOX", True)
    monkeypatch.setattr(settings, "CCAVENUE_MERCHANT_ID", "2954")
    monkeypatch.setattr(settings, "CCAVENUE_ACCESS_CODE", "AVTESTACCESS1234")
    monkeypatch.setattr(settings, "CCAVENUE_WORKING_KEY", "A1B2C3D4E5F6G7H8I9J0K1L2M3N4O5P6")
    monkeypatch.setattr(settings, "CCAVENUE_STATUS_API_ACCESS_CODE", "AVSTATUSVPS98765")
    monkeypatch.setattr(settings, "CCAVENUE_STATUS_API_WORKING_KEY", "Q9W8E7R6T5Y4U3I2O1P0A9S8D7F6G5H4")
    monkeypatch.setattr(settings, "CCAVENUE_REDIRECT_URL", "https://api.restamp.in/payments/cca-avenue/callback")
    monkeypatch.setattr(settings, "CCAVENUE_CANCEL_URL", "https://api.restamp.in/payments/cca-avenue/cancel")
    monkeypatch.setattr(settings, "CCAVENUE_TRANSACTION_URL", "")
    monkeypatch.setattr(settings, "CCAVENUE_STATUS_API_URL", "")
    monkeypatch.setattr(settings, "CCAVENUE_API_VERSION", "1.2")
    monkeypatch.setattr(settings, "CCAVENUE_RETURN_ALLOWLIST", "https://restamp.in,restamp://payments/cca-avenue/result")
    monkeypatch.setattr(settings, "CCAVENUE_DEFAULT_RETURN_URL", "")


def test_dealer_60d_checkout_succeeds_even_when_legacy_plan_row_inactive_or_archived(client, monkeypatch):
    _enable_ccavenue(monkeypatch)
    c, db = client

    admin_tok = register_phone(c, _phone(1))
    admin_id = c.get("/auth/me", headers=auth_header(admin_tok["access_token"])).json()["id"]
    users_roles.grant_admin(db, admin_id, "SUPER_ADMIN")
    admin_headers = mint_admin_headers(db, admin_id)

    dealer_tok = register_phone(c, _phone(2))
    dealer_headers = auth_header(dealer_tok["access_token"])
    dealer_id = c.get("/auth/me", headers=dealer_headers).json()["id"]
    assert c.post("/users/me/role", json={"role": "BROKER"}, headers=dealer_headers).status_code == 403

    # Publish 30d = 19900 paise (Rs 199) and 60d = 29900 paise (Rs 299)
    assert c.put("/admin/agent-pricing/30", json={"price_per_pin_paise": 19900, "publish": True}, headers=admin_headers).status_code == 200
    assert c.put("/admin/agent-pricing/60", json={"price_per_pin_paise": 29900, "publish": True}, headers=admin_headers).status_code == 200

    # Simulate legacy catalogue Plan row deactivated/hidden/archived (matches /subscriptions/plans?role=BROKER -> [])
    legacy_row = db.query(Plan).filter(Plan.code == "RESTAMP_AGENT_PIN_60").one()
    legacy_row.status = "INACTIVE"
    legacy_row.visible = False
    legacy_row.archived_at = datetime.now(timezone.utc).replace(tzinfo=None)

    pc = make_postcode(db, tag="-600002")
    group_id = register_master_group(db, pc)
    db.commit()

    broker_plan_codes = {i["code"] for i in c.get("/subscriptions/plans?role=BROKER").json()["items"]}
    assert "RESTAMP_AGENT_PIN_60" not in broker_plan_codes
    pricing = {i["duration_days"]: i for i in c.get("/broker/pricing").json()["items"]}
    assert pricing[60]["price_per_pin_paise"] == 29900

    # Website payload for 60d + 1 PIN group
    res = c.post(
        "/payments/cca-avenue/checkout",
        json={
            "kind": "agent",
            "code": "RESTAMP_AGENT_PIN_60",
            "duration_days": 60,
            "group_ids": [group_id],
            "return_url": "https://restamp.in/payments/cca-avenue/result",
        },
        headers=dealer_headers,
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["amount_paise"] == 29900
    assert body["enc_request"]
    assert body["access_code"]
    assert body["transaction_url"]
    assert body["order_id"]

    pay = db.get(Payment, body["payment_id"])
    assert pay.status == "INITIATED"
    assert pay.amount_paise == 29900
    assert pay.checkout_metadata["duration_days"] == "60"
    assert pay.checkout_metadata["pin_count"] == "1"
    assert pay.checkout_metadata["unit_price_paise"] == "29900"
    assert pay.checkout_metadata["total_price_paise"] == "29900"
    assert pay.checkout_metadata["group_ids"] == str(group_id)

    # Not activated before S2S verification
    assert c.get("/broker/plan", headers=dealer_headers).json()["has_plan"] is False

    # Verify S2S activates cleanly
    async def _fake_status(order_id: str) -> dict:
        return {
            "order_status": "Successful",
            "reference_no": "TRK_60D_REG_1",
            "order_amt": "299.00",
            "order_currncy": "INR",
            "order_no": order_id,
        }

    monkeypatch.setattr(cca_svc, "fetch_order_status", _fake_status)
    st = c.get(f"/payments/cca-avenue/status?order_id={body['order_id']}", headers=dealer_headers)
    assert st.status_code == 200
    assert st.json()["activated"] is True
    assert c.get("/broker/plan", headers=dealer_headers).json()["has_plan"] is True

    # Owner checkout on another/same plan remains functional
    owner_plan = Plan(
        code="RESTAMP_OWNER_SUPER",
        name="Owner Super",
        description="Owner Super Plan",
        price_paise=99900,
        duration_days=45,
        listing_limit=3,
        status="ACTIVE",
        visible=True,
        role="OWNER",
    )
    if db.query(Plan).filter(Plan.code == "RESTAMP_OWNER_SUPER").first() is None:
        db.add(owner_plan)
        db.commit()
    assert c.post("/users/me/role", json={"role": "OWNER"}, headers=dealer_headers).status_code == 403
    own_res = c.post(
        "/payments/cca-avenue/checkout",
        json={"kind": "owner", "code": "RESTAMP_OWNER_SUPER", "return_url": "https://restamp.in/payments/cca-avenue/result"},
        headers=dealer_headers,
    )
    assert own_res.status_code == 200
    assert own_res.json()["amount_paise"] == 99900

    # Disabled AgentPinPricing returns clear 422 (not 404 "Not found")
    tier60 = db.query(AgentPinPricing).filter(AgentPinPricing.duration_days == 60).one()
    tier60.is_active = False
    db.commit()
    pc2 = make_postcode(db, tag="-600003")
    g2 = register_master_group(db, pc2)
    db.commit()
    dis_res = c.post(
        "/payments/cca-avenue/checkout",
        json={
            "kind": "agent",
            "code": "RESTAMP_AGENT_PIN_60",
            "duration_days": 60,
            "group_ids": [g2],
            "return_url": "https://restamp.in/payments/cca-avenue/result",
        },
        headers=dealer_headers,
    )
    assert dis_res.status_code == 422
    assert "60-day PIN pricing" in dis_res.json()["detail"]
