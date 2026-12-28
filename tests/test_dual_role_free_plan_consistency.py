"""Focused regression tests for Phase 1 dual-role & free-plan consistency fixes.

Runs strictly against the local test database (`restamp_test`).
Zero production DB access, zero real emails, zero PII in logs.
"""
from __future__ import annotations

import logging
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

from app.db import SessionLocal
from app.models import (
    AuthIdentity,
    Payment,
    Plan,
    Subscription,
    User,
    UserCurrentRole,
    UserRole,
)
from app.services import email_otp as email_otp_svc
from app.services import email_providers
from app.services import subscriptions as sub_svc
from app.services import users_roles
from app.services.email_providers import MemoryProvider
from scripts.reconcile_dual_roles import run_reconciliation
from tests.conftest import auth_header, register_phone
from tests.test_email import _run


@pytest.fixture()
def mail():
    provider = MemoryProvider()
    email_providers.set_provider_for_tests(provider)
    yield provider
    email_providers.set_provider_for_tests(None)


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def _ensure_free_plans(db) -> tuple[Plan, Plan]:
    buyer = db.query(Plan).filter(Plan.code == sub_svc.BUYER_FREE_CODE).first()
    if buyer is None:
        buyer = Plan(
            code=sub_svc.BUYER_FREE_CODE,
            name="RESTAMP FREE",
            role="BUYER",
            price_paise=0,
            duration_days=15,
            lead_limit=3,
            status="ACTIVE",
            visible=True,
            version=1,
        )
        db.add(buyer)
    else:
        buyer.status = "ACTIVE"
        buyer.visible = True
        buyer.archived_at = None
        buyer.price_paise = 0

    owner = db.query(Plan).filter(Plan.code == sub_svc.OWNER_FREE_CODE).first()
    if owner is None:
        owner = Plan(
            code=sub_svc.OWNER_FREE_CODE,
            name="Free Plan",
            role="OWNER",
            price_paise=0,
            duration_days=None,
            listing_limit=3,
            status="ACTIVE",
            visible=True,
            version=1,
        )
        db.add(owner)
    else:
        owner.status = "ACTIVE"
        owner.visible = True
        owner.archived_at = None
        owner.price_paise = 0
        owner.listing_limit = 3
    db.flush()
    return buyer, owner


def _extract_email_otp(db, mail_provider: MemoryProvider, email: str) -> str:
    _run(db)
    msg, _ = mail_provider.sent[-1]
    assert msg.to == email
    m = re.search(r"\b(\d{6})\b", msg.text)
    assert m is not None
    return m.group(1)


def _make_paid_plan(db, role: str, code: str, price_paise: int = 99900) -> Plan:
    p = db.query(Plan).filter(Plan.code == code).first()
    if p is None:
        p = Plan(
            code=code,
            name=f"Paid {role}",
            role=role,
            price_paise=price_paise,
            duration_days=30,
            listing_limit=5 if role == "OWNER" else None,
            lead_limit=10 if role == "BUYER" else None,
            status="ACTIVE",
            visible=True,
            version=1,
        )
        db.add(p)
        db.flush()
    return p


def _attach_paid_sub(db, user_id: int, plan: Plan, suffix: str) -> Subscription:
    now = _now()
    pay = Payment(
        user_id=user_id,
        provider="CCAVENUE",
        provider_payment_id=f"TXN-{suffix}",
        amount_paise=plan.price_paise,
        currency="INR",
        status="SUCCESS",
        plan_id=plan.id,
        idempotency_key=f"paid_{user_id}_{plan.id}_{suffix}",
        paid_at=now,
    )
    db.add(pay)
    db.flush()
    sub = Subscription(
        user_id=user_id,
        plan_id=plan.id,
        payment_id=pay.id,
        start_date=now,
        end_date=now + timedelta(days=30),
        status="ACTIVE",
        source="PAYMENT",
        updated_at=now,
    )
    db.add(sub)
    db.flush()
    return sub


