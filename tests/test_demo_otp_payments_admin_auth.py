"""Focused Phase 5 tests for:
1. Controlled Server Demo OTP (allowlists, DEMO tagging, expiry, attempts, rate limits, admin refusal, disabled 503).
2. Controlled Server Demo Payments (Owner/Buyer/Dealer PIN, idempotency, allowlist, Razorpay disabled, webhook isolation, existing plans preserved).
3. Dedicated Secure Admin Authentication (scrypt login, admin-scoped JWTs, customer JWT rejection across all envs, lockout/rate limits, audit logs, CLI bootstrap).

Runs exclusively inside rolled-back transactions against disposable restamp_test.
"""
from __future__ import annotations

import importlib.util
import json
import logging
import pathlib
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, func, select, text

from app import config as config_module
from app import db as db_module
from app.db import engine
from app.models import AdminAccount, AdminCredential, AuditLog, Payment, Plan, Subscription, User
from app.services import admin_auth as admin_auth_svc
from app.services import demo_otp as demo_otp_svc
from app.services import payments as payments_svc
from tests.conftest import auth_header, mint_admin_headers, register_phone
from tests.test_location_master import _by_pin, _link, master  # noqa: F401

_SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "bootstrap_admin.py"
_spec = importlib.util.spec_from_file_location("bootstrap_admin_prod_test", _SCRIPT)
bootstrap = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bootstrap)

STRONG_JWT = "z" * 40
TESTER_PHONE = "+919876500111"
OTHER_PHONE = "+919876500222"
ADMIN_PHONE = "+919876500333"
TESTER_IP = "203.0.113.42"
OTHER_IP = "198.51.100.77"
ADMIN_PASS = "StrongAdm1n!2026"


def _set_prod(monkeypatch, **overrides):
    s = config_module.settings
    vals = dict(
        ENV="production",
        JWT_SECRET=STRONG_JWT,
        GOOGLE_DEV_MODE=False,
        GOOGLE_ENABLED=False,
        GOOGLE_CLIENT_ID="",
        CORS_ORIGINS="https://restamp.in",
        PRODUCTION_FIXED_OTP="0",
        DEMO_OTP_ENABLED="0",
        DEMO_OTP_PHONES="",
        DEMO_OTP_ALLOWED_CIDRS="",
        DEMO_PAYMENT_ENABLED="0",
        DEMO_PAYMENT_PHONES="",
        DEMO_PAYMENT_USER_IDS="",
        PAYMENT_PROVIDER="none",
        RAZORPAY_KEY_ID="",
        RAZORPAY_KEY_SECRET="",
        RAZORPAY_WEBHOOK_SECRET="",
        FORWARDED_IP_TRUSTED=True,
    )
    vals.update(overrides)
    for k, v in vals.items():
        monkeypatch.setattr(s, k, v)


def _create_admin_with_creds(c, session, *, phone=ADMIN_PHONE, username=admin_auth_svc.AUTHORIZED_ADMIN_EMAIL, password=ADMIN_PASS, role="SUPER_ADMIN"):
    tok = register_phone(c, phone)
    uid = tok["user_id"]
    session.execute(
        text("DELETE FROM admin_credentials WHERE username = :un AND user_id != :u"),
        {"un": username.strip().lower(), "u": uid},
    )
    session.execute(
        text("INSERT INTO admin_accounts (user_id, admin_role) VALUES (:u, :r)"),
        {"u": uid, "r": role},
    )
    session.flush()
    admin_auth_svc.set_admin_credentials(
        session,
        actor_admin_id=None,
        target_user_id=uid,
        username=username,
        password=password,
    )
    session.commit()
    return uid, tok


# =============================================================================
# 1. CONTROLLED SERVER DEMO OTP
# =============================================================================

def test_demo_otp_disabled_in_production_returns_503(client, monkeypatch):
    c, _ = client
    _set_prod(monkeypatch, DEMO_OTP_ENABLED="0", DEMO_OTP_PHONES=TESTER_PHONE)
    req = c.post("/auth/otp/request", json={"phone": TESTER_PHONE}, headers={"X-Forwarded-For": TESTER_IP})
    assert req.status_code == 503
    assert "debug_code" not in req.text and "demo_otp" not in req.text
    ver = c.post("/auth/otp/verify", json={"phone": TESTER_PHONE, "code": "349086"})
    assert ver.status_code == 401


