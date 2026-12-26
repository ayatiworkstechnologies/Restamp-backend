"""Regression tests for the 7-request Email OTP burst + 60-second cooldown policy.

Runs against the local test DB (`restamp_test`) using `MemoryProvider`.
No real emails are sent and no production DB is ever touched.
"""
from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from app.db import SessionLocal
from app.models import AuthIdentity, EmailVerificationCode, RateLimitWindow, User
from app.services import email_otp as email_otp_svc
from app.services import email_providers
from app.services import rate_limit as rl_svc
from app.services.email_providers import MemoryProvider
from tests.test_email import _run


@pytest.fixture()
def mail():
    provider = MemoryProvider()
    email_providers.set_provider_for_tests(provider)
    yield provider
    email_providers.set_provider_for_tests(None)


def _clear_ip_limits(db):
    db.execute(text("DELETE FROM rate_limit_windows WHERE bucket_key LIKE 'emailotp:req:ip:%'"))
    db.flush()


def _cooldown_row(db, norm_email: str):
    key = f"emailotp:cool:email:{rl_svc.email_bucket_id(norm_email)}"
    return db.query(RateLimitWindow).filter(RateLimitWindow.bucket_key == key).first()


def _burst_row(db, norm_email: str):
    key = f"emailotp:burst:email:{rl_svc.email_bucket_id(norm_email)}"
    return db.query(RateLimitWindow).filter(RateLimitWindow.bucket_key == key).first()


def _extract_otp(db, mail_provider: MemoryProvider, email: str) -> str:
    _run(db)
    msg, _ = mail_provider.sent[-1]
    assert msg.to == email
    m = re.search(r"\b(\d{6})\b", msg.text)
    assert m is not None
    return m.group(1)


def test_seven_requests_succeed_eighth_triggers_60s_cooldown_and_resets_after_expiry(client, mail):
    c, db = client
    _clear_ip_limits(db)
    email = "burst.cooldown@example.com"

    # Requests 1..7 succeed immediately with no 60-second cooldown
    for i in range(1, 8):
        r = c.post("/auth/email/otp/request", json={"email": email})
        assert r.status_code == 200, (i, r.text)
        if i < 7:
            assert _cooldown_row(db, email) is None

    # After request 7, cooldown is armed for 60s
    cool = _cooldown_row(db, email)
    assert cool is not None
    assert cool.hit_count == 7

    # Request 8 is rejected with clear cooldown message and Retry-After
    r8 = c.post("/auth/email/otp/request", json={"email": email})
    assert r8.status_code == 429, r8.text
    assert "wait" in r8.json()["detail"].lower()
    assert "second" in r8.json()["detail"].lower()
    retry_after = int(r8.headers["Retry-After"])
    assert 1 <= retry_after <= 60

    # Another request during cooldown is also rejected without extending cooldown
    orig_until = cool.window_start
    r9 = c.post("/auth/email/otp/request", json={"email": email})
    assert r9.status_code == 429
    db.expire(cool)
    assert cool.window_start == orig_until

    # Simulate cooldown expiry (61s passed) -> resets burst counter & allows requests again
    cool.window_start = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0) - timedelta(seconds=1)
    db.flush()

    r_after = c.post("/auth/email/otp/request", json={"email": email})
    assert r_after.status_code == 200, r_after.text
    burst = _burst_row(db, email)
    assert burst is not None and burst.hit_count == 1
    assert _cooldown_row(db, email) is None


def test_deleting_otp_rows_cannot_bypass_burst_or_cooldown(client, mail):
    c, db = client
    _clear_ip_limits(db)
    email = "delete.bypass@example.com"

    for i in range(7):
        r = c.post("/auth/email/otp/request", json={"email": email})
        assert r.status_code == 200, (i, r.text)
        # Wipe all OTP rows after every request to simulate row cleanup/deletion
        db.query(EmailVerificationCode).filter(EmailVerificationCode.email == email).delete()
        db.flush()

    blocked = c.post("/auth/email/otp/request", json={"email": email})
    assert blocked.status_code == 429, blocked.text
    assert "Retry-After" in blocked.headers


def test_hourly_limit_remains_enforced_independently_after_cooldown_resets(client, mail, monkeypatch):
    c, db = client
    _clear_ip_limits(db)
    email = "hourly.cap@example.com"
    monkeypatch.setattr(email_otp_svc, "email_otp_per_email_limit_hour", lambda: 9)

    # First burst of 7 succeeds
    for i in range(7):
        assert c.post("/auth/email/otp/request", json={"email": email}).status_code == 200, i

    # Expire cooldown
    cool = _cooldown_row(db, email)
    assert cool is not None
    cool.window_start = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0) - timedelta(seconds=1)
    db.flush()

    # Requests 8 & 9 succeed (hourly limit is 9)
    assert c.post("/auth/email/otp/request", json={"email": email}).status_code == 200
    assert c.post("/auth/email/otp/request", json={"email": email}).status_code == 200

    # Request 10 is blocked by independent hourly cap even though burst count is only 2!
    r10 = c.post("/auth/email/otp/request", json={"email": email})
    assert r10.status_code == 429, r10.text
    assert "hour" in r10.json()["detail"].lower()
    assert int(r10.headers["Retry-After"]) >= 1