def test_email_registration_grants_both_roles_and_both_free_plans(client, mail, caplog):
    c, db = client
    _ensure_free_plans(db)
    email = "dual.email.reg@example.com"
    phone = "+919876540001"
    caplog.set_level(logging.INFO, logger="restamp.subscriptions")

    assert c.post("/auth/email/otp/request", json={"email": email}).status_code == 200
    otp = _extract_email_otp(db, mail, email)
    ver = c.post("/auth/email/otp/verify", json={"email": email, "code": otp})
    assert ver.status_code == 200
    reg_token = ver.json()["registration_token"]

    comp = c.post(
        "/auth/email/complete-registration",
        json={"registration_token": reg_token, "display_name": "Dual Email", "phone": phone},
    )
    assert comp.status_code == 200, comp.text
    body = comp.json()
    uid = body["user"]["id"]
    assert body["user"]["role"] == "BUYER"
    assert set(body["user"]["available_roles"]) == {"BUYER", "OWNER"}

    h = auth_header(body["token"]["access_token"])
    subs_resp = c.get("/subscriptions/me", headers=h)
    assert subs_resp.status_code == 200
    subs = subs_resp.json()["subscriptions"]
    for role_name, expected_code in (("BUYER", sub_svc.BUYER_FREE_CODE), ("OWNER", sub_svc.OWNER_FREE_CODE)):
        assert subs[role_name]["has_active_subscription"] is True
        assert subs[role_name]["subscription_state"] == "ACTIVE_FREE"
        assert subs[role_name]["using_fallback_allowance"] is False
        assert subs[role_name]["is_paid"] is False
        assert subs[role_name]["subscription"]["plan"]["code"] == expected_code

    # Structured logs present and PII-free
    joined = "\n".join(r.message for r in caplog.records)
    assert f"user_id={uid}" in joined
    assert "role=BUYER" in joined and "result=activated" in joined
    assert "role=OWNER" in joined and "result=activated" in joined
    assert email not in joined
    assert phone not in joined
    assert otp not in joined


def test_phone_registration_grants_both_roles_and_both_free_plans(client):
    c, db = client
    _ensure_free_plans(db)
    tok = register_phone(c, "+919876540002")
    h = auth_header(tok["access_token"])

    comp = c.post("/auth/complete-registration", json={"display_name": "Dual Phone"}, headers=h)
    assert comp.status_code == 200, comp.text
    me = comp.json()
    assert me["role"] == "BUYER"
    assert set(me["available_roles"]) == {"BUYER", "OWNER"}

    subs = c.get("/subscriptions/me", headers=h).json()["subscriptions"]
    assert subs["BUYER"]["subscription_state"] == "ACTIVE_FREE"
    assert subs["OWNER"]["subscription_state"] == "ACTIVE_FREE"
    assert subs["BUYER"]["has_active_subscription"] is True
    assert subs["OWNER"]["has_active_subscription"] is True


def test_partial_activation_failure_logs_structured_warning_without_hiding_other_role(client, mail, caplog):
    c, db = client
    _, owner_free = _ensure_free_plans(db)
    owner_free.status = "INACTIVE"
    db.flush()

    email = "partial.fail@example.com"
    phone = "+919876540003"
    caplog.set_level(logging.INFO, logger="restamp.subscriptions")

    assert c.post("/auth/email/otp/request", json={"email": email}).status_code == 200
    otp = _extract_email_otp(db, mail, email)
    reg_token = c.post("/auth/email/otp/verify", json={"email": email, "code": otp}).json()["registration_token"]
    comp = c.post(
        "/auth/email/complete-registration",
        json={"registration_token": reg_token, "display_name": "Partial User", "phone": phone},
    )
    assert comp.status_code == 200, comp.text
    uid = comp.json()["user"]["id"]
    h = auth_header(comp.json()["token"]["access_token"])

    subs = c.get("/subscriptions/me", headers=h).json()["subscriptions"]
    assert subs["BUYER"]["has_active_subscription"] is True
    assert subs["BUYER"]["subscription_state"] == "ACTIVE_FREE"
    assert subs["OWNER"]["has_active_subscription"] is False
    assert subs["OWNER"]["subscription_state"] == "NEVER_ACTIVATED"

    joined = "\n".join(r.message for r in caplog.records)
    assert f"user_id={uid} role=BUYER plan_code={sub_svc.BUYER_FREE_CODE} result=activated" in joined
    assert f"user_id={uid} role=OWNER plan_code={sub_svc.OWNER_FREE_CODE} result=skipped reason=FREE_PLAN_UNAVAILABLE" in joined
    assert email not in joined
    assert phone not in joined