@pytest.mark.parametrize("bad_flag", ["", "0", "true", "yes", "on", " 1", "2"])
def test_demo_otp_requires_exact_1_flag(client, monkeypatch, bad_flag):
    c, _ = client
    _set_prod(monkeypatch, DEMO_OTP_ENABLED=bad_flag, DEMO_OTP_PHONES=TESTER_PHONE)
    assert c.post("/auth/otp/request", json={"phone": TESTER_PHONE}).status_code == 503


def test_demo_otp_approved_tester_phone_and_cidr_login_and_single_use(client, monkeypatch, caplog):
    c, _ = client
    _set_prod(
        monkeypatch,
        DEMO_OTP_ENABLED="1",
        DEMO_OTP_PHONES=TESTER_PHONE,
        DEMO_OTP_ALLOWED_CIDRS="203.0.113.0/24",
    )
    with caplog.at_level(logging.DEBUG, logger="restamp"):
        r = c.post(
            "/auth/otp/request",
            json={"phone": TESTER_PHONE},
            headers={"X-Forwarded-For": TESTER_IP},
        )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["demo_mode"] is True
    assert body["demo_label"] == "DEMO"
    assert "DEMO" in body["message"]
    code = body["demo_otp"]
    assert body["debug_code"] == code
    assert len(code) == 6 and code.isdigit()
    assert body["expires_in_seconds"] == 300
    # OTP code must never appear in logs
    assert code not in caplog.text

    # Unapproved IP rejected even for approved phone
    bad_ip = c.post(
        "/auth/otp/request",
        json={"phone": TESTER_PHONE},
        headers={"X-Forwarded-For": OTHER_IP},
    )
    assert bad_ip.status_code == 403

    # Unapproved phone rejected even from approved IP
    bad_phone = c.post(
        "/auth/otp/request",
        json={"phone": OTHER_PHONE},
        headers={"X-Forwarded-For": TESTER_IP},
    )
    assert bad_phone.status_code == 403

    # Fixed testing code must NOT bypass Demo OTP
    if code != "349086":
        assert c.post(
            "/auth/otp/verify",
            json={"phone": TESTER_PHONE, "code": "349086"},
            headers={"X-Forwarded-For": TESTER_IP},
        ).status_code == 401

    # Valid code authenticates and issues demo_otp token
    ok = c.post(
        "/auth/otp/verify",
        json={"phone": TESTER_PHONE, "code": code},
        headers={"X-Forwarded-For": TESTER_IP},
    )
    assert ok.status_code == 200, ok.text
    tok = ok.json()
    assert tok["access_token"] and tok["user_id"] > 0

    # Single-use: replay of consumed code fails
    replay = c.post(
        "/auth/otp/verify",
        json={"phone": TESTER_PHONE, "code": code},
        headers={"X-Forwarded-For": TESTER_IP},
    )
    assert replay.status_code == 401


def test_demo_otp_empty_allowlist_fails_closed(client, monkeypatch):
    c, _ = client
    _set_prod(monkeypatch, DEMO_OTP_ENABLED="1", DEMO_OTP_PHONES="", DEMO_OTP_ALLOWED_CIDRS="")
    r = c.post("/auth/otp/request", json={"phone": TESTER_PHONE}, headers={"X-Forwarded-For": TESTER_IP})
    assert r.status_code == 403


def test_demo_otp_refuses_admin_accounts(client, monkeypatch):
    c, session = client
    _create_admin_with_creds(c, session, phone=ADMIN_PHONE)
    _set_prod(
        monkeypatch,
        DEMO_OTP_ENABLED="1",
        DEMO_OTP_PHONES=ADMIN_PHONE,
        DEMO_OTP_ALLOWED_CIDRS="203.0.113.0/24",
    )
    r = c.post("/auth/otp/request", json={"phone": ADMIN_PHONE}, headers={"X-Forwarded-For": TESTER_IP})
    assert r.status_code == 403
    assert "demo_otp" not in r.text and "debug_code" not in r.text
    v = c.post("/auth/otp/verify", json={"phone": ADMIN_PHONE, "code": "123456"}, headers={"X-Forwarded-For": TESTER_IP})
    assert v.status_code == 401


