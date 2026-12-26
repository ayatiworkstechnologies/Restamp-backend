"""Tests for real SMTP OTP email change workflow and dev vs production OTP rate limits."""
from __future__ import annotations

import re

import pytest
from sqlalchemy import text

from app.config import settings
from app.models import AuthIdentity, EmailOutbox, EmailVerificationCode, User, UserEmail
from app.services import email as email_svc
from app.services import email_change as email_change_svc
from app.services import email_otp as email_otp_svc
from app.services import email_providers
from app.services import rate_limit as rl_svc
from app.services.email_providers import EmailSendError, MemoryProvider
from tests.conftest import auth_header, register_phone
from tests.test_email import _Shared, _outbox, _run


@pytest.fixture()
def mail():
    provider = MemoryProvider()
    email_providers.set_provider_for_tests(provider)
    yield provider
    email_providers.set_provider_for_tests(None)


def _extract_code(session, recipient: str, mail_provider: MemoryProvider) -> str:
    res = _run(session)
    assert res["sent"] >= 1
    msg, _ = mail_provider.sent[-1]
    assert msg.to == recipient
    m = re.search(r"\b(\d{6})\b", msg.text)
    assert m is not None, msg.text
    return m.group(1)


def _age_change_codes(session, user_id: int, seconds: int) -> None:
    session.execute(
        text(
            "UPDATE email_verification_codes "
            "SET created_at = created_at - INTERVAL :s SECOND "
            "WHERE user_id = :u AND purpose = 'EMAIL_CHANGE'"
        ),
        {"s": seconds, "u": user_id},
    )
    session.flush()


def _create_email_phone_user(client, session, mail, *, phone: str, email: str, name: str = "Test User"):
    c, _ = client
    assert c.post("/auth/email/otp/request", json={"email": email}).status_code == 200
    code = _extract_code(session, email, mail)
    ver = c.post("/auth/email/otp/verify", json={"email": email, "code": code})
    assert ver.status_code == 200, ver.text
    tok = ver.json()
    h = auth_header(tok["access_token"])
    reg = c.post(
        "/auth/complete-registration",
        json={"display_name": name, "role": "BUYER", "phone": phone},
        headers=h,
    )
    assert reg.status_code == 200, reg.text
    return tok["user_id"], h


def test_email_change_auth_and_validation_and_fail_closed(client, mail):
    c, session = client
    # Unauthenticated rejected
    assert c.post("/users/me/email/change/request", json={"new_email": "x@example.com"}).status_code == 401
    assert c.post("/users/me/email/change/verify", json={"new_email": "x@example.com", "code": "123456"}).status_code == 401

    uid, h = _create_email_phone_user(
        client, session, mail, phone="+919876501111", email="old.user@example.com"
    )

    # Invalid email rejected 422
    assert c.post("/users/me/email/change/request", json={"new_email": "bad-email"}, headers=h).status_code == 422

    # Same as current verified email rejected 422
    r_same = c.post("/users/me/email/change/request", json={"new_email": "  OLD.USER@example.com "}, headers=h)
    assert r_same.status_code == 422
    assert r_same.json()["detail"]["code"] == "SAME_AS_CURRENT_EMAIL"

    # Delivery unavailable -> fails closed 503 and keeps current email untouched
    email_providers.set_provider_for_tests(None)
    assert c.post("/users/me/email/change/request", json={"new_email": "next@example.com"}, headers=h).status_code == 503
    me = c.get("/auth/me", headers=h).json()
    assert me["email"] == "old.user@example.com"

    # Suspended account rejected 403
    email_providers.set_provider_for_tests(mail)
    session.execute(text("UPDATE users SET status='suspended' WHERE id=:u"), {"u": uid})
    session.flush()
    assert c.post("/users/me/email/change/request", json={"new_email": "next@example.com"}, headers=h).status_code == 403