def test_owner_free_historical_states_preserve_one_time_policy(client):
    c, db = client
    _, owner_free = _ensure_free_plans(db)
    now = _now()

    u = User(display_name="History Owner", status="active", poster_type="OWNER", created_at=now)
    db.add(u)
    db.flush()

    # 1. Never activated -> activates
    first = sub_svc.activate_free_plan(db, u.id, "OWNER", switch_current_role=False)
    assert first["already_active"] is False

    # 2. Currently active -> idempotent already_active
    again = sub_svc.activate_free_plan(db, u.id, "OWNER", switch_current_role=False)
    assert again["already_active"] is True
    assert db.query(Subscription).filter(Subscription.user_id == u.id, Subscription.plan_id == owner_free.id).count() == 1

    # 3. Suspended free plan -> blocked with prior_status=SUSPENDED
    sub = db.query(Subscription).filter(Subscription.user_id == u.id, Subscription.plan_id == owner_free.id).first()
    sub.suspended_at = now
    db.flush()
    with pytest.raises(HTTPException) as exc_susp:
        sub_svc.activate_free_plan(db, u.id, "OWNER", switch_current_role=False)
    assert exc_susp.value.status_code == 409
    assert exc_susp.value.detail["code"] == "FREE_PLAN_ALREADY_USED"
    assert exc_susp.value.detail["prior_status"] == "SUSPENDED"

    # 4. Expired free plan -> blocked with prior_status=EXPIRED
    sub.suspended_at = None
    sub.status = "EXPIRED"
    sub.end_date = now - timedelta(days=1)
    db.flush()
    with pytest.raises(HTTPException) as exc_exp:
        sub_svc.activate_free_plan(db, u.id, "OWNER", switch_current_role=False)
    assert exc_exp.value.status_code == 409
    assert exc_exp.value.detail["code"] == "FREE_PLAN_ALREADY_USED"
    assert exc_exp.value.detail["prior_status"] == "EXPIRED"

    # 5. Active paid plan -> blocked with PAID_PLAN_ACTIVE
    paid = _make_paid_plan(db, "OWNER", "RESTAMP_TEST_OWNER_PAID_P1")
    _attach_paid_sub(db, u.id, paid, "hist-paid")
    with pytest.raises(HTTPException) as exc_paid:
        sub_svc.activate_free_plan(db, u.id, "OWNER", switch_current_role=False)
    assert exc_paid.value.status_code == 409
    assert exc_paid.value.detail["code"] == "PAID_PLAN_ACTIVE"


def test_subscriptions_me_distinguishes_all_states_and_fallback(client):
    c, db = client
    buyer_free, owner_free = _ensure_free_plans(db)
    now = _now()

    tok = register_phone(c, "+919876540004")
    uid = tok["user_id"]
    h = auth_header(tok["access_token"])

    # Never activated: explicit fallback flags, has_active_subscription=False
    me0 = c.get("/subscriptions/me", headers=h).json()["subscriptions"]
    assert me0["BUYER"]["has_active_subscription"] is False
    assert me0["BUYER"]["subscription_state"] == "NEVER_ACTIVATED"
    assert me0["BUYER"]["using_fallback_allowance"] is True
    assert me0["OWNER"]["has_active_subscription"] is False
    assert me0["OWNER"]["subscription_state"] == "NEVER_ACTIVATED"

    # Activate OWNER free & set expired historical BUYER free
    sub_svc.activate_free_plan(db, uid, "OWNER", switch_current_role=False)
    b_pay = Payment(
        user_id=uid,
        provider=sub_svc.FREE_PROVIDER,
        amount_paise=0,
        currency="INR",
        status="SUCCESS",
        plan_id=buyer_free.id,
        idempotency_key=f"exp_b_{uid}",
        paid_at=now - timedelta(days=20),
    )
    db.add(b_pay)
    db.flush()
    db.add(
        Subscription(
            user_id=uid,
            plan_id=buyer_free.id,
            payment_id=b_pay.id,
            start_date=now - timedelta(days=20),
            end_date=now - timedelta(days=5),
            status="EXPIRED",
            source=sub_svc.FREE_PROVIDER,
            updated_at=now,
        )
    )
    db.flush()

    me1 = c.get("/subscriptions/me", headers=h).json()["subscriptions"]
    assert me1["OWNER"]["has_active_subscription"] is True
    assert me1["OWNER"]["subscription_state"] == "ACTIVE_FREE"
    assert me1["OWNER"]["using_fallback_allowance"] is False
    assert me1["BUYER"]["has_active_subscription"] is False
    assert me1["BUYER"]["subscription_state"] == "EXPIRED"
    assert me1["BUYER"]["using_fallback_allowance"] is True

    # Paid OWNER plan -> ACTIVE_PAID & is_paid=True
    paid_owner = _make_paid_plan(db, "OWNER", "RESTAMP_TEST_OWNER_PAID_ME")
    sub_svc._end_current(db, uid, "OWNER", "test upgrade")
    _attach_paid_sub(db, uid, paid_owner, "me-paid")
    me2 = c.get("/subscriptions/me", headers=h).json()["subscriptions"]
    assert me2["OWNER"]["has_active_subscription"] is True
    assert me2["OWNER"]["subscription_state"] == "ACTIVE_PAID"
    assert me2["OWNER"]["is_paid"] is True
    assert me2["OWNER"]["using_fallback_allowance"] is False


