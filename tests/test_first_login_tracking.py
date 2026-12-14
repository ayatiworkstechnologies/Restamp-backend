"""Tests for persistent first-login tracking and mobile/email-OTP backward compatibility.

Covers Phase 10 requirements:
- Additive owner_payment_prompt_seen_at / dealer_payment_prompt_seen_at markers
- POST /users/me/first-login-complete authorization, validation, idempotency, independence
- Preserved behavior of /auth/email/otp/*, /auth/me, /auth/complete-registration,
  /users/me/role, /auth/refresh, and /auth/logout for both web & existing mobile clients
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import text

from app.models import Plan, RoleHistory, Subscription, User
from app.services import email_providers
from app.services.email_providers import MemoryProvider
from tests.conftest import auth_header, register_phone
from tests.test_email import _run


def _email_login(client_tuple, email: str, mail_provider: MemoryProvider) -> dict:
    import re

    c, session = client_tuple
    email_providers.set_provider_for_tests(mail_provider)
    r_req = c.post("/auth/email/otp/request", json={"email": email})
    assert r_req.status_code == 200, r_req.text
    _run(session)
    msg, _ = mail_provider.sent[-1]
    code = re.search(r"\b(\d{6})\b", msg.text).group(1)
    r_ver = c.post("/auth/email/otp/verify", json={"email": email, "code": code})
    assert r_ver.status_code == 200, r_ver.text
    return r_ver.json()


def test_me_and_token_out_preserve_existing_mobile_contract(client):
    c, session = client
    mail = MemoryProvider()
    email_providers.set_provider_for_tests(mail)
    try:
        tok = _email_login((c, session), "compat.user@example.com", mail)
    finally:
        email_providers.set_provider_for_tests(None)

    for key in (
        "access_token",
        "refresh_token",
        "token_type",
        "expires_in",
        "user_id",
        "role",
        "profile_completed",
        "available_roles",
        "owner_payment_prompt_seen_at",
        "dealer_payment_prompt_seen_at",
    ):
        assert key in tok
    assert tok["profile_completed"] is False
    assert tok["owner_payment_prompt_seen_at"] is None
    assert tok["dealer_payment_prompt_seen_at"] is None

    h = auth_header(tok["access_token"])
    me_res = c.get("/auth/me", headers=h)
    assert me_res.status_code == 200, me_res.text
    me = me_res.json()
    for key in (
        "id",
        "display_name",
        "phone",
        "email",
        "email_verified",
        "role",
        "providers",
        "is_admin",
        "profile_completed",
        "available_roles",
        "capabilities",
        "owner_payment_prompt_seen_at",
        "dealer_payment_prompt_seen_at",
    ):
        assert key in me
    assert me["owner_payment_prompt_seen_at"] is None
    assert me["dealer_payment_prompt_seen_at"] is None


def test_complete_registration_owner_and_first_login_idempotent_and_independent(client):
    c, session = client
    mail = MemoryProvider()
    email_providers.set_provider_for_tests(mail)
    try:
        tok = _email_login((c, session), "new.owner@example.com", mail)
        h = auth_header(tok["access_token"])

        reg = c.post(
            "/auth/complete-registration",
            headers=h,
            json={
                "display_name": "Ananya Owner",
                "email": "new.owner@example.com",
                "phone": "+919840000101",
                "role": "OWNER",
            },
        )
        assert reg.status_code == 200, reg.text
        me = reg.json()
        assert me["profile_completed"] is True
        assert me["role"] is None
        assert me["available_roles"] == []
        assert me["pending_role"] == "OWNER"
        # Registration alone must NOT pre-mark the payment prompt as seen.
        assert me["owner_payment_prompt_seen_at"] is None
        assert me["dealer_payment_prompt_seen_at"] is None

        # Buyer / unauthorized BROKER rejected cleanly.
        assert c.post("/users/me/first-login-complete", headers=h, json={"role": "BUYER"}).status_code == 422
        assert c.post("/users/me/first-login-complete", headers=h, json={"role": "BROKER"}).status_code == 403
        assert c.post("/users/me/first-login-complete", json={"role": "OWNER"}).status_code == 401

        # First Owner selection marks ONLY owner_payment_prompt_seen_at (no subscription touched).
        mark1 = c.post("/users/me/first-login-complete", headers=h, json={"role": "OWNER"})
        assert mark1.status_code == 200, mark1.text
        seen1 = mark1.json()["owner_payment_prompt_seen_at"]
        assert seen1 is not None
        assert mark1.json()["dealer_payment_prompt_seen_at"] is None
        assert session.query(Subscription).filter(Subscription.user_id == me["id"]).count() == 0

        # Idempotent repeated call keeps identical timestamp and never resets.
        session.execute(
            text("UPDATE users SET owner_payment_prompt_seen_at = owner_payment_prompt_seen_at - INTERVAL 5 MINUTE WHERE id=:id"),
            {"id": me["id"]},
        )
        session.flush()
        session.expire_all()
        before_ts = session.get(User, me["id"]).owner_payment_prompt_seen_at
        mark2 = c.post("/users/me/first-login-complete", headers=h, json={"role": "OWNER"})
        assert mark2.status_code == 200
        after_ts = session.get(User, me["id"]).owner_payment_prompt_seen_at
        assert after_ts == before_ts
        assert mark2.json()["dealer_payment_prompt_seen_at"] is None

        # Logout, advance email cooldown, re-login -> marker survives across sessions!
        assert c.post("/auth/logout", headers=h).status_code == 204
        session.execute(
            text("UPDATE email_verification_codes SET created_at = created_at - INTERVAL 65 SECOND WHERE email=:e"),
            {"e": "new.owner@example.com"},
        )
        session.flush()
        tok2 = _email_login((c, session), "new.owner@example.com", mail)
        assert tok2["owner_payment_prompt_seen_at"] is not None
        assert tok2["dealer_payment_prompt_seen_at"] is None
        me2 = c.get("/auth/me", headers=auth_header(tok2["access_token"])).json()
        assert me2["owner_payment_prompt_seen_at"] is not None
        assert me2["dealer_payment_prompt_seen_at"] is None
    finally:
        email_providers.set_provider_for_tests(None)


def test_complete_registration_dealer_and_multi_role_independence(client):
    c, session = client
    mail = MemoryProvider()
    email_providers.set_provider_for_tests(mail)
    try:
        tok = _email_login((c, session), "new.dealer@example.com", mail)
        h = auth_header(tok["access_token"])

        reg = c.post(
            "/auth/complete-registration",
            headers=h,
            json={
                "display_name": "Karthik Dealer",
                "email": "new.dealer@example.com",
                "phone": "+919840000102",
                "role": "DEALER",
            },
        )
        assert reg.status_code == 200, reg.text
        me = reg.json()
        assert me["role"] is None
        assert me["available_roles"] == []
        assert me["pending_role"] == "BROKER"
        assert me["dealer_payment_prompt_seen_at"] is None
        assert me["owner_payment_prompt_seen_at"] is None

        # Owner unauthorized unless account has OWNER role.
        assert c.post("/users/me/first-login-complete", headers=h, json={"role": "OWNER"}).status_code == 403

        mark = c.post("/users/me/first-login-complete", headers=h, json={"role": "BROKER"})
        assert mark.status_code == 200, mark.text
        assert mark.json()["dealer_payment_prompt_seen_at"] is not None
        assert mark.json()["owner_payment_prompt_seen_at"] is None

        # Existing refresh preserves markers cleanly; unentitled switch is refused until payment.
        ref = c.post("/auth/refresh", json={"refresh_token": tok["refresh_token"]})
        assert ref.status_code == 200, ref.text
        assert ref.json()["dealer_payment_prompt_seen_at"] is not None
        h_ref = auth_header(ref.json()["access_token"])
        assert c.post("/users/me/role", headers=h_ref, json={"role": "BUYER"}).status_code == 403
        assert c.post("/users/me/role", headers=h_ref, json={"role": "BROKER"}).status_code == 403
    finally:
        email_providers.set_provider_for_tests(None)


def test_buyer_and_legacy_mobile_phone_flow_unaffected(client):
    c, session = client
    # Mobile phone OTP user ignores optional new fields cleanly.
    tok = register_phone(c, "+919840000103")
    h = auth_header(tok["access_token"])
    assert tok["owner_payment_prompt_seen_at"] is None
    assert tok["dealer_payment_prompt_seen_at"] is None

    # Complete registration as BUYER -> Buyer never gets first-login timestamps required or set.
    reg = c.post(
        "/auth/complete-registration",
        headers=h,
        json={"display_name": "Priya Buyer", "role": "BUYER"},
    )
    assert reg.status_code == 200
    me = reg.json()
    assert me["available_roles"] == []
    assert me["pending_role"] == "BUYER"
    assert me["owner_payment_prompt_seen_at"] is None
    assert me["dealer_payment_prompt_seen_at"] is None
    assert c.post("/users/me/first-login-complete", headers=h, json={"role": "OWNER"}).status_code == 403

    # Verify duplicate phone check still returns 409 PHONE_ALREADY_REGISTERED for email user.
    mail = MemoryProvider()
    email_providers.set_provider_for_tests(mail)
    try:
        tok2 = _email_login((c, session), "dup.phone@example.com", mail)
        dup = c.post(
            "/auth/complete-registration",
            headers=auth_header(tok2["access_token"]),
            json={
                "display_name": "Duplicate Phone",
                "email": "dup.phone@example.com",
                "phone": "+919840000103",
                "role": "OWNER",
            },
        )
        assert dup.status_code == 409
        assert dup.json()["detail"]["code"] == "PHONE_ALREADY_REGISTERED"
    finally:
        email_providers.set_provider_for_tests(None)


def test_migration_backfill_sql_criteria_owner_vs_dealer(client):
    """Verify the backfill SQL logic covers returning Owners/Dealers without cross-contaminating."""
    import importlib.util
    from pathlib import Path

    c, session = client
    mig_path = (
        Path(__file__).resolve().parent.parent
        / "alembic"
        / "versions"
        / "m9n0o1p2q3r4_first_login_payment_prompt.py"
    )
    spec = importlib.util.spec_from_file_location("m9n0o1p2q3r4_mig", mig_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _DEALER_EVIDENCE = mod._DEALER_EVIDENCE
    _OWNER_EVIDENCE = mod._OWNER_EVIDENCE

    # User A: completed profile + OWNER RoleHistory (no subscription) -> backfills owner only
    u_owner = User(display_name="Returning Owner", status="active", poster_type="OWNER")
    # User B: completed profile + BROKER RoleHistory (no subscription) -> backfills dealer only
    u_dealer = User(display_name="Returning Dealer", status="active", poster_type="BROKER")
    # User C: BUYER only -> neither marked
    u_buyer = User(display_name="Plain Buyer", status="active", poster_type=None)
    session.add_all([u_owner, u_dealer, u_buyer])
    session.flush()
    session.add_all([
        RoleHistory(user_id=u_owner.id, role="OWNER"),
        RoleHistory(user_id=u_dealer.id, role="BROKER"),
        RoleHistory(user_id=u_buyer.id, role="BUYER"),
    ])
    session.flush()

    session.execute(
        text(
            f"UPDATE users u SET u.owner_payment_prompt_seen_at = COALESCE(u.created_at, CURRENT_TIMESTAMP) "
            f"WHERE u.id IN :ids AND u.owner_payment_prompt_seen_at IS NULL AND {_OWNER_EVIDENCE}"
        ),
        {"ids": (u_owner.id, u_dealer.id, u_buyer.id)},
    )
    session.execute(
        text(
            f"UPDATE users u SET u.dealer_payment_prompt_seen_at = COALESCE(u.created_at, CURRENT_TIMESTAMP) "
            f"WHERE u.id IN :ids AND u.dealer_payment_prompt_seen_at IS NULL AND {_DEALER_EVIDENCE}"
        ),
        {"ids": (u_owner.id, u_dealer.id, u_buyer.id)},
    )
    session.expire_all()

    assert session.get(User, u_owner.id).owner_payment_prompt_seen_at is not None
    assert session.get(User, u_owner.id).dealer_payment_prompt_seen_at is None
    assert session.get(User, u_dealer.id).dealer_payment_prompt_seen_at is not None
    assert session.get(User, u_dealer.id).owner_payment_prompt_seen_at is None
    assert session.get(User, u_buyer.id).owner_payment_prompt_seen_at is None
    assert session.get(User, u_buyer.id).dealer_payment_prompt_seen_at is None