def test_email_change_full_verified_flow_preserves_phone_and_replaces_old_identity(client, mail):
    c, session = client
    uid, h = _create_email_phone_user(
        client, session, mail, phone="+919876502222", email="first.email@example.com"
    )

    # Request change to NEW email
    req = c.post(
        "/users/me/email/change/request",
        json={"new_email": "  Second.Email@Example.COM "},
        headers=h,
    )
    assert req.status_code == 200, req.text
    req_body = req.json()
    assert req_body["new_email"] == "second.email@example.com"
    assert req_body["expires_in_seconds"] == 600
    assert req_body["resend_cooldown_seconds"] == 60
    assert "debug_code" not in req_body and "code" not in req_body

    # Before verification, old email MUST remain active everywhere
    me_before = c.get("/auth/me", headers=h).json()
    assert me_before["email"] == "first.email@example.com"
    assert me_before["phone"] == "+919876502222"
    assert c.get("/users/me/email", headers=h).json()["email"] == "first.email@example.com"

    # Outbox queued EMAIL_CHANGE_OTP strictly to the NEW email with encrypted payload and hashed DB code
    outbox = _outbox(session, uid, "EMAIL_CHANGE_OTP")
    assert len(outbox) == 1
    assert outbox[0].to_email == "second.email@example.com"
    assert outbox[0].category == "VERIFICATION"

    code = _extract_code(session, "second.email@example.com", mail)
    code_row = (
        session.query(EmailVerificationCode)
        .filter_by(user_id=uid, purpose="EMAIL_CHANGE")
        .one()
    )
    assert code not in code_row.code_hash and len(code_row.code_hash) == 64

    # Verify with correct code -> updates User, UserEmail, AuthIdentity('email'), keeps phone & prefs
    ver = c.post(
        "/users/me/email/change/verify",
        json={"new_email": "SECOND.EMAIL@example.com", "code": code},
        headers=h,
    )
    assert ver.status_code == 200, ver.text
    ver_body = ver.json()
    assert ver_body["message"] == "Your email address has been updated successfully."
    assert ver_body["email"] == "second.email@example.com"
    assert ver_body["verified"] is True
    assert "debug_code" not in ver_body

    # Profile and email endpoints both reflect verified new email while keeping phone untouched
    me_after = c.get("/auth/me", headers=h).json()
    assert me_after["email"] == "second.email@example.com"
    assert me_after["email_verified"] is True
    assert me_after["phone"] == "+919876502222"
    assert set(me_after["providers"]) == {"email", "phone"}

    # Reusing the verified code is rejected 422
    reuse = c.post(
        "/users/me/email/change/verify",
        json={"new_email": "second.email@example.com", "code": code},
        headers=h,
    )
    assert reuse.status_code == 422

    # Old email is NO LONGER linked as an email AuthIdentity; new email resolves this exact user
    session.expire_all()
    assert (
        session.query(AuthIdentity)
        .filter_by(provider="email", provider_identifier="first.email@example.com")
        .first()
        is None
    )
    assert (
        session.query(AuthIdentity)
        .filter_by(provider="email", provider_identifier="second.email@example.com")
        .one()
        .user_id
        == uid
    )

    # Logging in via email OTP with the new email opens the SAME account with preserved phone
    assert c.post("/auth/email/otp/request", json={"email": "second.email@example.com"}).status_code == 200
    login_code = _extract_code(session, "second.email@example.com", mail)
    login_ver = c.post("/auth/email/otp/verify", json={"email": "second.email@example.com", "code": login_code})
    assert login_ver.status_code == 200
    assert login_ver.json()["user_id"] == uid
    me_login = c.get("/auth/me", headers=auth_header(login_ver.json()["access_token"])).json()
    assert me_login["phone"] == "+919876502222"