def test_reconciliation_dry_run_and_idempotent_apply(client):
    _, db = client
    buyer_free, owner_free = _ensure_free_plans(db)
    now = _now()

    # 1. Incomplete active user with legacy REGISTRATION role only
    u_legacy = User(display_name="Legacy User", status="active", created_at=now)
    db.add(u_legacy)
    db.flush()
    db.add(AuthIdentity(user_id=u_legacy.id, provider="phone", provider_identifier="+919876540010"))
    db.add(UserRole(user_id=u_legacy.id, role="BUYER", source="REGISTRATION"))
    db.flush()

    # 2. User with active paid OWNER plan (must never be overwritten)
    u_paid = User(display_name="Paid Owner", status="active", poster_type="OWNER", created_at=now)
    db.add(u_paid)
    db.flush()
    db.add(AuthIdentity(user_id=u_paid.id, provider="phone", provider_identifier="+919876540011"))
    db.add(UserCurrentRole(user_id=u_paid.id, role="OWNER"))
    paid_owner = _make_paid_plan(db, "OWNER", "RESTAMP_TEST_OWNER_PAID_REC")
    paid_sub = _attach_paid_sub(db, u_paid.id, paid_owner, "rec-paid")

    # 3. User with expired one-time OWNER free plan (must NOT reactivate)
    u_exp = User(display_name="Expired Free", status="active", poster_type="OWNER", created_at=now)
    db.add(u_exp)
    db.flush()
    db.add(AuthIdentity(user_id=u_exp.id, provider="phone", provider_identifier="+919876540012"))
    exp_pay = Payment(
        user_id=u_exp.id,
        provider=sub_svc.FREE_PROVIDER,
        amount_paise=0,
        currency="INR",
        status="SUCCESS",
        plan_id=owner_free.id,
        idempotency_key=f"rec_exp_{u_exp.id}",
        paid_at=now - timedelta(days=10),
    )
    db.add(exp_pay)
    db.flush()
    db.add(
        Subscription(
            user_id=u_exp.id,
            plan_id=owner_free.id,
            payment_id=exp_pay.id,
            start_date=now - timedelta(days=10),
            end_date=now - timedelta(days=1),
            status="EXPIRED",
            source=sub_svc.FREE_PROVIDER,
            updated_at=now,
        )
    )
    db.flush()

    # 4. Orphaned user with zero auth identities -> manual review
    u_orphan = User(display_name="Orphan", status="active", created_at=now)
    db.add(u_orphan)
    db.flush()

    # DRY-RUN writes nothing
    dry = run_reconciliation(db, apply=False)
    by_id = {d.user_id: d for d in dry.details}
    assert by_id[u_legacy.id].legacy_registration_source is True
    assert by_id[u_legacy.id].missing_buyer_role is True
    assert by_id[u_legacy.id].missing_owner_role is True
    assert by_id[u_legacy.id].missing_buyer_free_sub is True
    assert by_id[u_legacy.id].missing_owner_free_sub is True
    assert by_id[u_paid.id].has_paid_subscription is True
    assert by_id[u_paid.id].missing_owner_free_sub is False
    assert by_id[u_exp.id].blocked_by_prior_free_usage is True
    assert by_id[u_exp.id].missing_owner_free_sub is False
    assert by_id[u_orphan.id].requires_manual_review is True
    assert db.query(Subscription).filter(Subscription.user_id == u_legacy.id).count() == 0

    # APPLY inside rolled-back test session
    run_reconciliation(db, apply=True)
    assert set(users_roles.get_available_roles(db, u_legacy.id)) == {"BUYER", "OWNER"}
    assert db.query(Subscription).filter(Subscription.user_id == u_legacy.id, Subscription.plan_id == buyer_free.id).count() == 1
    assert db.query(Subscription).filter(Subscription.user_id == u_legacy.id, Subscription.plan_id == owner_free.id).count() == 1
    # Paid owner kept active paid sub & existing active role OWNER
    assert users_roles.get_current_role(db, u_paid.id) == "OWNER"
    assert db.get(Subscription, paid_sub.id).status == "ACTIVE"
    # Expired one-time free owner NOT reactivated
    assert sub_svc.current(db, u_exp.id, "OWNER") is None
    assert db.query(Subscription).filter(Subscription.user_id == u_exp.id, Subscription.plan_id == owner_free.id).count() == 1
    # Orphan untouched
    assert users_roles.get_available_roles(db, u_orphan.id) == []

    # Second run is 100% idempotent (zero duplicates)
    second = run_reconciliation(db, apply=True)
    second_by_id = {d.user_id: d for d in second.details}
    assert second_by_id[u_legacy.id].actions_applied == []
    assert db.query(Subscription).filter(Subscription.user_id == u_legacy.id).count() == 2