def test_demo_otp_expiry_and_attempt_limit_and_rate_limits(client, monkeypatch):
    c, _ = client
    clock = {"now": datetime(2031, 5, 1, 10, 0, 0)}
    monkeypatch.setattr(demo_otp_svc, "_now", lambda: clock["now"])
    _set_prod(
        monkeypatch,
        DEMO_OTP_ENABLED="1",
        DEMO_OTP_PHONES=TESTER_PHONE,
        DEMO_OTP_TTL_SECONDS=120,
        DEMO_OTP_MAX_VERIFY_ATTEMPTS=2,
        DEMO_OTP_REQ_PER_PHONE_HOUR=2,
        DEMO_OTP_REQ_PER_IP_HOUR=20,
        DEMO_OTP_VERIFY_PER_IP_HOUR=30,
    )
    r1 = c.post("/auth/otp/request", json={"phone": TESTER_PHONE}, headers={"X-Forwarded-For": TESTER_IP})
    assert r1.status_code == 200
    code1 = r1.json()["demo_otp"]

    # Expire challenge
    clock["now"] = clock["now"] + timedelta(seconds=121)
    assert c.post("/auth/otp/verify", json={"phone": TESTER_PHONE, "code": code1}, headers={"X-Forwarded-For": TESTER_IP}).status_code == 401

    # Request 2 (still within hourly cap of 2)
    r2 = c.post("/auth/otp/request", json={"phone": TESTER_PHONE}, headers={"X-Forwarded-For": TESTER_IP})
    assert r2.status_code == 200
    code2 = r2.json()["demo_otp"]
    wrong = "000000" if code2 != "000000" else "111111"

    # Exhaust 2 verification attempts -> correct code must then fail
    assert c.post("/auth/otp/verify", json={"phone": TESTER_PHONE, "code": wrong}, headers={"X-Forwarded-For": TESTER_IP}).status_code == 401
    assert c.post("/auth/otp/verify", json={"phone": TESTER_PHONE, "code": wrong}, headers={"X-Forwarded-For": TESTER_IP}).status_code == 401
    assert c.post("/auth/otp/verify", json={"phone": TESTER_PHONE, "code": code2}, headers={"X-Forwarded-For": TESTER_IP}).status_code == 401

    # 3rd request within 1h trips per-phone rate limit
    r3 = c.post("/auth/otp/request", json={"phone": TESTER_PHONE}, headers={"X-Forwarded-For": TESTER_IP})
    assert r3.status_code == 429 and int(r3.headers["Retry-After"]) > 0


# =============================================================================
# 2. CONTROLLED SERVER DEMO PAYMENT MODE
# =============================================================================

def _seed_owner_plan(session) -> Plan:
    plan = session.query(Plan).filter(Plan.role == "OWNER", Plan.status == "ACTIVE", Plan.visible.is_(True), Plan.archived_at.is_(None)).first()
    if plan is not None:
        return plan
    plan = Plan(
        code="TEST_DEMO_OWNER_3",
        name="Test Owner Demo",
        description="Up to 3 properties",
        price_paise=99900,
        duration_days=45,
        status="ACTIVE",
        role="OWNER",
        listing_limit=3,
        visible=True,
    )
    session.add(plan)
    session.flush()
    return plan


def _seed_buyer_credit_plan(session) -> Plan:
    plan = session.query(Plan).filter(Plan.code == "RESTAMP_BUYER_PLUS").first()
    if plan is not None:
        return plan
    plan = Plan(
        code="RESTAMP_BUYER_PLUS",
        name="RESTAMP PLUS",
        description="Up to 10 leads",
        price_paise=149900,
        duration_days=30,
        status="ACTIVE",
        role="BUYER",
        lead_limit=10,
        visible=True,
    )
    session.add(plan)
    session.flush()
    return plan


