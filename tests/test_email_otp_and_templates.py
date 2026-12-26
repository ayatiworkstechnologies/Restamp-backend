"""Automated tests for real Email OTP login, mandatory phone onboarding,
and full email-template terminal verification script.

All SMTP sends use mocked `_FakeSMTPClient` / `MemoryProvider`; NO real email
is ever sent during pytest runs.
"""
from __future__ import annotations

import smtplib
from datetime import timedelta

import pytest
from sqlalchemy import text

from app.config import settings
from app.models import AuthIdentity, EmailOutbox, EmailVerificationCode, User, UserEmail
from app.services import email as email_svc
from app.services import email_otp as email_otp_svc
from app.services import email_providers, email_templates
from app.services.email_providers import MemoryProvider
from scripts import test_all_email_templates as tpl_script
from tests.conftest import auth_header, register_phone
from tests.test_admin import _admin
from tests.test_email import _Shared, _outbox, _run


@pytest.fixture()
def mail():
    provider = MemoryProvider()
    email_providers.set_provider_for_tests(provider)
    yield provider
    email_providers.set_provider_for_tests(None)


def _extract_email_login_code(session, email: str, mail_provider: MemoryProvider) -> str:
    """Deliver outbox via MemoryProvider and extract the 6-digit OTP code from the rendered text."""
    import re

    res = _run(session)
    assert res["sent"] >= 1
    msg, _ = mail_provider.sent[-1]
    assert msg.to == email
    m = re.search(r"\b(\d{6})\b", msg.text)
    assert m is not None, msg.text
    return m.group(1)


class _FakeSMTP:
    def __init__(self, log: list, fail_index: int | None = None):
        self._log = log
        self._fail_index = fail_index
        self._attempts = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self, context=None):
        pass

    def login(self, u, p):
        pass

    def noop(self):
        return (250, b"OK")

    def send_message(self, mime):
        idx = self._attempts
        self._attempts += 1
        if self._fail_index is not None and idx == self._fail_index:
            raise smtplib.SMTPResponseException(421, b"Simulated transient relay error")
        self._log.append((mime["To"], mime["Subject"]))
        return {}


# --- 1. Email OTP request, delivery, security, and verification ---


def test_email_otp_request_validation_fail_closed_and_delivery(client, mail):
    c, session = client

    # Existing phone OTP stays intact
    rp = c.post("/auth/otp/request", json={"phone": "+919876500123"})
    assert rp.status_code == 200 and rp.json().get("debug_code")

    # Invalid emails rejected 422
    for bad in ("notanemail", "a@b", "bad@@example.com", "user@localhost"):
        assert c.post("/auth/email/otp/request", json={"email": bad}).status_code == 422

    # Unconfigured provider -> fail closed 503
    email_providers.set_provider_for_tests(None)
    assert c.post("/auth/email/otp/request", json={"email": "new.login@example.com"}).status_code == 503

    # Active provider -> queues EMAIL_LOGIN_OTP, never leaks OTP in API response
    email_providers.set_provider_for_tests(mail)
    r = c.post("/auth/email/otp/request", json={"email": "  New.Login@Example.COM "})
    assert r.status_code == 200, r.text
    body = r.json()
    assert "debug_code" not in body and "otp" not in body and "code" not in body
    assert body["expires_in_seconds"] == email_otp_svc.EMAIL_OTP_TTL_SECONDS

    code_row = (
        session.query(EmailVerificationCode)
        .filter(
            EmailVerificationCode.email == "new.login@example.com",
            EmailVerificationCode.purpose == "LOGIN",
        )
        .one()
    )
    outbox_row = (
        session.query(EmailOutbox)
        .filter(
            EmailOutbox.to_email == "new.login@example.com",
            EmailOutbox.template == "EMAIL_LOGIN_OTP",
        )
        .one()
    )
    assert outbox_row.user_id is None  # no user created before verification!
    code = _extract_email_login_code(session, "new.login@example.com", mail)
    assert code != code_row.code_hash and code not in code_row.code_hash

    session.expire_all()
    assert session.get(EmailOutbox, outbox_row.id).status == "SENT"
    assert session.get(EmailOutbox, outbox_row.id).payload is None  # wiped after send