def test_duplicate_and_concurrent_default_free_plan_activation():
    # Uses real committed transactions in the local test DB and cleans up its own user afterwards
    db0 = SessionLocal()
    created_uid = None
    try:
        _ensure_free_plans(db0)
        now = _now()
        u = User(display_name="Concurrent Free", status="active", poster_type="OWNER", created_at=now)
        db0.add(u)
        db0.commit()
        created_uid = u.id

        def _worker():
            s = SessionLocal()
            try:
                res = sub_svc.activate_default_free_plans(s, created_uid)
                s.commit()
                return res
            finally:
                s.close()

        with ThreadPoolExecutor(max_workers=6) as pool:
            futs = [pool.submit(_worker) for _ in range(6)]
            for f in futs:
                f.result()

        # Use a fresh session to avoid REPEATABLE READ snapshot lag from db0
        db_check = SessionLocal()
        try:
            buyer_count = (
                db_check.query(Subscription)
                .join(Plan, Plan.id == Subscription.plan_id)
                .filter(Subscription.user_id == created_uid, Plan.code == sub_svc.BUYER_FREE_CODE)
                .count()
            )
            owner_count = (
                db_check.query(Subscription)
                .join(Plan, Plan.id == Subscription.plan_id)
                .filter(Subscription.user_id == created_uid, Plan.code == sub_svc.OWNER_FREE_CODE)
                .count()
            )
        finally:
            db_check.close()
        assert buyer_count == 1
        assert owner_count == 1
    finally:
        if created_uid is not None:
            db0.rollback()
            db0.query(Subscription).filter(Subscription.user_id == created_uid).delete(synchronize_session=False)
            db0.query(Payment).filter(Payment.user_id == created_uid).delete(synchronize_session=False)
            db0.query(UserCurrentRole).filter(UserCurrentRole.user_id == created_uid).delete(synchronize_session=False)
            db0.query(UserRole).filter(UserRole.user_id == created_uid).delete(synchronize_session=False)
            db0.query(User).filter(User.id == created_uid).delete(synchronize_session=False)
            db0.commit()
        db0.close()


def test_welcome_email_failure_logs_without_breaking_registration(client, mail, monkeypatch, caplog):
    c, db = client
    _ensure_free_plans(db)
    email = "welcome.fail@example.com"
    phone = "+919876540020"

    from app.services import email as email_svc

    def _boom(*args, **kwargs):
        raise RuntimeError("SMTP enqueue failed")

    monkeypatch.setattr(email_svc, "enqueue_welcome_email", _boom)
    caplog.set_level(logging.WARNING, logger="restamp.users_roles")

    assert c.post("/auth/email/otp/request", json={"email": email}).status_code == 200
    otp = _extract_email_otp(db, mail, email)
    reg_token = c.post("/auth/email/otp/verify", json={"email": email, "code": otp}).json()["registration_token"]
    comp = c.post(
        "/auth/email/complete-registration",
        json={"registration_token": reg_token, "display_name": "Welcome Safe", "phone": phone},
    )
    assert comp.status_code == 200, comp.text
    uid = comp.json()["user"]["id"]
    joined = "\n".join(r.message for r in caplog.records)
    assert f"welcome_email_enqueue_failed user_id={uid} error_type=RuntimeError" in joined
    assert email not in joined
    assert phone not in joined