def test_login_and_registration_flows_share_same_cooldown_policy(client, mail):
    c, db = client
    _clear_ip_limits(db)
    # Seed an existing verified user for login flow
    now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
    u = User(display_name="Existing Login User", status="active", created_at=now)
    db.add(u)
    db.flush()
    existing_email = "existing.login@example.com"
    db.add(AuthIdentity(user_id=u.id, provider="email", provider_identifier=existing_email))
    db.flush()

    for target_email in (existing_email, "brandnew.reg@example.com"):
        _clear_ip_limits(db)
        for i in range(7):
            assert c.post("/auth/email/otp/request", json={"email": target_email}).status_code == 200, (target_email, i)
        r8 = c.post("/auth/email/otp/request", json={"email": target_email})
        assert r8.status_code == 429, (target_email, r8.text)

    # Latest OTP for the registration email still verifies cleanly (security intact)
    code = _extract_otp(db, mail, "brandnew.reg@example.com")
    ver = c.post("/auth/email/otp/verify", json={"email": "brandnew.reg@example.com", "code": code})
    assert ver.status_code == 200
    assert ver.json()["requires_registration"] is True


def test_concurrent_requests_cannot_exceed_seven_limit(mail):
    """Fire 10 concurrent OTP requests on independent DB sessions against MySQL;
    the per-email named lock must allow strictly 7 and reject 3 with HTTP 429."""
    email = "concurrent.burst@example.com"
    email_hash = rl_svc.email_bucket_id(email)
    bucket_keys = (
        f"emailotp:lock:email:{email_hash}",
        f"emailotp:burst:email:{email_hash}",
        f"emailotp:cool:email:{email_hash}",
        f"emailotp:req:email:{email_hash}",
    )

    def _cleanup():
        s = SessionLocal()
        try:
            s.query(EmailVerificationCode).filter(EmailVerificationCode.email == email).delete(synchronize_session=False)
            s.query(RateLimitWindow).filter(RateLimitWindow.bucket_key.in_(bucket_keys)).delete(synchronize_session=False)
            s.execute(text("DELETE FROM email_outbox WHERE to_email = :e"), {"e": email})
            s.commit()
        finally:
            s.close()

    _cleanup()
    try:
        def _worker(_idx):
            s = SessionLocal()
            try:
                email_otp_svc.request_email_otp(s, email, request=None)
                return (200, "ok")
            except Exception as exc:
                code = getattr(exc, "status_code", None)
                detail = getattr(exc, "detail", str(exc))
                if code is None:
                    return (500, f"{type(exc).__name__}:{exc}")
                return (code, detail)
            finally:
                s.close()

        with ThreadPoolExecutor(max_workers=10) as pool:
            results = list(pool.map(_worker, range(10)))
        statuses = [r[0] for r in results]
        assert statuses.count(200) == 7, results
        assert statuses.count(429) == 3, results
    finally:
        _cleanup()


def test_production_hourly_limit_is_seven(monkeypatch):
    """Production email OTP per-email hourly cap must resolve strictly to 7."""
    from app import config as cfg

    monkeypatch.setattr(cfg, "is_production", lambda: True)
    monkeypatch.delenv("RESTAMP_EMAIL_OTP_PROD_REQ_PER_EMAIL_HOUR", raising=False)
    assert cfg.email_otp_per_email_limit_hour() == 7

    # Higher env override cannot exceed the 7/hour production ceiling
    monkeypatch.setenv("RESTAMP_EMAIL_OTP_PROD_REQ_PER_EMAIL_HOUR", "99")
    assert cfg.email_otp_per_email_limit_hour() == 7

    # Lower env override is still honoured
    monkeypatch.setenv("RESTAMP_EMAIL_OTP_PROD_REQ_PER_EMAIL_HOUR", "4")
    assert cfg.email_otp_per_email_limit_hour() == 4


def test_superseded_queued_email_cancelled_before_smtp_and_template_shows_ist(client, mail):
    """Resending cancels pending EMAIL_LOGIN_OTP outbox rows immediately AND
    _deliver() drops any code invalidated between _prepare() and SMTP handoff."""
    from app.models import EmailOutbox
    from app.services import email as email_svc

    c, db = client
    _clear_ip_limits(db)
    email = "cancel.stale@example.com"

    # 1. Request OTP #1 -> pending outbox row exists
    assert c.post("/auth/email/otp/request", json={"email": email}).status_code == 200
    ob1 = db.query(EmailOutbox).filter(EmailOutbox.to_email == email).order_by(EmailOutbox.id.asc()).first()
    assert ob1 is not None and ob1.status == "PENDING"

    # Template renders IST timestamp and latest-email warning
    msg1, reason1 = email_svc._prepare(db, ob1)
    assert msg1 is not None and reason1 is None
    assert "IST" in msg1.text
    assert "use the latest email" in msg1.text.lower()
    assert "no longer valid" in msg1.text.lower()

    # 2. Request OTP #2 -> ob1 (still PENDING) is immediately cancelled & payload wiped
    assert c.post("/auth/email/otp/request", json={"email": email}).status_code == 200
    db.expire(ob1)
    assert ob1.status == "FAILED"
    assert ob1.last_error == "superseded"
    assert ob1.payload is None

    # 3. Simulate ob2 already claimed as PROCESSING (attempts=1), then OTP #3 supersedes it before SMTP send
    ob2 = db.query(EmailOutbox).filter(EmailOutbox.to_email == email, EmailOutbox.status == "PENDING").one()
    ob2.status = "PROCESSING"
    ob2.attempts = 1
    db.commit()
    assert c.post("/auth/email/otp/request", json={"email": email}).status_code == 200
    sent_before = len(mail.sent)
    outcome = email_svc._deliver(db, int(ob2.id), 1, mail)
    assert outcome == "dropped"
    assert len(mail.sent) == sent_before
    db.expire(ob2)
    assert ob2.last_error == "superseded"
    assert ob2.payload is None