def test_email_otp_wrong_max_attempts_expired_reused_and_invalidation(client, mail):
    c, session = client
    email = "sec.check@example.com"

    # Issue code 1
    assert c.post("/auth/email/otp/request", json={"email": email}).status_code == 200
    code1 = _extract_email_login_code(session, email, mail)

    # Requests 2..7 succeed under the 7-request burst policy; request 8 hits 60s cooldown -> 429
    for _ in range(2, email_otp_svc.EMAIL_OTP_RESEND_BURST_LIMIT + 1):
        assert c.post("/auth/email/otp/request", json={"email": email}).status_code == 200
    r_cool = c.post("/auth/email/otp/request", json={"email": email})
    assert r_cool.status_code == 429 and int(r_cool.headers.get("Retry-After", "0")) >= 1

    # Advance past cooldown and issue code 2 -> invalidates code 1!
    session.execute(
        text("UPDATE email_verification_codes SET created_at = created_at - INTERVAL 65 SECOND WHERE email=:e"),
        {"e": email},
    )
    session.execute(
        text(
            "UPDATE rate_limit_windows SET window_start = window_start - INTERVAL 65 SECOND "
            "WHERE bucket_key LIKE 'emailotp:cool:email:%'"
        )
    )
    session.flush()
    assert c.post("/auth/email/otp/request", json={"email": email}).status_code == 200
    code2 = _extract_email_login_code(session, email, mail)

    if code1 != code2:
        assert c.post("/auth/email/otp/verify", json={"email": email, "code": code1}).status_code == 401

    # Wrong code increments attempts up to max_attempts -> exhausts code2
    wrong = "000000" if code2 != "000000" else "111111"
    for _ in range(email_otp_svc.EMAIL_OTP_MAX_ATTEMPTS):
        assert c.post("/auth/email/otp/verify", json={"email": email, "code": wrong}).status_code == 401
    # Even real code2 is now dead!
    assert c.post("/auth/email/otp/verify", json={"email": email, "code": code2}).status_code == 401

    # Expired OTP rejected 401
    session.execute(
        text("UPDATE email_verification_codes SET created_at = created_at - INTERVAL 65 SECOND WHERE email=:e"),
        {"e": email},
    )
    session.flush()
    assert c.post("/auth/email/otp/request", json={"email": email}).status_code == 200
    code3 = _extract_email_login_code(session, email, mail)
    session.execute(
        text("UPDATE email_verification_codes SET expires_at = UTC_TIMESTAMP() - INTERVAL 1 SECOND WHERE email=:e AND used_at IS NULL"),
        {"e": email},
    )
    session.flush()
    assert c.post("/auth/email/otp/verify", json={"email": email, "code": code3}).status_code == 401

    # Single-use verification
    session.execute(
        text("UPDATE email_verification_codes SET created_at = created_at - INTERVAL 65 SECOND WHERE email=:e"),
        {"e": email},
    )
    session.flush()
    assert c.post("/auth/email/otp/request", json={"email": email}).status_code == 200
    code4 = _extract_email_login_code(session, email, mail)
    ok_resp = c.post("/auth/email/otp/verify", json={"email": email, "code": code4})
    assert ok_resp.status_code == 200 and ok_resp.json()["profile_completed"] is False
    # Reusing code4 is rejected 401
    assert c.post("/auth/email/otp/verify", json={"email": email, "code": code4}).status_code == 401


def test_email_otp_hourly_rate_limit_and_admin_refusal(client, mail):
    c, session = client
    _, admin_uid = _admin(c, session)
    session.add(AuthIdentity(user_id=admin_uid, provider="email", provider_identifier="admin.otp@restamp.in"))
    session.flush()

    # Anti-enumeration: request returns same 200 even for admin account, but verify refuses 401
    assert c.post("/auth/email/otp/request", json={"email": "admin.otp@restamp.in"}).status_code == 200
    adm_code = _extract_email_login_code(session, "admin.otp@restamp.in", mail)
    assert c.post("/auth/email/otp/verify", json={"email": "admin.otp@restamp.in", "code": adm_code}).status_code == 401

    # Hourly per-email rate limit in local dev (50/hr)
    session.execute(text("DELETE FROM rate_limit_windows WHERE bucket_key LIKE 'emailotp:req:ip:%'"))
    session.flush()
    rl_email = "ratelimit.user@example.com"
    for idx in range(email_otp_svc.email_otp_per_email_limit_hour()):
        r = c.post("/auth/email/otp/request", json={"email": rl_email})
        assert r.status_code == 200, (idx, r.text)
        session.execute(
            text("UPDATE email_verification_codes SET created_at = created_at - INTERVAL 61 SECOND WHERE email=:e"),
            {"e": rl_email},
        )
        # Simulate waiting past the 60-second burst cooldown after every 7th request
        if (idx + 1) % email_otp_svc.EMAIL_OTP_RESEND_BURST_LIMIT == 0:
            session.execute(
                text(
                    "UPDATE rate_limit_windows SET window_start = window_start - INTERVAL 61 SECOND "
                    "WHERE bucket_key LIKE 'emailotp:cool:email:%'"
                )
            )
        session.flush()
    assert c.post("/auth/email/otp/request", json={"email": rl_email}).status_code == 429