def test_demo_payment_owner_buyer_dealer_idempotency_and_isolation(master, monkeypatch):
    c, session, _ = master
    pins = _by_pin(c)
    _link(session, "600008", "600009")

    owner_tok = register_phone(c, "+919876501001")
    buyer_tok = register_phone(c, "+919876501002")
    dealer_tok = register_phone(c, "+919876501003")
    outsider_tok = register_phone(c, "+919876501999")

    oh = auth_header(owner_tok["access_token"])
    bh = auth_header(buyer_tok["access_token"])
    dh = auth_header(dealer_tok["access_token"])
    xh = auth_header(outsider_tok["access_token"])

    assert c.post("/users/me/role", json={"role": "OWNER"}, headers=oh).status_code == 200
    assert c.post("/users/me/role", json={"role": "BROKER"}, headers=dh).status_code == 200

    owner_plan = _seed_owner_plan(session)
    buyer_plan = _seed_buyer_credit_plan(session)
    session.commit()

    # Disabled in production fails closed (keep test client JWT_SECRET for existing tokens)
    _set_prod(
        monkeypatch,
        JWT_SECRET=config_module.settings.JWT_SECRET,
        DEMO_PAYMENT_ENABLED="0",
        DEMO_PAYMENT_PHONES="+919876501001,+919876501002,+919876501003",
    )
    assert c.post("/subscriptions/bypass", json={"plan_code": owner_plan.code, "idempotency_key": "o-off"}, headers=oh).status_code == 403
    assert c.post("/subscriptions/bypass/dealer-pins", json={"group_ids": [pins["600008"]["id"]], "duration_days": 30}, headers=dh).status_code == 403

    # Enabled in production with Razorpay env vars also set: Razorpay MUST stay disabled
    _set_prod(
        monkeypatch,
        JWT_SECRET=config_module.settings.JWT_SECRET,
        DEMO_PAYMENT_ENABLED="1",
        DEMO_PAYMENT_PHONES="+919876501001,+919876501002,+919876501003",
        PAYMENT_PROVIDER="razorpay",
        RAZORPAY_KEY_ID="rzp_test_key",
        RAZORPAY_KEY_SECRET="rzp_test_secret",
        RAZORPAY_WEBHOOK_SECRET="rzp_webhook_secret",
    )
    assert payments_svc.configured() is False
    cfg = c.get("/payments/config", headers=oh).json()
    assert cfg["provider"] == "none" and cfg["demo_mode"] is True and cfg["bypass_enabled"] is True
    assert c.post("/payments/checkout", json={"kind": "buyer", "code": buyer_plan.code}, headers=bh).status_code == 503
    assert c.post("/payments/webhook", content=b"{}").status_code == 503

    # Unapproved user rejected
    assert c.get("/payments/config", headers=xh).json()["bypass_enabled"] is False
    assert c.post("/subscriptions/bypass", json={"plan_code": buyer_plan.code, "idempotency_key": "x1"}, headers=xh).status_code == 403

    # 1. Owner plan via Demo Payment
    ro1 = c.post("/subscriptions/bypass", json={"plan_code": owner_plan.code, "idempotency_key": "owner-k1"}, headers=oh)
    assert ro1.status_code == 200, ro1.text
    bo1 = ro1.json()
    assert bo1["demo_mode"] is True
    assert bo1["payment_provider"] == "DEMO"
    assert bo1["payment_verified"] is False
    assert bo1["source"] == "DEMO"
    assert bo1["transaction_id"].startswith("DEMO-PAY-")
    assert bo1["plan"]["listing_limit"] == owner_plan.listing_limit
    # Existing active Owner plan with remaining credits blocks another purchase (409)
    ro_dup = c.post("/subscriptions/bypass", json={"plan_code": owner_plan.code, "idempotency_key": "owner-k2"}, headers=oh)
    assert ro_dup.status_code == 409
    # Replay same idempotency_key returns original purchase idempotently
    ro_rep = c.post("/subscriptions/bypass", json={"plan_code": owner_plan.code, "idempotency_key": "owner-k1"}, headers=oh)
    assert ro_rep.status_code == 200 and ro_rep.json()["already_active"] is True

    # 2. Buyer plan via Demo Payment (credits + idempotency + pre-existing credits intact)
    rb1 = c.post("/subscriptions/bypass", json={"plan_code": buyer_plan.code, "idempotency_key": "buyer-k1"}, headers=bh)
    assert rb1.status_code == 200, rb1.text
    bb1 = rb1.json()
    assert bb1["demo_mode"] is True and bb1["payment_provider"] == "DEMO"
    assert bb1["transaction_id"].startswith("DEMO-PAY-")
    assert bb1["credits_added"] == buyer_plan.lead_limit
    assert bb1["credit_balance"] == buyer_plan.lead_limit
    rb_rep = c.post("/subscriptions/bypass", json={"plan_code": buyer_plan.code, "idempotency_key": "buyer-k1"}, headers=bh)
    assert rb_rep.status_code == 200 and rb_rep.json()["already_active"] is True and rb_rep.json()["credits_added"] == 0
    assert rb_rep.json()["credit_balance"] == buyer_plan.lead_limit

    # 3. Dealer PIN plan via Demo Payment
    rd1 = c.post(
        "/subscriptions/bypass/dealer-pins",
        json={"group_ids": [pins["600008"]["id"]], "duration_days": 30, "idempotency_key": "dealer-k1"},
        headers=dh,
    )
    assert rd1.status_code == 200, rd1.text
    bd1 = rd1.json()
    assert bd1["demo_mode"] is True and bd1["payment_provider"] == "DEMO"
    assert bd1["transaction_id"].startswith("DEMO-PAY-")
    assert bd1["purchase"]["pincodes"] == ["600008"]
    assert bd1["purchase"]["duration_days"] == 30
    # Replay idempotency
    rd_rep = c.post(
        "/subscriptions/bypass/dealer-pins",
        json={"group_ids": [pins["600008"]["id"]], "duration_days": 30, "idempotency_key": "dealer-k1"},
        headers=dh,
    )
    assert rd_rep.status_code == 200 and rd_rep.json()["already_active"] is True
    # Already-active PIN with different key -> 409
    assert c.post(
        "/subscriptions/bypass/dealer-pins",
        json={"group_ids": [pins["600008"]["id"]], "duration_days": 30, "idempotency_key": "dealer-k2"},
        headers=dh,
    ).status_code == 409

    # Demo payments are never marked SUCCESS or eligible for Razorpay invoice
    demo_pay_id = session.execute(
        text("SELECT id FROM payments WHERE user_id=:u AND provider='DEMO'"),
        {"u": buyer_tok["user_id"]},
    ).scalar()
    assert demo_pay_id is not None
    assert c.get(f"/payments/{demo_pay_id}/invoice", headers=bh).status_code == 409