def test_structured_rejection_diagnostic_reasons_never_leak_pii(client, mail, caplog):
    """Verify all 7 diagnostic rejection reasons are logged cleanly without
    exposing plaintext emails, OTP codes, hashes, or tokens."""
    import logging
    from app.models import AdminCredential

    c, db = client
    _clear_ip_limits(db)
    email = "diag.check@example.com"
    caplog.set_level(logging.INFO, logger="restamp.email_otp")

    # 1. no_active_record
    assert c.post("/auth/email/otp/verify", json={"email": email, "code": "111111"}).status_code == 401
    assert any("reason=no_active_record" in rec.message for rec in caplog.records)

    # Issue OTP #1 then resend OTP #2 -> OTP #1 is matches_superseded
    assert c.post("/auth/email/otp/request", json={"email": email}).status_code == 200
    code1 = _extract_otp(db, mail, email)
    assert c.post("/auth/email/otp/request", json={"email": email}).status_code == 200
    code2 = _extract_otp(db, mail, email)

    caplog.clear()
    assert c.post("/auth/email/otp/verify", json={"email": email, "code": code1}).status_code == 401
    assert any("reason=matches_superseded" in rec.message for rec in caplog.records)

    # mismatch
    caplog.clear()
    wrong_code = "000000" if code2 != "000000" else "999999"
    assert c.post("/auth/email/otp/verify", json={"email": email, "code": wrong_code}).status_code == 401
    assert any("reason=mismatch" in rec.message for rec in caplog.records)

    # Verify latest succeeds, then replay -> already_consumed
    assert c.post("/auth/email/otp/verify", json={"email": email, "code": code2}).status_code == 200
    caplog.clear()
    assert c.post("/auth/email/otp/verify", json={"email": email, "code": code2}).status_code == 401
    assert any("reason=already_consumed" in rec.message for rec in caplog.records)

    # expired
    assert c.post("/auth/email/otp/request", json={"email": email}).status_code == 200
    code3 = _extract_otp(db, mail, email)
    rec3 = db.query(EmailVerificationCode).filter(EmailVerificationCode.email == email, EmailVerificationCode.purpose == "LOGIN", EmailVerificationCode.used_at.is_(None)).one()
    rec3.expires_at = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0) - timedelta(seconds=1)
    db.flush()
    caplog.clear()
    assert c.post("/auth/email/otp/verify", json={"email": email, "code": code3}).status_code == 401
    assert any("reason=expired" in rec.message for rec in caplog.records)

    # max_attempts
    rec3.expires_at = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0) + timedelta(minutes=5)
    rec3.attempts = email_otp_svc.EMAIL_OTP_MAX_ATTEMPTS
    db.flush()
    caplog.clear()
    assert c.post("/auth/email/otp/verify", json={"email": email, "code": code3}).status_code == 401
    assert any("reason=max_attempts" in rec.message for rec in caplog.records)

    # Ensure NO PII/OTP leaked in any diagnostic record
    joined = "\n".join(rec.message for rec in caplog.records)
    assert email not in joined
    assert code1 not in joined
    assert code2 not in joined
    assert code3 not in joined

    # admin_blocked
    admin_email = "admin.diag@example.com"
    now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
    au = User(display_name="Admin Diag", status="active", created_at=now)
    db.add(au)
    db.flush()
    from app.models import AdminAccount

    db.add(AdminAccount(user_id=au.id, admin_role="SUPER_ADMIN"))
    db.flush()
    db.add(AdminCredential(user_id=au.id, username=admin_email, password_hash="x", password_updated_at=now))
    db.flush()
    assert c.post("/auth/email/otp/request", json={"email": admin_email}).status_code == 200
    adm_code = _extract_otp(db, mail, admin_email)
    caplog.clear()
    assert c.post("/auth/email/otp/verify", json={"email": admin_email, "code": adm_code}).status_code == 401
    assert any("reason=admin_blocked" in rec.message for rec in caplog.records)
    assert admin_email not in "\n".join(rec.message for rec in caplog.records)
    assert adm_code not in "\n".join(rec.message for rec in caplog.records)