def test_login_reconciliation_existing_buyer_owner_legacy_and_neither(client, mail):
    c, db = client
    buyer_free, owner_free = _ensure_free_plans(db)
    now = _now()

    def _seed_email_user(email: str, phone: str, *, poster_type=None, current_role=None, roles=()):
        u = User(display_name="Existing User", status="active", poster_type=poster_type, email=email, created_at=now)
        db.add(u)
        db.flush()
        db.add(AuthIdentity(user_id=u.id, provider="email", provider_identifier=email, verified_at=now))
        db.add(AuthIdentity(user_id=u.id, provider="phone", provider_identifier=phone, verified_at=now))
        for role_name, source in roles:
            db.add(UserRole(user_id=u.id, role=role_name, source=source))
        if current_role is not None:
            db.add(UserCurrentRole(user_id=u.id, role=current_role))
        db.flush()
        return u

    # A. Existing Buyer-only account
    u_buyer = _seed_email_user(
        "only.buyer@example.com", "+919876541001", current_role="BUYER", roles=[("BUYER", "FREE_PLAN")]
    )
    # B. Existing Owner-only account (reproduces the mobile screenshot bug!)
    u_owner = _seed_email_user(
        "only.owner@example.com", "+919876541002", poster_type="OWNER", current_role="OWNER", roles=[("OWNER", "SUBSCRIPTION")]
    )
    # C. Legacy REGISTRATION-source BUYER + OWNER
    u_legacy = _seed_email_user(
        "legacy.reg@example.com", "+919876541003", poster_type="OWNER", current_role="OWNER", roles=[("BUYER", "REGISTRATION"), ("OWNER", "REGISTRATION")]
    )
    # D. Existing completed account with neither role
    u_neither = _seed_email_user("no.roles@example.com", "+919876541004")

    # E. Existing user with active PAID Buyer plan (must not be downgraded)
    u_paid_b = _seed_email_user("paid.buyer@example.com", "+919876541005", current_role="BUYER", roles=[("BUYER", "PAYMENT")])
    paid_b_plan = _make_paid_plan(db, "BUYER", "RESTAMP_TEST_BUYER_PAID_LOGIN")
    paid_b_sub = _attach_paid_sub(db, u_paid_b.id, paid_b_plan, "login-paid-b")

    # F. Existing user with active PAID Owner plan (must keep OWNER role & paid sub)
    u_paid_o = _seed_email_user("paid.owner@example.com", "+919876541006", poster_type="OWNER", current_role="OWNER", roles=[("OWNER", "PAYMENT")])
    paid_o_plan = _make_paid_plan(db, "OWNER", "RESTAMP_TEST_OWNER_PAID_LOGIN")
    paid_o_sub = _attach_paid_sub(db, u_paid_o.id, paid_o_plan, "login-paid-o")

    for target, em, expected_role in (
        (u_buyer, "only.buyer@example.com", "BUYER"),
        (u_owner, "only.owner@example.com", "OWNER"),
        (u_legacy, "legacy.reg@example.com", "OWNER"),
        (u_neither, "no.roles@example.com", "BUYER"),
        (u_paid_b, "paid.buyer@example.com", "BUYER"),
        (u_paid_o, "paid.owner@example.com", "OWNER"),
    ):
        assert c.post("/auth/email/otp/request", json={"email": em}).status_code == 200
        otp = _extract_email_otp(db, mail, em)
        ver = c.post("/auth/email/otp/verify", json={"email": em, "code": otp})
        assert ver.status_code == 200, (em, ver.text)
        body = ver.json()
        assert set(body["available_roles"]) == {"BUYER", "OWNER"}, em
        assert body["role"] == expected_role, em

        # Round-trip switching BUYER -> OWNER -> BUYER without logout
        h = auth_header(body["access_token"])
        assert c.post("/users/me/role", json={"role": "OWNER"}, headers=h).status_code == 200
        assert c.post("/users/me/role", json={"role": "BUYER"}, headers=h).status_code == 200
        assert c.post("/users/me/role", json={"role": expected_role}, headers=h).status_code == 200

    # Paid subscriptions untouched
    assert db.get(Subscription, paid_b_sub.id).status == "ACTIVE"
    assert db.get(Subscription, paid_o_sub.id).status == "ACTIVE"
    assert db.query(Subscription).filter(Subscription.user_id == u_paid_b.id, Subscription.plan_id == buyer_free.id).count() == 0
    assert db.query(Subscription).filter(Subscription.user_id == u_paid_o.id, Subscription.plan_id == owner_free.id).count() == 0

    # Repeated reconciliation is strictly idempotent (zero duplicate roles/subs)
    users_roles.reconcile_user_dual_roles(db, u_legacy.id)
    assert db.query(UserRole).filter(UserRole.user_id == u_legacy.id, UserRole.role == "BUYER").count() == 1
    assert db.query(UserRole).filter(UserRole.user_id == u_legacy.id, UserRole.role == "OWNER").count() == 1
    assert db.query(Subscription).filter(Subscription.user_id == u_legacy.id, Subscription.plan_id == buyer_free.id).count() == 1
    assert db.query(Subscription).filter(Subscription.user_id == u_legacy.id, Subscription.plan_id == owner_free.id).count() == 1


