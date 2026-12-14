"""End-to-end backend verification for onboarding, payment-gated role entitlements,
returning-user login routing, cross-role purchases, Profile Switch Role, and
backfilled existing-user preservation (Scenarios A-L).
"""
from __future__ import annotations

import re

from sqlalchemy import text

from app.config import settings
from app.models import Payment, Plan, Subscription, User, UserCurrentRole, UserRole
from app.services import cca_avenue as cca_svc, email_providers
from app.services.email_providers import MemoryProvider
from tests.conftest import auth_header, make_postcode, register_master_group
from tests.test_email import _run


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
    monkeypatch.setattr(settings, "CCAVENUE_RETURN_ALLOWLIST", "https://restamp.in,restamp://payments/cca-avenue/result")


def _email_login(c, session, email: str, mail: MemoryProvider) -> dict:
    email_providers.set_provider_for_tests(mail)
    req = c.post("/auth/email/otp/request", json={"email": email})
    assert req.status_code == 200, req.text
    _run(session)
    msg, _ = mail.sent[-1]
    code = re.search(r"\b(\d{6})\b", msg.text).group(1)
    ver = c.post("/auth/email/otp/verify", json={"email": email, "code": code})
    assert ver.status_code == 200, ver.text
    return ver.json()


def _ensure_owner_plan(db) -> Plan:
    row = db.query(Plan).filter(Plan.code == "RESTAMP_OWNER_SUPER").first()
    if row is None:
        row = Plan(
            code="RESTAMP_OWNER_SUPER",
            name="Owner Super",
            description="Owner Super",
            price_paise=99900,
            duration_days=45,
            listing_limit=3,
            status="ACTIVE",
            visible=True,
            role="OWNER",
        )
        db.add(row)
    else:
        row.status = "ACTIVE"
        row.visible = True
        row.archived_at = None
    db.flush()
    return row


def _mock_s2s(monkeypatch, *, order_status: str, tracking_id: str, amount_paise: int):
    async def _fake(order_id: str) -> dict:
        return {
            "order_status": order_status,
            "reference_no": tracking_id,
            "order_amt": f"{amount_paise / 100:.2f}",
            "order_currncy": "INR",
            "order_no": order_id,
        }

    monkeypatch.setattr(cca_svc, "fetch_order_status", _fake)