# --- 2. Conditional Details / Onboarding & Account Uniqueness ---


def test_email_onboarding_requires_phone_rejects_duplicates_and_preserves_roles(client, mail):
    c, session = client

    # Existing phone user owns +919876543211 (plus unverified contact email decoy)
    existing_tok = register_phone(c, "+919876543211")
    existing_uid = existing_tok["user_id"]
    assert c.post(
        "/auth/complete-registration",
        json={"display_name": "Existing Owner", "role": "OWNER", "email": "decoy@example.com"},
        headers=auth_header(existing_tok["access_token"]),
    ).status_code == 200

    # Email login with decoy@example.com does NOT take over existing phone account!
    assert c.post("/auth/email/otp/request", json={"email": "decoy@example.com"}).status_code == 200
    code = _extract_email_login_code(session, "decoy@example.com", mail)
    ver = c.post("/auth/email/otp/verify", json={"email": "decoy@example.com", "code": code})
    assert ver.status_code == 200
    new_tok = ver.json()
    new_uid = new_tok["user_id"]
    assert new_uid != existing_uid
    assert new_tok["profile_completed"] is False
    h_new = auth_header(new_tok["access_token"])

    # Onboarding Scenario B: missing name -> 422
    assert c.post(
        "/auth/complete-registration",
        json={"display_name": "   ", "role": "BUYER", "phone": "+919876543299"},
        headers=h_new,
    ).status_code == 422

    # Missing phone on email account -> 422
    r_no_phone = c.post(
        "/auth/complete-registration",
        json={"display_name": "Email User", "role": "BUYER"},
        headers=h_new,
    )
    assert r_no_phone.status_code == 422

    # Invalid phone format -> 422
    assert c.post(
        "/auth/complete-registration",
        json={"display_name": "Email User", "role": "BUYER", "phone": "12345"},
        headers=h_new,
    ).status_code == 422

    # Existing phone number owned by another account -> 409 Conflict with PHONE_ALREADY_REGISTERED
    r_dup_phone = c.post(
        "/auth/complete-registration",
        json={"display_name": "Email User", "role": "BUYER", "phone": "+919876543211"},
        headers=h_new,
    )
    assert r_dup_phone.status_code == 409
    dup_detail = r_dup_phone.json()["detail"]
    assert isinstance(dup_detail, dict)
    assert dup_detail["code"] == "PHONE_ALREADY_REGISTERED"
    assert dup_detail["message"] == (
        "This phone number is already associated with an account. Please log in using your existing account."
    )

    # Valid mandatory phone + name + DEALER role completes onboarding and welcomes user
    r_done = c.post(
        "/auth/complete-registration",
        json={"display_name": "Priya Nair", "role": "DEALER", "phone": "+919876543288"},
        headers=h_new,
    )
    assert r_done.status_code == 200, r_done.text
    me = r_done.json()
    assert me["profile_completed"] is True
    assert me["phone"] == "+919876543288"
    assert me["email"] == "decoy@example.com"
    assert me["email_verified"] is True
    assert me["role"] is None
    assert me["pending_role"] == "BROKER"
    assert me["available_roles"] == []
    assert set(me["providers"]) == {"email", "phone"}
    assert len(_outbox(session, new_uid, "ACCOUNT_WELCOME")) == 1

    # Other 409 conflicts on complete-registration (already completed) MUST NOT emit PHONE_ALREADY_REGISTERED
    r_again = c.post(
        "/auth/complete-registration",
        json={"display_name": "Priya Nair", "role": "BUYER", "phone": "+919876543288"},
        headers=h_new,
    )
    assert r_again.status_code == 409
    assert r_again.json()["detail"] == "Registration is already completed"

    # Re-login with same email returns existing completed account (preserves phone + roles!)
    session.execute(
        text("UPDATE email_verification_codes SET created_at = created_at - INTERVAL 65 SECOND WHERE email='decoy@example.com'"),
    )
    session.flush()
    assert c.post("/auth/email/otp/request", json={"email": "decoy@example.com"}).status_code == 200
    code_re = _extract_email_login_code(session, "decoy@example.com", mail)
    ver_re = c.post("/auth/email/otp/verify", json={"email": "decoy@example.com", "code": code_re})
    assert ver_re.status_code == 200
    assert ver_re.json()["user_id"] == new_uid
    assert ver_re.json()["profile_completed"] is True
    assert ver_re.json()["role"] is None
    assert ver_re.json()["pending_role"] == "BROKER"
    me_re = c.get("/auth/me", headers=auth_header(ver_re.json()["access_token"]))
    assert me_re.status_code == 200
    assert me_re.json()["phone"] == "+919876543288"
    assert set(me_re.json()["providers"]) == {"email", "phone"}