def test_login_reconciliation_skips_orphaned_and_preserves_expired_free(client):
    _, db = client
    _, owner_free = _ensure_free_plans(db)
    now = _now()

    # Orphaned account (zero auth identities) must NOT be reconciled
    u_orphan = User(display_name="Orphan", status="active", created_at=now)
    db.add(u_orphan)
    db.flush()
    out_o = users_roles.reconcile_user_dual_roles(db, u_orphan.id)
    assert out_o["reconciled"] is False
    assert out_o["skipped_reason"] == "orphaned_no_auth_identities"
    assert users_roles.get_available_roles(db, u_orphan.id) == []

    # Expired one-time Owner free plan must NOT be reactivated during login reconciliation
    u_exp = User(display_name="Expired Free Owner", status="active", poster_type="OWNER", created_at=now)
    db.add(u_exp)
    db.flush()
    db.add(AuthIdentity(user_id=u_exp.id, provider="phone", provider_identifier="+919876541099", verified_at=now))
    p = Payment(
        user_id=u_exp.id,
        provider=sub_svc.FREE_PROVIDER,
        amount_paise=0,
        currency="INR",
        status="SUCCESS",
        plan_id=owner_free.id,
        idempotency_key=f"login_exp_{u_exp.id}",
        paid_at=now - timedelta(days=10),
    )
    db.add(p)
    db.flush()
    db.add(
        Subscription(
            user_id=u_exp.id,
            plan_id=owner_free.id,
            payment_id=p.id,
            start_date=now - timedelta(days=10),
            end_date=now - timedelta(days=1),
            status="EXPIRED",
            source=sub_svc.FREE_PROVIDER,
            updated_at=now,
        )
    )
    db.flush()
    out_e = users_roles.reconcile_user_dual_roles(db, u_exp.id)
    assert out_e["reconciled"] is True
    assert set(users_roles.get_available_roles(db, u_exp.id)) == {"BUYER", "OWNER"}
    assert sub_svc.current(db, u_exp.id, "OWNER") is None
    assert db.query(Subscription).filter(Subscription.user_id == u_exp.id, Subscription.plan_id == owner_free.id).count() == 1


def test_login_reconciliation_survives_free_plan_failure(client, mail, caplog):
    c, db = client
    _, owner_free = _ensure_free_plans(db)
    owner_free.status = "INACTIVE"
    now = _now()

    email = "reconcile.partial@example.com"
    u = User(display_name="Partial Login", status="active", email=email, created_at=now)
    db.add(u)
    db.flush()
    db.add(AuthIdentity(user_id=u.id, provider="email", provider_identifier=email, verified_at=now))
    db.add(AuthIdentity(user_id=u.id, provider="phone", provider_identifier="+919876541088", verified_at=now))
    db.flush()

    caplog.set_level(logging.WARNING, logger="restamp.subscriptions")
    assert c.post("/auth/email/otp/request", json={"email": email}).status_code == 200
    otp = _extract_email_otp(db, mail, email)
    ver = c.post("/auth/email/otp/verify", json={"email": email, "code": otp})
    assert ver.status_code == 200, ver.text
    body = ver.json()
    assert set(body["available_roles"]) == {"BUYER", "OWNER"}
    assert any("role=OWNER" in r.message and "result=skipped" in r.message for r in caplog.records)


def test_login_reconciliation_failure_logs_error_rolls_back_and_still_logs_in(client, mail, monkeypatch, caplog):
    c, db = client
    _ensure_free_plans(db)
    now = _now()

    email = "reconcile.boom@example.com"
    phone = "+919876541077"
    u = User(display_name="Boom User", status="active", email=email, created_at=now)
    db.add(u)
    db.flush()
    uid = u.id
    db.add(AuthIdentity(user_id=uid, provider="email", provider_identifier=email, verified_at=now))
    db.add(AuthIdentity(user_id=uid, provider="phone", provider_identifier=phone, verified_at=now))
    db.flush()

    def _boom_reconcile(session, target_uid):
        # Dirty an uncommitted row to prove rollback discards partial state on error
        session.add(UserRole(user_id=target_uid, role="OWNER", source="PARTIAL_DIRTY"))
        session.flush()
        raise RuntimeError("simulated reconcile boom")

    monkeypatch.setattr(users_roles, "reconcile_user_dual_roles", _boom_reconcile)
    caplog.set_level(logging.ERROR, logger="restamp.auth")

    assert c.post("/auth/email/otp/request", json={"email": email}).status_code == 200
    otp = _extract_email_otp(db, mail, email)
    ver = c.post("/auth/email/otp/verify", json={"email": email, "code": otp})
    assert ver.status_code == 200, ver.text
    assert ver.json().get("access_token")
    assert "simulated reconcile boom" not in ver.text.lower()

    # Rollback prevented partial dirty role row from persisting
    dirty = (
        db.query(UserRole)
        .filter(UserRole.user_id == uid, UserRole.source == "PARTIAL_DIRTY")
        .first()
    )
    assert dirty is None

    joined = "\n".join(r.message for r in caplog.records)
    assert f"login_reconcile_failed user_id={uid} error_type=RuntimeError" in joined
    assert email not in joined
    assert phone not in joined
    assert otp not in joined