def test_scenarios_a_through_l_onboarding_payments_and_role_switching(client, monkeypatch):
    _enable_ccavenue(monkeypatch)
    c, db = client
    _ensure_owner_plan(db)
    pc = make_postcode(db, tag="-e2e-pin")
    group_id = register_master_group(db, pc)
    db.commit()

    mail = MemoryProvider()
    try:
        # Scenario H: New user selects OWNER -> abandons payment -> role NOT granted
        tok0 = _email_login(c, db, "e2e.owner.journey@example.com", mail)
        h = auth_header(tok0["access_token"])
        reg = c.post(
            "/auth/complete-registration",
            headers=h,
            json={
                "display_name": "Ananya Investor",
                "email": "e2e.owner.journey@example.com",
                "phone": "+919840099001",
                "role": "OWNER",
            },
        )
        assert reg.status_code == 200, reg.text
        reg_me = reg.json()
        uid = reg_me["id"]
        assert reg_me["profile_completed"] is True
        assert reg_me["available_roles"] == []
        assert reg_me["role"] is None
        assert reg_me["pending_role"] == "OWNER"
        assert db.get(User, uid).poster_type is None

        # Checkout initiation alone grants NO role
        owner_ck_abandoned = c.post(
            "/payments/cca-avenue/checkout",
            json={"kind": "owner", "code": "RESTAMP_OWNER_SUPER", "return_url": "https://restamp.in/payments/cca-avenue/result"},
            headers=h,
        )
        assert owner_ck_abandoned.status_code == 200
        assert c.get("/auth/me", headers=h).json()["available_roles"] == []

        # Scenario I: Unpurchased role APIs and mode switching are rejected (403),
        # while public listings stay accessible without a paid Buyer plan.
        assert c.post("/users/me/role", json={"role": "OWNER"}, headers=h).status_code == 403
        assert c.post("/users/me/role", json={"role": "BUYER"}, headers=h).status_code == 403
        assert c.post("/users/me/role", json={"role": "BROKER"}, headers=h).status_code == 403
        assert c.get("/owner/vault", headers=h).status_code == 403
        assert c.get("/broker/dashboard", headers=h).status_code == 403
        assert c.get("/buyer/welcome", headers=h).status_code == 403
        assert c.get("/buyer/listings", headers=h).status_code == 200
        assert c.get("/buyer/saved", headers=h).status_code == 200

        # Scenario G: Failed payment does NOT grant OWNER role
        _mock_s2s(monkeypatch, order_status="Aborted", tracking_id="TXN_FAIL_1", amount_paise=owner_ck_abandoned.json()["amount_paise"])
        fail_st = c.get(f"/payments/cca-avenue/status?order_id={owner_ck_abandoned.json()['order_id']}", headers=h)
        assert fail_st.status_code == 200
        assert fail_st.json()["status"] == "FAILED"
        assert fail_st.json()["activated"] is False
        assert c.get("/auth/me", headers=h).json()["available_roles"] == []

        # Scenario A: Verified CCAvenue Owner payment grants OWNER & activates dashboard role
        owner_ck = c.post(
            "/payments/cca-avenue/checkout",
            json={"kind": "owner", "code": "RESTAMP_OWNER_SUPER", "return_url": "https://restamp.in/payments/cca-avenue/result"},
            headers=h,
        )
        assert owner_ck.status_code == 200
        _mock_s2s(monkeypatch, order_status="Successful", tracking_id="TXN_OWN_E2E", amount_paise=owner_ck.json()["amount_paise"])
        ok_st = c.get(f"/payments/cca-avenue/status?order_id={owner_ck.json()['order_id']}", headers=h)
        assert ok_st.status_code == 200
        assert ok_st.json()["status"] == "SUCCESS"
        assert ok_st.json()["activated"] is True

        me_owner = c.get("/auth/me", headers=h).json()
        assert me_owner["id"] == uid
        assert me_owner["available_roles"] == ["OWNER"]
        assert me_owner["role"] == "OWNER"
        assert me_owner["pending_role"] is None
        assert me_owner["capabilities"]["switchable_roles"] == ["OWNER"]
        assert me_owner["capabilities"]["buyer"] is False
        assert c.get("/owner/vault", headers=h).status_code == 200
        assert c.get("/buyer/welcome", headers=h).status_code == 403
        assert c.get("/broker/dashboard", headers=h).status_code == 403

        # Scenario B: Returning login goes straight to OWNER (no onboarding or empty roles)
        assert c.post("/auth/logout", headers=h).status_code == 204
        db.execute(
            text("UPDATE email_verification_codes SET created_at = created_at - INTERVAL 65 SECOND WHERE email = :e"),
            {"e": "e2e.owner.journey@example.com"},
        )
        db.flush()
        tok1 = _email_login(c, db, "e2e.owner.journey@example.com", mail)
        h1 = auth_header(tok1["access_token"])
        assert tok1["user_id"] == uid
        assert tok1["profile_completed"] is True
        assert tok1["available_roles"] == ["OWNER"]
        assert tok1["role"] == "OWNER"
        assert tok1["pending_role"] is None

        # Scenario C: Existing Owner purchases Buyer plan -> Buyer added to Switch Role
        buyer_ck = c.post(
            "/payments/cca-avenue/checkout",
            json={"kind": "buyer", "code": "RESTAMP_BUYER_PLUS", "return_url": "https://restamp.in/payments/cca-avenue/result"},
            headers=h1,
        )
        assert buyer_ck.status_code == 200
        _mock_s2s(monkeypatch, order_status="Successful", tracking_id="TXN_BUY_E2E", amount_paise=buyer_ck.json()["amount_paise"])
        assert c.get(f"/payments/cca-avenue/status?order_id={buyer_ck.json()['order_id']}", headers=h1).json()["activated"] is True
        me_ob = c.get("/auth/me", headers=h1).json()
        assert me_ob["available_roles"] == ["BUYER", "OWNER"]
        assert me_ob["capabilities"]["switchable_roles"] == ["BUYER", "OWNER"]

        # Scenario D + J + L: Owner <-> Buyer switching preserves user_id, session & subscriptions
        for r_target in ("OWNER", "BUYER", "OWNER"):
            sw = c.post("/users/me/role", json={"role": r_target}, headers=h1)
            assert sw.status_code == 200
            assert sw.json()["role"] == r_target
            me_chk = c.get("/auth/me", headers=h1).json()
            assert me_chk["id"] == uid
            assert me_chk["role"] == r_target
            assert c.get("/subscriptions/me", headers=h1).json()["subscriptions"]["OWNER"]["subscription"] is not None

        # Scenario E: Purchase Dealer PIN -> BROKER added to Switch Role
        dlr_ck = c.post(
            "/payments/cca-avenue/checkout",
            json={
                "kind": "agent",
                "code": "RESTAMP_AGENT_PIN_30",
                "duration_days": 30,
                "group_ids": [group_id],
                "return_url": "https://restamp.in/payments/cca-avenue/result",
            },
            headers=h1,
        )
        assert dlr_ck.status_code == 200
        _mock_s2s(monkeypatch, order_status="Successful", tracking_id="TXN_DLR_E2E", amount_paise=dlr_ck.json()["amount_paise"])
        assert c.get(f"/payments/cca-avenue/status?order_id={dlr_ck.json()['order_id']}", headers=h1).json()["activated"] is True

        # Scenario F + J + L: Switch freely across all 3 roles with same user_id & tokens
        me_all = c.get("/auth/me", headers=h1).json()
        assert me_all["available_roles"] == ["BUYER", "OWNER", "BROKER"]
        assert me_all["capabilities"]["switchable_roles"] == ["BUYER", "OWNER", "BROKER"]
        for r_target in ("OWNER", "BUYER", "BROKER"):
            assert c.post("/users/me/role", json={"role": r_target}, headers=h1).status_code == 200
            me_ref = c.get("/auth/me", headers=h1).json()
            assert me_ref["id"] == uid
            assert me_ref["role"] == r_target
        assert c.get("/broker/plan", headers=h1).json()["has_plan"] is True
        assert db.query(Payment).filter(Payment.user_id == uid, Payment.status == "SUCCESS").count() == 3
    finally:
        email_providers.set_provider_for_tests(None)