def test_webhook_cannot_manufacture_demo_payment_success(client, monkeypatch):
    import asyncio
    c, session = client
    tok = register_phone(c, "+919876501888")
    plan = _seed_buyer_credit_plan(session)
    pay = Payment(
        user_id=tok["user_id"],
        provider="DEMO",
        provider_payment_id="DEMO-PAY-TEST1",
        provider_order_id="DEMO-ORD-TEST1",
        amount_paise=plan.price_paise,
        currency="INR",
        status="INITIATED",
        plan_id=plan.id,
        idempotency_key="demo-wh-test",
    )
    session.add(pay)
    session.commit()

    # Even if Razorpay secrets were set and DEMO payment disabled, webhook MUST ignore DEMO order
    monkeypatch.setattr(config_module.settings, "PAYMENT_PROVIDER", "razorpay")
    monkeypatch.setattr(config_module.settings, "RAZORPAY_KEY_ID", "rzp_test_k")
    monkeypatch.setattr(config_module.settings, "RAZORPAY_KEY_SECRET", "rzp_test_s")
    monkeypatch.setattr(config_module.settings, "RAZORPAY_WEBHOOK_SECRET", "wh_sec")
    monkeypatch.setattr(config_module.settings, "DEMO_PAYMENT_ENABLED", "0")
    import hashlib, hmac
    body = json.dumps({
        "event": "payment.captured",
        "payload": {"payment": {"entity": {"id": "DEMO-PAY-TEST1", "order_id": "DEMO-ORD-TEST1", "amount": plan.price_paise}}},
    }).encode()
    sig = hmac.new(b"wh_sec", body, hashlib.sha256).hexdigest()
    res = asyncio.run(payments_svc.handle_webhook(session, sig, body, "evt-demo-1"))
    assert res == {"status": "ok", "ignored": True}
    session.refresh(pay)
    assert pay.status == "INITIATED" and pay.paid_at is None


# =============================================================================
# 3. DEDICATED SECURE ADMIN AUTHENTICATION
# =============================================================================