def test_concurrent_reconcile_user_dual_roles_idempotent_and_protects_paid():
    db0 = SessionLocal()
    created_uids: list[int] = []
    try:
        buyer_free, owner_free = _ensure_free_plans(db0)
        paid_owner = _make_paid_plan(db0, "OWNER", "RESTAMP_TEST_OWNER_PAID_CONC")
        now = _now()

        # User 1: legacy REGISTRATION roles (must upgrade in place with zero duplicates)
        u_leg = User(display_name="Conc Legacy", status="active", created_at=now)
        db0.add(u_leg)
        db0.flush()
        created_uids.append(u_leg.id)
        db0.add(AuthIdentity(user_id=u_leg.id, provider="phone", provider_identifier="+919876542001", verified_at=now))
        db0.add(UserRole(user_id=u_leg.id, role="BUYER", source="REGISTRATION"))
        db0.add(UserRole(user_id=u_leg.id, role="OWNER", source="REGISTRATION"))

        # User 2: active PAID Owner plan (must remain untouched, role stays OWNER)
        u_paid = User(display_name="Conc Paid", status="active", poster_type="OWNER", created_at=now)
        db0.add(u_paid)
        db0.flush()
        created_uids.append(u_paid.id)
        db0.add(AuthIdentity(user_id=u_paid.id, provider="phone", provider_identifier="+919876542002", verified_at=now))
        db0.add(UserRole(user_id=u_paid.id, role="OWNER", source="PAYMENT"))
        db0.add(UserCurrentRole(user_id=u_paid.id, role="OWNER"))
        paid_sub = _attach_paid_sub(db0, u_paid.id, paid_owner, "conc-paid")
        paid_sub_id = paid_sub.id
        db0.commit()

        def _worker(uid: int):
            s = SessionLocal()
            try:
                res = users_roles.reconcile_user_dual_roles(s, uid)
                s.commit()
                return res
            finally:
                s.close()

        with ThreadPoolExecutor(max_workers=6) as pool:
            futs = [pool.submit(_worker, u_leg.id) for _ in range(4)] + [
                pool.submit(_worker, u_paid.id) for _ in range(4)
            ]
            for f in futs:
                assert f.result()["reconciled"] is True

        # Fresh session avoids REPEATABLE READ snapshot lag
        db_check = SessionLocal()
        try:
            # Legacy user: exactly 1 BUYER + 1 OWNER role, 1 Buyer free + 1 Owner free sub, active role BUYER
            assert db_check.query(UserRole).filter(UserRole.user_id == u_leg.id, UserRole.role == "BUYER").count() == 1
            assert db_check.query(UserRole).filter(UserRole.user_id == u_leg.id, UserRole.role == "OWNER").count() == 1
            assert set(users_roles.get_available_roles(db_check, u_leg.id)) == {"BUYER", "OWNER"}
            assert db_check.query(Subscription).filter(Subscription.user_id == u_leg.id, Subscription.plan_id == buyer_free.id).count() == 1
            assert db_check.query(Subscription).filter(Subscription.user_id == u_leg.id, Subscription.plan_id == owner_free.id).count() == 1
            assert users_roles.get_current_role(db_check, u_leg.id) == "BUYER"

            # Paid user: paid Owner sub untouched, active role stays OWNER, zero duplicate free Owner sub
            assert db_check.get(Subscription, paid_sub_id).status == "ACTIVE"
            assert db_check.query(Subscription).filter(Subscription.user_id == u_paid.id, Subscription.plan_id == owner_free.id).count() == 0
            assert users_roles.get_current_role(db_check, u_paid.id) == "OWNER"
            assert set(users_roles.get_available_roles(db_check, u_paid.id)) == {"BUYER", "OWNER"}
        finally:
            db_check.close()

        # Repeated sequential run is strictly idempotent
        again = _worker(u_leg.id)
        assert again["granted_roles"] == []
    finally:
        if created_uids:
            db0.rollback()
            db0.query(Subscription).filter(Subscription.user_id.in_(created_uids)).delete(synchronize_session=False)
            db0.query(Payment).filter(Payment.user_id.in_(created_uids)).delete(synchronize_session=False)
            db0.query(UserCurrentRole).filter(UserCurrentRole.user_id.in_(created_uids)).delete(synchronize_session=False)
            db0.query(UserRole).filter(UserRole.user_id.in_(created_uids)).delete(synchronize_session=False)
            db0.query(AuthIdentity).filter(AuthIdentity.user_id.in_(created_uids)).delete(synchronize_session=False)
            db0.query(User).filter(User.id.in_(created_uids)).delete(synchronize_session=False)
            db0.commit()
        db0.close()