def test_email_change_wrong_expired_superseded_and_cross_purpose_isolation(client, mail):
    c, session = client
    uid, h = _create_email_phone_user(
        client, session, mail, phone="+919876503333", email="cur.iso@example.com"
    )

    # 1. Request code1
    assert c.post("/users/me/email/change/request", json={"new_email": "new.iso@example.com"}, headers=h).status_code == 200
    # Immediate resend hits 60s cooldown -> 429
    r_cool = c.post("/users/me/email/change/request", json={"new_email": "new.iso@example.com"}, headers=h)
    assert r_cool.status_code == 429 and int(r_cool.headers.get("Retry-After", "0")) >= 1

    code1 = _extract_code(session, "new.iso@example.com", mail)

    # Cross-purpose test 1: EMAIL_CHANGE OTP must NEVER authenticate email login
    assert c.post("/auth/email/otp/verify", json={"email": "new.iso@example.com", "code": code1}).status_code == 401

    # 2. Request code2 after cooldown -> invalidates code1
    _age_change_codes(session, uid, 65)
    assert c.post("/users/me/email/change/request", json={"new_email": "new.iso@example.com"}, headers=h).status_code == 200
    code2 = _extract_code(session, "new.iso@example.com", mail)
    if code1 != code2:
        assert c.post(
            "/users/me/email/change/verify",
            json={"new_email": "new.iso@example.com", "code": code1},
            headers=h,
        ).status_code == 422

    # 3. Exhaust code2 via wrong attempts (max_attempts = 5)
    wrong = "000000" if code2 != "000000" else "111111"
    for _ in range(email_change_svc.EMAIL_CHANGE_MAX_ATTEMPTS):
        assert c.post(
            "/users/me/email/change/verify",
            json={"new_email": "new.iso@example.com", "code": wrong},
            headers=h,
        ).status_code == 422
    assert c.post(
        "/users/me/email/change/verify",
        json={"new_email": "new.iso@example.com", "code": code2},
        headers=h,
    ).status_code == 422
    assert c.get("/auth/me", headers=h).json()["email"] == "cur.iso@example.com"

    # 4. Expired code rejected 422 and old email preserved
    _age_change_codes(session, uid, 65)
    assert c.post("/users/me/email/change/request", json={"new_email": "new.iso@example.com"}, headers=h).status_code == 200
    code3 = _extract_code(session, "new.iso@example.com", mail)
    session.execute(
        text(
            "UPDATE email_verification_codes "
            "SET expires_at = UTC_TIMESTAMP() - INTERVAL 1 SECOND "
            "WHERE user_id=:u AND purpose='EMAIL_CHANGE' AND used_at IS NULL"
        ),
        {"u": uid},
    )
    session.flush()
    assert c.post(
        "/users/me/email/change/verify",
        json={"new_email": "new.iso@example.com", "code": code3},
        headers=h,
    ).status_code == 422
    assert c.get("/auth/me", headers=h).json()["email"] == "cur.iso@example.com"

    # 5. Cross-purpose test 2: EMAIL_LOGIN_OTP code for new.iso@example.com must NEVER verify email change
    assert c.post("/auth/email/otp/request", json={"email": "new.iso@example.com"}).status_code == 200
    login_code = _extract_code(session, "new.iso@example.com", mail)
    assert c.post(
        "/users/me/email/change/verify",
        json={"new_email": "new.iso@example.com", "code": login_code},
        headers=h,
    ).status_code == 422
    assert c.get("/auth/me", headers=h).json()["email"] == "cur.iso@example.com"


def test_email_change_rejects_duplicate_and_concurrent_claims(client, mail):
    c, session = client
    uid_a, h_a = _create_email_phone_user(
        client, session, mail, phone="+919876504441", email="owner.a@example.com"
    )
    uid_b, h_b = _create_email_phone_user(
        client, session, mail, phone="+919876504442", email="owner.b@example.com"
    )

    # A cannot request change to B's existing email -> 409 EMAIL_ALREADY_REGISTERED
    r_dup = c.post(
        "/users/me/email/change/request",
        json={"new_email": "owner.b@example.com"},
        headers=h_a,
    )
    assert r_dup.status_code == 409
    assert r_dup.json()["detail"]["code"] == "EMAIL_ALREADY_REGISTERED"

    # Concurrent claim race: both A and B request same unclaimed email; B verifies first -> A fails 409
    shared_target = "contested@example.com"
    assert c.post("/users/me/email/change/request", json={"new_email": shared_target}, headers=h_a).status_code == 200
    code_a = _extract_code(session, shared_target, mail)
    assert c.post("/users/me/email/change/request", json={"new_email": shared_target}, headers=h_b).status_code == 200
    code_b = _extract_code(session, shared_target, mail)

    assert c.post(
        "/users/me/email/change/verify",
        json={"new_email": shared_target, "code": code_b},
        headers=h_b,
    ).status_code == 200

    r_race_lose = c.post(
        "/users/me/email/change/verify",
        json={"new_email": shared_target, "code": code_a},
        headers=h_a,
    )
    assert r_race_lose.status_code == 409
    assert r_race_lose.json()["detail"]["code"] == "EMAIL_ALREADY_REGISTERED"
    # A still keeps original email
    assert c.get("/auth/me", headers=h_a).json()["email"] == "owner.a@example.com"