@pytest.mark.parametrize("env", ["local", "staging", "production"])
def test_customer_jwts_rejected_on_admin_routes_every_env(client, monkeypatch, env):
    c, session = client
    uid, tok = _create_admin_with_creds(c, session)
    if env != "local":
        monkeypatch.setattr(config_module.settings, "ENV", env)
    from app.security import FIXED_OTP_AMR, DEMO_OTP_AMR, create_access_token
    cust_plain, _ = create_access_token(uid, "BUYER", amr=None)
    cust_fixed, _ = create_access_token(uid, "BUYER", amr=FIXED_OTP_AMR)
    cust_demo, _ = create_access_token(uid, "BUYER", amr=DEMO_OTP_AMR)
    for token in (tok["access_token"], cust_plain, cust_fixed, cust_demo):
        for path in ("/admin/me", "/admin/ping", "/admin/dashboard", "/admin/users"):
            r = c.get(path, headers=auth_header(token))
            assert r.status_code == 403 and r.json() == {"detail": "Forbidden"}, (env, path)


def test_admin_login_success_lockout_audit_and_password_rotation(client, monkeypatch):
    c, session = client
    uid, _ = _create_admin_with_creds(c, session, username="S.Roshan0202@GMAIL.COM", password=ADMIN_PASS)

    # Admin login succeeds
    ok = c.post("/admin/auth/login", json={"username": "s.roshan0202@gmail.com", "password": ADMIN_PASS})
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert body["user_id"] == uid and body["admin_role"] == "SUPER_ADMIN"
    admin_hdr = auth_header(body["access_token"])

    # Admin token accesses admin routes, NOT customer routes
    assert c.get("/admin/me", headers=admin_hdr).status_code == 200
    assert c.get("/admin/dashboard", headers=admin_hdr).status_code == 200
    assert c.get("/auth/me", headers=admin_hdr).status_code == 401

    # Rotate password -> old admin token immediately invalidated
    new_pw = "RotatedAdm1n!2026"
    ch = c.post(
        "/admin/auth/change-password",
        json={"current_password": ADMIN_PASS, "new_password": new_pw},
        headers=admin_hdr,
    )
    assert ch.status_code == 204
    assert c.get("/admin/me", headers=admin_hdr).status_code == 401

    # Wrong attempts trigger DB lockout + audit logs
    monkeypatch.setattr(config_module.settings, "ADMIN_LOGIN_MAX_ATTEMPTS", 2)
    monkeypatch.setattr(config_module.settings, "ADMIN_LOGIN_LOCKOUT_SECONDS", 300)
    r1 = c.post("/admin/auth/login", json={"username": "s.roshan0202@gmail.com", "password": "WrongPassword!1"})
    assert r1.status_code == 401
    r2 = c.post("/admin/auth/login", json={"username": "s.roshan0202@gmail.com", "password": "WrongPassword!1"})
    assert r2.status_code == 429 and int(r2.headers["Retry-After"]) >= 60
    # Even right password blocked while locked
    r3 = c.post("/admin/auth/login", json={"username": "s.roshan0202@gmail.com", "password": new_pw})
    assert r3.status_code == 429

    actions = [
        a for (a,) in session.execute(
            text("SELECT action FROM audit_logs WHERE user_id=:u ORDER BY id"), {"u": uid}
        ).all()
    ]
    assert "ADMIN_LOGIN_SUCCESS" in actions
    assert "ADMIN_PASSWORD_CHANGED" in actions
    assert "ADMIN_LOGIN_FAILED" in actions
    assert "ADMIN_LOGIN_LOCKED" in actions


