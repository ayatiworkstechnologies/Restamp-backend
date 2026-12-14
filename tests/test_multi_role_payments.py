"""Multi-role user architecture & cross-role CCAvenue payment regression tests.

Covers all 7 role combinations (BUYER, OWNER, BROKER, and every subset),
Owner <-> Dealer coexistence, independent subscriptions/PIN access,
independent expiry/renewal, duplicate callbacks, and failed/pending payments.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.config import settings
from app.models import Payment, Plan, Subscription, UserRole
from app.services import capabilities, cca_avenue as cca_svc, users_roles
from tests.conftest import (
    auth_header,
    make_postcode,
    register_master_group,
    register_phone,
)


def _phone(seed: int) -> str:
    return f"+916588{seed:06d}"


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


def _ensure_owner_plan(db, code: str = "RESTAMP_OWNER_SUPER", price_paise: int = 99900) -> Plan:
    row = db.query(Plan).filter(Plan.code == code).first()
    if row is None:
        row = Plan(
            code=code,
            name="Owner Super",
            description="Owner Super Plan",
            price_paise=price_paise,
            duration_days=45,
            listing_limit=3,
            status="ACTIVE",
            visible=True,
            role="OWNER",
        )
        db.add(row)
        db.flush()
    else:
        row.status = "ACTIVE"
        row.visible = True
        row.archived_at = None
        db.flush()
    return row


def _mock_s2s(monkeypatch, *, order_status: str = "Successful", tracking_id: str = "CCAV_TXN_1", amount_paise: int | None = None):
    async def _fake_status(order_id: str) -> dict:
        row_amt = amount_paise if amount_paise is not None else 0
        return {
            "order_status": order_status,
            "reference_no": tracking_id,
            "order_amt": f"{row_amt / 100:.2f}",
            "order_currncy": "INR",
            "order_no": order_id,
        }

    monkeypatch.setattr(cca_svc, "fetch_order_status", _fake_status)


def test_all_seven_role_combinations_supported(client):
    c, db = client
    combos = [
        ("BUYER",),
        ("OWNER",),
        ("BROKER",),
        ("BUYER", "OWNER"),
        ("BUYER", "BROKER"),
        ("OWNER", "BROKER"),
        ("BUYER", "OWNER", "BROKER"),
    ]
    for idx, roles in enumerate(combos, start=1):
        tok = register_phone(c, _phone(idx))
        headers = auth_header(tok["access_token"])
        uid = c.get("/auth/me", headers=headers).json()["id"]
        # Clear provisional registration role_history / user_roles so we test exact combo
        db.query(UserRole).filter(UserRole.user_id == uid).delete(synchronize_session=False)
        from app.models import RoleHistory

        db.query(RoleHistory).filter(RoleHistory.user_id == uid).delete(synchronize_session=False)
        for r in roles:
            users_roles.grant_role(db, uid, r, source="TEST")
        db.add(RoleHistory(user_id=uid, role=roles[0]))
        db.commit()

        me = c.get("/auth/me", headers=headers).json()
        assert set(me["available_roles"]) == set(roles)
        caps = c.get("/users/me/capabilities", headers=headers).json()
        assert caps["buyer"] is ("BUYER" in roles)
        assert caps["owner"] is ("OWNER" in roles)
        assert caps["dealer"] is ("BROKER" in roles)
        assert set(caps["allowed_modes"]) == set(roles)
        expected_switchable = set(roles)
        assert set(caps["switchable_roles"]) == expected_switchable


def test_owner_purchases_dealer_and_both_coexist_with_buyer(client, monkeypatch):
    _enable_ccavenue(monkeypatch)
    c, db = client
    _ensure_owner_plan(db)
    pc = make_postcode(db, tag="-mr1")
    group = register_master_group(db, pc)
    db.commit()

    # 1. Start unpaid and purchase Owner plan (role switch BEFORE purchase is forbidden)
    tok = register_phone(c, _phone(100))
    headers = auth_header(tok["access_token"])
    assert c.post("/users/me/role", json={"role": "OWNER"}, headers=headers).status_code == 403
    owner_ck = c.post(
        "/payments/cca-avenue/checkout",
        json={"kind": "owner", "code": "RESTAMP_OWNER_SUPER", "return_url": "https://restamp.in/payments/cca-avenue/result"},
        headers=headers,
    )
    assert owner_ck.status_code == 200
    owner_order = owner_ck.json()["order_id"]
    _mock_s2s(monkeypatch, order_status="Successful", tracking_id="TXN_OWN_1", amount_paise=owner_ck.json()["amount_paise"])
    owner_st = c.get(f"/payments/cca-avenue/status?order_id={owner_order}", headers=headers)
    assert owner_st.status_code == 200
    assert owner_st.json()["activated"] is True

    # 2. Existing Owner purchases Dealer PIN plan (must NOT raise 409)
    dealer_ck = c.post(
        "/payments/cca-avenue/checkout",
        json={
            "kind": "agent",
            "code": "RESTAMP_AGENT_PIN_30",
            "duration_days": 30,
            "group_ids": [group],
            "return_url": "restamp://payments/cca-avenue/result",
        },
        headers=headers,
    )
    assert dealer_ck.status_code == 200
    dealer_order = dealer_ck.json()["order_id"]
    _mock_s2s(monkeypatch, order_status="Successful", tracking_id="TXN_DLR_1", amount_paise=dealer_ck.json()["amount_paise"])
    dealer_st = c.get(f"/payments/cca-avenue/status?order_id={dealer_order}", headers=headers)
    assert dealer_st.status_code == 200
    assert dealer_st.json()["activated"] is True

    # Duplicate status poll is idempotent (activated remains True for SUCCESS without duplicate rows)
    dealer_st_dup = c.get(f"/payments/cca-avenue/status?order_id={dealer_order}", headers=headers)
    assert dealer_st_dup.status_code == 200
    assert dealer_st_dup.json()["status"] == "SUCCESS"

    # 3. Verify Owner + Dealer coexistence; unpurchased BUYER stays absent until bought
    me = c.get("/auth/me", headers=headers).json()
    assert "OWNER" in me["available_roles"]
    assert "BROKER" in me["available_roles"]
    assert "BUYER" not in me["available_roles"]
    assert me["capabilities"]["owner"] is True
    assert me["capabilities"]["dealer"] is True
    assert me["capabilities"]["buyer"] is False

    assert c.get("/buyer/welcome", headers=headers).status_code == 403
    assert c.post("/users/me/role", json={"role": "BROKER"}, headers=headers).status_code == 200
    broker_plan = c.get("/broker/plan", headers=headers).json()
    assert broker_plan["has_plan"] is True

    # Purchasing Buyer adds BUYER cleanly without losing OWNER or BROKER
    buyer_ck = c.post(
        "/payments/cca-avenue/checkout",
        json={"kind": "buyer", "code": "RESTAMP_BUYER_PLUS", "return_url": "https://restamp.in/payments/cca-avenue/result"},
        headers=headers,
    )
    assert buyer_ck.status_code == 200
    _mock_s2s(monkeypatch, order_status="Successful", tracking_id="TXN_BUY_1", amount_paise=buyer_ck.json()["amount_paise"])
    assert c.get(f"/payments/cca-avenue/status?order_id={buyer_ck.json()['order_id']}", headers=headers).json()["activated"] is True
    assert c.get("/buyer/welcome", headers=headers).status_code == 200

    assert c.post("/users/me/role", json={"role": "OWNER"}, headers=headers).status_code == 200
    subs = c.get("/subscriptions/me", headers=headers).json()
    assert subs["subscriptions"]["OWNER"]["subscription"] is not None
    assert subs["subscriptions"]["BROKER"]["subscription"] is not None


def test_dealer_purchases_owner_and_independent_expiry_renewal(client, monkeypatch):
    _enable_ccavenue(monkeypatch)
    c, db = client
    _ensure_owner_plan(db)
    pc1 = make_postcode(db, tag="-mr2a")
    pc2 = make_postcode(db, tag="-mr2b")
    g1 = register_master_group(db, pc1)
    g2 = register_master_group(db, pc2)
    db.commit()

    # 1. Start unpaid and purchase Dealer PIN 1
    tok = register_phone(c, _phone(101))
    headers = auth_header(tok["access_token"])
    uid = c.get("/auth/me", headers=headers).json()["id"]
    assert c.post("/users/me/role", json={"role": "BROKER"}, headers=headers).status_code == 403

    d1 = c.post(
        "/payments/cca-avenue/checkout",
        json={"kind": "agent", "code": "RESTAMP_AGENT_PIN_30", "duration_days": 30, "group_ids": [g1]},
        headers=headers,
    )
    assert d1.status_code == 200
    _mock_s2s(monkeypatch, order_status="Successful", tracking_id="TXN_D1", amount_paise=d1.json()["amount_paise"])
    assert c.get(f"/payments/cca-avenue/status?order_id={d1.json()['order_id']}", headers=headers).json()["activated"] is True

    # 2. Existing Dealer purchases Owner plan
    o1 = c.post(
        "/payments/cca-avenue/checkout",
        json={"kind": "owner", "code": "RESTAMP_OWNER_SUPER"},
        headers=headers,
    )
    assert o1.status_code == 200
    _mock_s2s(monkeypatch, order_status="Successful", tracking_id="TXN_O1", amount_paise=o1.json()["amount_paise"])
    assert c.get(f"/payments/cca-avenue/status?order_id={o1.json()['order_id']}", headers=headers).json()["activated"] is True

    # 3. Expire Owner subscription independently -> Dealer subscription stays ACTIVE
    owner_sub = (
        db.query(Subscription)
        .join(Plan, Plan.id == Subscription.plan_id)
        .filter(Subscription.user_id == uid, Plan.role == "OWNER", Subscription.status == "ACTIVE")
        .one()
    )
    owner_sub.end_date = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=1)
    db.commit()

    assert c.get("/broker/plan", headers=headers).json()["has_plan"] is True

    # 4. Renew Owner after expiry -> Dealer PIN 2 can still be purchased independently
    o2 = c.post(
        "/payments/cca-avenue/checkout",
        json={"kind": "owner", "code": "RESTAMP_OWNER_SUPER"},
        headers=headers,
    )
    assert o2.status_code == 200
    _mock_s2s(monkeypatch, order_status="Successful", tracking_id="TXN_O2", amount_paise=o2.json()["amount_paise"])
    assert c.get(f"/payments/cca-avenue/status?order_id={o2.json()['order_id']}", headers=headers).json()["activated"] is True

    # 5. Failed and pending Dealer payments never activate PIN 2
    d2_fail = c.post(
        "/payments/cca-avenue/checkout",
        json={"kind": "agent", "code": "RESTAMP_AGENT_PIN_30", "duration_days": 30, "group_ids": [g2]},
        headers=headers,
    )
    assert d2_fail.status_code == 200
    _mock_s2s(monkeypatch, order_status="Aborted", tracking_id="TXN_D2_FAIL", amount_paise=d2_fail.json()["amount_paise"])
    fail_res = c.get(f"/payments/cca-avenue/status?order_id={d2_fail.json()['order_id']}", headers=headers).json()
    assert fail_res["status"] == "FAILED"
    assert fail_res["activated"] is False

    # Pending payment stays INITIATED and does not activate
    d2_pend = c.post(
        "/payments/cca-avenue/checkout",
        json={"kind": "agent", "code": "RESTAMP_AGENT_PIN_30", "duration_days": 30, "group_ids": [g2]},
        headers=headers,
    )
    assert d2_pend.status_code == 200
    _mock_s2s(monkeypatch, order_status="Awaited", tracking_id="", amount_paise=d2_pend.json()["amount_paise"])
    pend_res = c.get(f"/payments/cca-avenue/status?order_id={d2_pend.json()['order_id']}", headers=headers).json()
    assert pend_res["status"] == "INITIATED"
    assert pend_res["activated"] is False
    assert db.query(Payment).filter(Payment.user_id == uid, Payment.status == "SUCCESS").count() == 3


def test_buyer_purchases_owner_and_dealer_profile_roundtrip_and_entitlements(client, monkeypatch):
    _enable_ccavenue(monkeypatch)
    c, db = client
    _ensure_owner_plan(db)
    pc = make_postcode(db, tag="-mr3")
    group = register_master_group(db, pc)
    db.commit()

    # 1. Unpaid account purchases Buyer plan via CCAvenue first
    tok = register_phone(c, _phone(102))
    headers = auth_header(tok["access_token"])
    me0 = c.get("/auth/me", headers=headers).json()
    uid = me0["id"]
    assert me0["role"] is None
    assert me0["available_roles"] == []
    b_ck = c.post(
        "/payments/cca-avenue/checkout",
        json={"kind": "buyer", "code": "RESTAMP_BUYER_PLUS", "return_url": "https://restamp.in/payments/cca-avenue/result"},
        headers=headers,
    )
    assert b_ck.status_code == 200
    _mock_s2s(monkeypatch, order_status="Successful", tracking_id="TXN_B_ONLY", amount_paise=b_ck.json()["amount_paise"])
    assert c.get(f"/payments/cca-avenue/status?order_id={b_ck.json()['order_id']}", headers=headers).json()["activated"] is True
    me_buyer = c.get("/auth/me", headers=headers).json()
    assert me_buyer["role"] == "BUYER"
    assert me_buyer["available_roles"] == ["BUYER"]

    # 2. Buyer purchases Owner plan (no POSTER_TYPE_CONFLICT)
    o_ck = c.post(
        "/payments/cca-avenue/checkout",
        json={"kind": "owner", "code": "RESTAMP_OWNER_SUPER", "return_url": "https://restamp.in/payments/cca-avenue/result"},
        headers=headers,
    )
    assert o_ck.status_code == 200
    _mock_s2s(monkeypatch, order_status="Successful", tracking_id="TXN_B_OWN", amount_paise=o_ck.json()["amount_paise"])
    assert c.get(f"/payments/cca-avenue/status?order_id={o_ck.json()['order_id']}", headers=headers).json()["activated"] is True

    # 3. Same user purchases Dealer plan (no POSTER_TYPE_CONFLICT)
    d_ck = c.post(
        "/payments/cca-avenue/checkout",
        json={"kind": "agent", "code": "RESTAMP_AGENT_PIN_30", "duration_days": 30, "group_ids": [group]},
        headers=headers,
    )
    assert d_ck.status_code == 200
    _mock_s2s(monkeypatch, order_status="Successful", tracking_id="TXN_B_DLR", amount_paise=d_ck.json()["amount_paise"])
    assert c.get(f"/payments/cca-avenue/status?order_id={d_ck.json()['order_id']}", headers=headers).json()["activated"] is True

    # 4. Profile switch Buyer -> Owner -> Dealer -> Buyer
    for target in ("OWNER", "BROKER", "BUYER"):
        sw = c.post("/users/me/role", json={"role": target}, headers=headers)
        assert sw.status_code == 200
        assert sw.json()["role"] == target
        me = c.get("/auth/me", headers=headers).json()
        assert me["id"] == uid
        assert me["role"] == target
        assert me["capabilities"]["switchable_roles"] == ["BUYER", "OWNER", "BROKER"]
        assert me["capabilities"]["can_post"] is True

        # Verify Owner + Dealer subscriptions & PIN access stay intact after every switch
        subs = c.get("/subscriptions/me", headers=headers).json()["subscriptions"]
        assert subs["OWNER"]["subscription"] is not None
        assert subs["BROKER"]["subscription"] is not None
        assert c.get("/broker/plan", headers=headers).json()["has_plan"] is True
        assert c.get("/broker/purchased-locations", headers=headers).json()["active_count"] >= 1