def test_email_change_smtp_failure_handled_by_outbox_retries(client):
    c, session = client

    class _FailingSmtp:
        name = "smtp"
        enabled = True

        def send(self, msg, *args, **kwargs):
            raise EmailSendError("retry", "Simulated SMTP transient error")

    email_providers.set_provider_for_tests(_FailingSmtp())
    try:
        tok = register_phone(c, "+919876505555")
        h = auth_header(tok["access_token"])
        r = c.post("/users/me/email/change/request", json={"new_email": "smtp.fail@example.com"}, headers=h)
        assert r.status_code == 200
        res = email_svc.process_outbox(session_factory=lambda: _Shared(session))
        assert res["retry"] == 1
        row = _outbox(session, tok["user_id"], "EMAIL_CHANGE_OTP")[0]
        assert row.status == "PENDING" and row.last_error == "retry"
    finally:
        email_providers.set_provider_for_tests(None)


def test_email_otp_rate_limits_dev_50_vs_production_stricter(client, mail, monkeypatch):
    c, session = client

    # 1. Local dev allows 50 requests/hour per email (subject to 7-request burst + 60s cooldown), blocks #51
    dev_email = "dev.limit50@example.com"
    dev_cool_key = f"emailotp:cool:email:{rl_svc.email_bucket_id(dev_email)}"
    for i in range(50):
        r = c.post("/auth/email/otp/request", json={"email": dev_email})
        assert r.status_code == 200, (i, r.text)
        if (i + 1) % email_otp_svc.EMAIL_OTP_RESEND_BURST_LIMIT == 0:
            # Expire the armed 60s burst cooldown in rate_limit_windows (hourly counter stays intact)
            updated = session.execute(
                text(
                    "UPDATE rate_limit_windows "
                    "SET window_start = window_start - INTERVAL 61 SECOND "
                    "WHERE bucket_key = :k"
                ),
                {"k": dev_cool_key},
            )
            assert updated.rowcount == 1
            session.flush()
    # Clear IP bucket before #51 so the 429 proves the independent per-email hourly cap
    session.execute(text("DELETE FROM rate_limit_windows WHERE bucket_key LIKE 'emailotp:req:ip:%'"))
    session.flush()
    r_dev_over = c.post("/auth/email/otp/request", json={"email": dev_email})
    assert r_dev_over.status_code == 429, r_dev_over.text
    assert "hour" in r_dev_over.json()["detail"].lower()

    # 2. Local dev per-IP limit allows 50 requests/hour on clean bucket, blocks #51
    session.execute(text("DELETE FROM rate_limit_windows WHERE bucket_key LIKE 'emailotp:req:ip:%'"))
    session.flush()
    for i in range(50):
        r = c.post("/auth/email/otp/request", json={"email": f"dev.ip{i}@example.com"})
        assert r.status_code == 200, (i, r.text)
    assert c.post("/auth/email/otp/request", json={"email": "dev.ip50@example.com"}).status_code == 429

    # 3. Production keeps strict 7/hr per email and 20/hr per IP even if dev env vars exist
    session.execute(text("DELETE FROM rate_limit_windows WHERE bucket_key LIKE 'emailotp:req:ip:%'"))
    session.flush()
    monkeypatch.setenv("RESTAMP_EMAIL_OTP_DEV_REQ_PER_EMAIL_HOUR", "999")
    monkeypatch.setenv("RESTAMP_EMAIL_OTP_DEV_REQ_PER_IP_HOUR", "999")
    monkeypatch.setattr(settings, "ENV", "production")

    prod_email = "prod.limit7@example.com"
    prod_cool_key = f"emailotp:cool:email:{rl_svc.email_bucket_id(prod_email)}"
    for i in range(7):
        r = c.post("/auth/email/otp/request", json={"email": prod_email})
        assert r.status_code == 200, (i, r.text)
    # 7th request armed the 60s burst cooldown; expire it to verify the independent 7/hr cap blocks #8
    updated = session.execute(
        text(
            "UPDATE rate_limit_windows "
            "SET window_start = window_start - INTERVAL 61 SECOND "
            "WHERE bucket_key = :k"
        ),
        {"k": prod_cool_key},
    )
    assert updated.rowcount == 1
    session.flush()
    r_prod_over = c.post("/auth/email/otp/request", json={"email": prod_email})
    assert r_prod_over.status_code == 429, r_prod_over.text
    assert "hour" in r_prod_over.json()["detail"].lower()

    # Already hit IP 7 times above + 1 blocked; 12 more across distinct emails reach 20, then #21 hits IP 429
    for i in range(12):
        r = c.post("/auth/email/otp/request", json={"email": f"prod.ip{i}@example.com"})
        assert r.status_code == 200, (i, r.text)
    assert c.post("/auth/email/otp/request", json={"email": "prod.ip.over@example.com"}).status_code == 429