def test_admin_password_rotation_in_same_second_invalidates_old_token(client, monkeypatch):
    """Regression: pwd_v is whole-second, so a password change in the SAME
    second as the token's issue used to leave the old admin token valid.
    The clock is pinned so credentials, login and rotation share one second."""
    c, session = client
    frozen = datetime(2031, 6, 1, 9, 30, 15)
    monkeypatch.setattr(admin_auth_svc, "_utcnow_naive", lambda: frozen)
    uid, _ = _create_admin_with_creds(
        c, session, phone="+919811100077", username="s.roshan0202@gmail.com", password=ADMIN_PASS
    )
    login = c.post("/admin/auth/login", json={"username": "s.roshan0202@gmail.com", "password": ADMIN_PASS})
    assert login.status_code == 200, login.text
    old_hdr = auth_header(login.json()["access_token"])
    assert c.get("/admin/me", headers=old_hdr).status_code == 200

    new_pw = "SameSecondAdm1n!2031"
    ch = c.post(
        "/admin/auth/change-password",
        json={"current_password": ADMIN_PASS, "new_password": new_pw},
        headers=old_hdr,
    )
    assert ch.status_code == 204
    cred = session.get(AdminCredential, uid)
    session.refresh(cred)
    # Same wall-clock second, yet the stored version advanced.
    assert cred.password_updated_at == frozen + timedelta(seconds=1)
    assert c.get("/admin/me", headers=old_hdr).status_code == 401

    relogin = c.post("/admin/auth/login", json={"username": "s.roshan0202@gmail.com", "password": new_pw})
    assert relogin.status_code == 200, relogin.text
    assert c.get("/admin/me", headers=auth_header(relogin.json()["access_token"])).status_code == 200

    # A second rotation in the same second advances again (monotonic).
    ch2 = c.post(
        "/admin/auth/change-password",
        json={"current_password": new_pw, "new_password": "ThirdAdm1nPass!2031"},
        headers=auth_header(relogin.json()["access_token"]),
    )
    assert ch2.status_code == 204
    session.refresh(cred)
    assert cred.password_updated_at == frozen + timedelta(seconds=2)
    assert c.get("/admin/me", headers=auth_header(relogin.json()["access_token"])).status_code == 401


def test_production_bootstrap_requires_allow_flag_and_creates_credentials(monkeypatch):
    conn = engine.connect()
    trans = conn.begin()
    try:
        conn.execute(delete(AdminCredential))
        conn.execute(delete(AdminAccount))
        session_maker = lambda: db_module.sessionmaker(bind=conn, join_transaction_mode="create_savepoint")()
        prod_url = "mysql+pymysql://u:p@db.example.com/restamp_prod"

        # Without RESTAMP_ALLOW_PROD_BOOTSTRAP=1 -> refused
        monkeypatch.delenv("RESTAMP_ALLOW_PROD_BOOTSTRAP", raising=False)
        out1 = []
        rc1 = bootstrap.main(
            ["--allow-production", "--create-user", "--display-name", "Prod Chief", "--username", "s.roshan0202@gmail.com"],
            database_url=prod_url,
            session_factory=session_maker,
            input_fn=lambda _: "GRANT SUPER_ADMIN TO NEW:s.roshan0202@gmail.com",
            password_fn=lambda _: "StrongBootstrap!2026",
            stdin_is_tty=lambda: True,
            out=out1.append,
        )
        assert rc1 == 2 and "RESTAMP_ALLOW_PROD_BOOTSTRAP=1" in out1[0]

        # With env + flag + weak password -> refused cleanly
        monkeypatch.setenv("RESTAMP_ALLOW_PROD_BOOTSTRAP", "1")
        out2 = []
        rc2 = bootstrap.main(
            ["--allow-production", "--create-user", "--display-name", "Prod Chief", "--username", "s.roshan0202@gmail.com"],
            database_url=prod_url,
            session_factory=session_maker,
            input_fn=lambda _: "GRANT SUPER_ADMIN TO NEW:s.roshan0202@gmail.com",
            password_fn=lambda _: "weak",
            stdin_is_tty=lambda: True,
            out=out2.append,
        )
        assert rc2 == 2
        assert conn.execute(select(func.count()).select_from(AdminAccount)).scalar() == 0

        # Valid one-time production bootstrap succeeds atomically
        out3 = []
        rc3 = bootstrap.main(
            ["--allow-production", "--create-user", "--display-name", "Prod Chief", "--username", "s.roshan0202@gmail.com"],
            database_url=prod_url,
            session_factory=session_maker,
            input_fn=lambda _: "GRANT SUPER_ADMIN TO NEW:s.roshan0202@gmail.com",
            password_fn=lambda _: "StrongBootstrap!2026",
            stdin_is_tty=lambda: True,
            out=out3.append,
        )
        assert rc3 == 0, out3
        assert conn.execute(select(func.count()).select_from(AdminAccount)).scalar() == 1
        assert conn.execute(select(func.count()).select_from(AdminCredential)).scalar() == 1
    finally:
        trans.rollback()
        conn.close()
