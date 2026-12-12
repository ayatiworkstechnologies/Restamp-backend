"""Focused tests for Dealer PIN pricing draft/publish workflow and CCAvenue checkout authority."""
from __future__ import annotations

from app.config import settings
from app.models import Payment, Plan, Subscription
from app.services import users_roles
from tests.conftest import auth_header, make_postcode, mint_admin_headers, register_master_group, register_phone


def _phone(seed: int) -> str:
    return f"+916577{seed:06d}"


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


def test_dealer_pin_pricing_draft_publish_and_checkout_authority(client, monkeypatch):
    _enable_ccavenue(monkeypatch)
    c, db = client

    admin_tok = register_phone(c, _phone(1))
    admin_id = c.get("/auth/me", headers=auth_header(admin_tok["access_token"])).json()["id"]
    users_roles.grant_admin(db, admin_id, "SUPER_ADMIN")
    admin_headers = mint_admin_headers(db, admin_id)

    dealer_tok = register_phone(c, _phone(2))
    dealer_headers = auth_header(dealer_tok["access_token"])
    dealer_id = c.get("/auth/me", headers=dealer_headers).json()["id"]

    pc1 = make_postcode(db, tag="-pin1")
    pc2 = make_postcode(db, tag="-pin2")
    g1 = register_master_group(db, pc1)
    g2 = register_master_group(db, pc2)
    db.commit()

    # 1. Initial public pricing (20000 / 30000) and no draft fields leaked publicly
    pub0 = c.get("/broker/pricing")
    assert pub0.status_code == 200, pub0.text
    items0 = {i["duration_days"]: i for i in pub0.json()["items"]}
    assert items0[30]["price_per_pin_paise"] == 20000
    assert items0[60]["price_per_pin_paise"] == 30000
    assert "draft_price_per_pin_paise" not in items0[30]
    assert "has_draft" not in items0[30]

    # 2. Invalid prices & durations rejected with 422
    assert c.put("/admin/agent-pricing/30", json={"price_per_pin_paise": 50, "publish": False}, headers=admin_headers).status_code == 422
    assert c.put("/admin/agent-pricing/45", json={"price_per_pin_paise": 25000, "publish": True}, headers=admin_headers).status_code == 422

    # 3. Save draft (publish=false): Admin sees draft, public pricing & checkout remain 20000
    draft_res = c.put(
        "/admin/agent-pricing/30",
        json={"price_per_pin_paise": 25000, "publish": False, "note": "Festival draft"},
        headers=admin_headers,
    )
    assert draft_res.status_code == 200, draft_res.text
    assert draft_res.json()["has_draft"] is True
    assert draft_res.json()["draft_price_per_pin_paise"] == 25000
    assert draft_res.json()["price_per_pin_paise"] == 20000

    pub1 = c.get("/broker/pricing").json()["items"]
    assert {i["duration_days"]: i for i in pub1}[30]["price_per_pin_paise"] == 20000

    # Record an existing historical subscriber at 20000 paise/PIN
    hist_pay = Payment(
        user_id=dealer_id,
        provider="CCA_AVENUE",
        provider_order_id="ORD_HIST_PIN_1",
        provider_payment_id="TRK_HIST_PIN_1",
        amount_paise=40000,
        currency="INR",
        status="SUCCESS",
        idempotency_key="hist-pin-1",
    )
    db.add(hist_pay)
    db.flush()
    pin_plan_30 = db.query(Plan).filter(Plan.code == "RESTAMP_AGENT_PIN_30").one()
    hist_sub = Subscription(
        user_id=dealer_id,
        plan_id=pin_plan_30.id,
        payment_id=hist_pay.id,
        status="EXPIRED",
        pin_count=2,
        duration_days=30,
        unit_price_paise=20000,
        total_price_paise=40000,
        snapshot_plan_name=pin_plan_30.name,
        snapshot_price_paise=40000,
        snapshot_duration_days=30,
        snapshot_captured=True,
    )
    db.add(hist_sub)
    db.commit()

    # 4. Publish draft: public pricing & checkout update to 25000, Plan row syncs
    pub_action = c.post("/admin/agent-pricing/30/publish", json={"note": "Go live"}, headers=admin_headers)
    assert pub_action.status_code == 200, pub_action.text
    assert pub_action.json()["price_per_pin_paise"] == 25000
    assert pub_action.json()["has_draft"] is False
    assert pub_action.json()["changed"] is True

    # Repeated publish is safe/idempotent
    pub_repeat = c.post("/admin/agent-pricing/30/publish", headers=admin_headers)
    assert pub_repeat.status_code == 200
    assert pub_repeat.json()["changed"] is False
    assert pub_repeat.json()["version"] == pub_action.json()["version"]

    pub2 = {i["duration_days"]: i for i in c.get("/broker/pricing").json()["items"]}
    assert pub2[30]["price_per_pin_paise"] == 25000

    # Checkout calculates 2 * 25000 = 50000 and ignores any client-supplied amount
    chk = c.post(
        "/payments/cca-avenue/checkout",
        json={
            "kind": "agent",
            "code": "RESTAMP_AGENT_PIN_30",
            "duration_days": 30,
            "group_ids": [g1, g2],
            "amount_paise": 100,
        },
        headers=dealer_headers,
    )
    assert chk.status_code == 200, chk.text
    assert chk.json()["amount_paise"] == 50000

    # Historical subscriber retains original snapshot price
    db.expire_all()
    hist_sub_after = db.get(Subscription, hist_sub.id)
    assert hist_sub_after.unit_price_paise == 20000
    assert hist_sub_after.total_price_paise == 40000
    assert hist_sub_after.snapshot_price_paise == 40000

    # 5. Discard draft leaves published price intact
    c.put("/admin/agent-pricing/30", json={"price_per_pin_paise": 35000, "publish": False}, headers=admin_headers)
    disc = c.post("/admin/agent-pricing/30/discard-draft", headers=admin_headers)
    assert disc.status_code == 200
    assert disc.json()["has_draft"] is False
    assert disc.json()["price_per_pin_paise"] == 25000