def test_phone_onboarding_allows_optional_email(client, mail):
    c, _ = client
    tok = register_phone(c, "+919876543277")
    assert tok["profile_completed"] is False
    r = c.post(
        "/auth/complete-registration",
        json={"display_name": "Phone Only User", "role": "OWNER"},
        headers=auth_header(tok["access_token"]),
    )
    assert r.status_code == 200, r.text
    me = r.json()
    assert me["profile_completed"] is True
    assert me["phone"] == "+919876543277"
    assert me["email"] is None
    assert me["role"] is None
    assert me["pending_role"] == "OWNER"
    assert me["available_roles"] == []


# --- 3. All email templates CLI test script & safety checks ---


def test_all_email_templates_script_coverage_safety_and_error_handling(monkeypatch, capsys):
    all_names = tpl_script.all_template_names()
    expected = set(email_templates.TEMPLATES.keys()) | set(email_templates.TRANSACTIONAL_TEMPLATES.keys())
    assert set(all_names) == expected
    assert "EMAIL_LOGIN_OTP" in all_names
    assert "VERIFY_EMAIL" in all_names
    assert "SMTP_TEST" in all_names

    # Dry-run renders every single template cleanly without SMTP
    assert tpl_script.main(["--dry-run"]) == 0
    dry_out = capsys.readouterr().out
    assert f"Total: {len(expected)}" in dry_out
    assert f"Passed: {len(expected)}" in dry_out
    assert "Failed: 0" in dry_out

    # Requires RESTAMP_SMTP_TEST_RECIPIENT and refuses --to mismatch
    monkeypatch.setattr(settings, "EMAIL_PROVIDER", "smtp")
    monkeypatch.setattr(settings, "EMAIL_FROM", "noreply@restamp.in")
    monkeypatch.setattr(settings, "SMTP_HOST", "mail.example.com")
    monkeypatch.setattr(settings, "SMTP_PORT", 465)
    monkeypatch.setattr(settings, "SMTP_SECURITY", "ssl")
    monkeypatch.setattr(settings, "SMTP_USERNAME", "smtp-user")
    monkeypatch.setattr(settings, "SMTP_PASSWORD", "smtp-secret")
    monkeypatch.setattr(settings, "SMTP_TEST_RECIPIENT", "")
    assert tpl_script.main(["--delay", "0"]) == 2
    capsys.readouterr()

    monkeypatch.setattr(settings, "SMTP_TEST_RECIPIENT", "qa@restamp.in")
    assert tpl_script.main(["--to", "customer@outside.com", "--delay", "0"]) == 2
    capsys.readouterr()

    # Partial failure continues testing remaining templates & exits 1
    sent_log: list = []
    fake_partial = _FakeSMTP(sent_log, fail_index=2)
    monkeypatch.setattr(smtplib, "SMTP_SSL", lambda *a, **k: fake_partial)
    assert tpl_script.main(["--delay", "0"]) == 1
    fail_out = capsys.readouterr().out
    assert f"Passed: {len(expected) - 1}" in fail_out
    assert "Failed: 1" in fail_out
    assert "smtp-secret" not in fail_out

    # Full pass with mocked SMTP_SSL strictly targeting qa@restamp.in
    sent_log.clear()
    monkeypatch.setattr(smtplib, "SMTP_SSL", lambda *a, **k: _FakeSMTP(sent_log))
    assert tpl_script.main(["--delay", "0"]) == 0
    pass_out = capsys.readouterr().out
    assert f"Passed: {len(expected)}" in pass_out
    assert "Failed: 0" in pass_out
    assert len(sent_log) == len(expected)
    assert all(to == "qa@restamp.in" for to, _ in sent_log)