def test_existing_backfilled_users_retain_roles(client):
    c, db = client
    mail = MemoryProvider()
    email_providers.set_provider_for_tests(mail)
    try:
        tok = _email_login(c, db, "backfilled.user@example.com", mail)
        uid = tok["user_id"]
        user = db.get(User, uid)
        user.display_name = "Legacy Buyer Owner"
        db.add(UserRole(user_id=uid, role="BUYER", source="BACKFILL"))
        db.add(UserRole(user_id=uid, role="OWNER", source="BACKFILL"))
        db.add(UserCurrentRole(user_id=uid, role="OWNER"))
        db.commit()

        me = c.get("/auth/me", headers=auth_header(tok["access_token"])).json()
        assert me["available_roles"] == ["BUYER", "OWNER"]
        assert me["role"] == "OWNER"
        assert me["pending_role"] is None

        # GET /users/me/role must return role=None without ValidationError for unentitled users
        tok_u = _email_login(c, db, "unentitled.role@example.com", mail)
        me_role = c.get("/users/me/role", headers=auth_header(tok_u["access_token"]))
        assert me_role.status_code == 200, me_role.text
        assert me_role.json()["role"] is None
    finally:
        email_providers.set_provider_for_tests(None)


def test_phase2_expiry_isolation_all_7_role_combinations_and_historical_sources(client):
    """Verify:
    - Expired Owner subscription blocks posting (402) with free_allowance=0, keeps OWNER switchable.
    - Single-role expiry leaves other roles intact; role switch never alters subscriptions.
    - All 7 role combinations (BUYER, OWNER, BROKER, +pairs, +triple) are accepted cleanly.
    - Historical user_roles sources (BACKFILL, PAYMENT, SUBSCRIPTION, ADMIN, TRIAL) grant roles;
      REGISTRATION rows never do.
    """
    from app.services import users_roles
    from tests.conftest import fresh_pincode

    c, db = client
    mail = MemoryProvider()
    email_providers.set_provider_for_tests(mail)
    try:
        owner_plan = _ensure_owner_plan(db)
        dealer_plan = db.query(Plan).filter(Plan.code == "RESTAMP_AGENT_STARTER").first()
        if dealer_plan is None:
            dealer_plan = Plan(code="RESTAMP_AGENT_STARTER", role="BROKER", name="Dealer Starter",
                               price_paise=299900, duration_days=30, location_limit=5, status="ACTIVE", visible=True)
            db.add(dealer_plan)
            db.flush()

        # 1. All 7 non-empty combinations of (BUYER, OWNER, BROKER) + historical sources
        sources = ["BACKFILL", "PAYMENT", "SUBSCRIPTION", "ADMIN", "TRIAL"]
        combos = [
            ("BUYER",),
            ("OWNER",),
            ("BROKER",),
            ("BUYER", "OWNER"),
            ("BUYER", "BROKER"),
            ("OWNER", "BROKER"),
            ("BUYER", "OWNER", "BROKER"),
        ]
        for idx, combo in enumerate(combos):
            tok = _email_login(c, db, f"combo.{idx}@example.com", mail)
            uid = tok["user_id"]
            user = db.get(User, uid)
            user.display_name = f"Combo User {idx}"
            for j, r in enumerate(combo):
                db.add(UserRole(user_id=uid, role=r, source=sources[(idx + j) % len(sources)]))
            # A provisional REGISTRATION row for another role must NOT grant entitlement
            for ungranted in ("BUYER", "OWNER", "BROKER"):
                if ungranted not in combo:
                    db.add(UserRole(user_id=uid, role=ungranted, source="REGISTRATION"))
            db.flush()
            me = c.get("/auth/me", headers=auth_header(tok["access_token"])).json()
            assert sorted(me["available_roles"]) == sorted(combo)
            assert sorted(me["capabilities"]["switchable_roles"]) == sorted(combo)

        # 2. Expired OWNER sub blocks paid ops while preserving active BROKER sub and Switch Role
        db.execute(text("UPDATE free_plan_allowances SET allowance_limit=0 WHERE role='OWNER'"))
        db.flush()
        tok = _email_login(c, db, "expiry.isolation@example.com", mail)
        uid = tok["user_id"]
        h = auth_header(tok["access_token"])
        db.get(User, uid).display_name = "Expiry Isolation User"
        for r in ("BUYER", "OWNER", "BROKER"):
            users_roles.grant_role(db, uid, r, source="PAYMENT")

        # Seed expired OWNER sub and active BROKER sub
        from datetime import datetime, timedelta, timezone
        now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
        p_ow = Payment(user_id=uid, provider="CCAVENUE", provider_payment_id="EXP-OW-1",
                       amount_paise=99900, currency="INR", status="SUCCESS", plan_id=owner_plan.id,
                       idempotency_key="exp-ow-1")
        p_br = Payment(user_id=uid, provider="CCAVENUE", provider_payment_id="ACT-BR-1",
                       amount_paise=299900, currency="INR", status="SUCCESS", plan_id=dealer_plan.id,
                       idempotency_key="act-br-1")
        db.add_all([p_ow, p_br])
        db.flush()
        sub_ow = Subscription(user_id=uid, plan_id=owner_plan.id, payment_id=p_ow.id,
                              status="ACTIVE", start_date=now - timedelta(days=40), end_date=now - timedelta(days=1))
        sub_br = Subscription(user_id=uid, plan_id=dealer_plan.id, payment_id=p_br.id,
                              status="ACTIVE", start_date=now - timedelta(days=1), end_date=now + timedelta(days=29))
        db.add_all([sub_ow, sub_br])
        db.flush()

        # Expired Owner blocks posting (402) while Switch Role still exposes all 3 roles
        assert c.post("/users/me/role", json={"role": "OWNER"}, headers=h).status_code == 200
        post_res = c.post("/owner/listings", headers=h, json={
            "latitude": 13.0827, "longitude": 80.2707, "title": "Blocked Expired",
            "transaction_type": "BUY", "property_type": "APARTMENT",
            "price_rupees": 5000000, "locality": "Adyar", "city": "Chennai", "pincode": fresh_pincode(c),
        })
        assert post_res.status_code == 402 and post_res.json()["detail"]["code"] == "POSTER_PLAN_REQUIRED"

        # Switch OWNER -> BROKER -> BUYER -> OWNER never modifies subscriptions
        for r in ("BROKER", "BUYER", "OWNER"):
            assert c.post("/users/me/role", json={"role": r}, headers=h).status_code == 200
        db.refresh(sub_ow)
        db.refresh(sub_br)
        assert sub_ow.end_date < now
        assert sub_br.status == "ACTIVE" and sub_br.end_date > now
        assert sorted(c.get("/auth/me", headers=h).json()["available_roles"]) == ["BROKER", "BUYER", "OWNER"]
    finally:
        email_providers.set_provider_for_tests(None)
