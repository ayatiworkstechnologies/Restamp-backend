"""Comprehensive automated tests for RESTAMP SMTP hardening, branded transactional
templates, workflow email triggers, and safe test tooling.

All SMTP transports are mocked in-process (`_FakeSMTPClient` /
`MemoryProvider`) so NO real email is ever transmitted during pytest runs.
"""
from __future__ import annotations

import smtplib
import ssl
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from app.config import settings
from app.models import Plan, Subscription, UserEmail
from app.services import email as email_svc
from app.services import email_providers, email_templates
from app.services import reminders as reminders_svc
from app.services.email_providers import EmailMessage, EmailSendError, MemoryProvider, SmtpProvider
from scripts import test_smtp as test_smtp_script
from tests.conftest import (
    admin_verify,
    auth_header,
    ccavenue_checkout_and_verify,
    fresh_pincode,
    grant_test_posting_plan,
    grant_test_role,
    register_phone,
)
from tests.test_admin import _admin, _audits
from tests.test_email import _Shared, _outbox, _run, _verify
from tests.test_location_master import _by_pin, _link, _user as _loc_user, master  # noqa: F401
from tests.test_payments import _user as _pay_user  # noqa: F401
from tests.test_visits import _owner


@pytest.fixture()
def mail():
    provider = MemoryProvider()
    email_providers.set_provider_for_tests(provider)
    yield provider
    email_providers.set_provider_for_tests(None)


def _listing_payload(c, title="Email Flow Villa"):
    return {
        "latitude": 13.0827,
        "longitude": 80.2707,
        "title": title,
        "transaction_type": "BUY",
        "property_type": "APARTMENT",
        "price_rupees": 5500000,
        "locality": "Adyar",
        "city": "Chennai",
        "pincode": fresh_pincode(c),
    }


class _FakeSMTPClient:
    def __init__(self, log: list, host: str, port: int, timeout: float = 15, context=None, *,
                 ssl_mode: bool = False, fail_login=None, fail_send=None):
        self._log = log
        self._fail_login = fail_login
        self._fail_send = fail_send
        self._log.append(("CONNECT", ssl_mode, host, port, timeout, context is not None))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._log.append(("QUIT",))
        return False

    def starttls(self, context=None):
        self._log.append(("STARTTLS", context is not None))

    def login(self, user, password):
        if self._fail_login is not None:
            raise self._fail_login
        self._log.append(("LOGIN", user, "***"))

    def noop(self):
        self._log.append(("NOOP",))
        return (250, b"OK")

    def send_message(self, mime):
        if self._fail_send is not None:
            raise self._fail_send
        self._log.append(("SEND", mime["From"], mime["To"], mime["Reply-To"], mime["Subject"], mime["Date"], mime["Message-ID"]))
        return {}


# --- 1. SMTP configuration, security modes, connection check & injection guards ---


def test_smtp_provider_configuration_validation(monkeypatch):
    email_providers.set_provider_for_tests(None)
    monkeypatch.setattr(settings, "EMAIL_PROVIDER", "smtp")
    monkeypatch.setattr(settings, "EMAIL_FROM", "noreply@restamp.in")
    monkeypatch.setattr(settings, "EMAIL_FROM_NAME", "RESTAMP")
    monkeypatch.setattr(settings, "EMAIL_SUPPORT", "support@restamp.in")
    monkeypatch.setattr(settings, "SMTP_HOST", "email-smtp.ap-south-1.amazonaws.com")
    monkeypatch.setattr(settings, "SMTP_USERNAME", "AKIAEXAMPLE")
    monkeypatch.setattr(settings, "SMTP_PASSWORD", "super-secret-smtp-pass")

    # auto + 587 -> starttls
    monkeypatch.setattr(settings, "SMTP_PORT", 587)
    monkeypatch.setattr(settings, "SMTP_SECURITY", "auto")
    p587 = email_providers.get_provider()
    assert isinstance(p587, SmtpProvider)
    assert p587._effective_security() == "starttls"

    # auto + 465 -> ssl
    monkeypatch.setattr(settings, "SMTP_PORT", 465)
    p465 = email_providers.get_provider()
    assert isinstance(p465, SmtpProvider)
    assert p465._effective_security() == "ssl"

    # invalid security -> DisabledProvider
    monkeypatch.setattr(settings, "SMTP_SECURITY", "plaintext")
    assert not email_providers.get_provider().enabled

    # invalid port -> DisabledProvider
    monkeypatch.setattr(settings, "SMTP_SECURITY", "starttls")
    monkeypatch.setattr(settings, "SMTP_PORT", 70000)
    assert not email_providers.get_provider().enabled

    # mismatched username/password -> DisabledProvider
    monkeypatch.setattr(settings, "SMTP_PORT", 587)
    monkeypatch.setattr(settings, "SMTP_PASSWORD", "")
    assert not email_providers.get_provider().enabled


def test_smtp_starttls_ssl_check_connection_and_send(monkeypatch):
    calls: list = []
    monkeypatch.setattr(
        smtplib,
        "SMTP",
        lambda host, port, timeout=15: _FakeSMTPClient(calls, host, port, timeout, ssl_mode=False),
    )
    monkeypatch.setattr(
        smtplib,
        "SMTP_SSL",
        lambda host, port, timeout=15, context=None: _FakeSMTPClient(calls, host, port, timeout, context=context, ssl_mode=True),
    )

    p587 = SmtpProvider(
        "smtp.example.com", 587, "user587", "secret-pass",
        "noreply@restamp.in", "RESTAMP", 10.0, security="auto", reply_to="help@restamp.in",
    )
    conn = p587.check_connection()
    assert conn == {
        "connected": True,
        "authenticated": True,
        "security": "starttls",
        "host": "smtp.example.com",
        "port": 587,
    }
    mid = p587.send(
        EmailMessage("buyer@example.com", "Line\nBreak Subject", "Plain text", "<html>HTML</html>"),
        "idemp-key-1",
    )
    assert mid and "@" in mid
    assert ("STARTTLS", True) in calls
    send_evt = [c for c in calls if c[0] == "SEND"][0]
    assert send_evt[2] == "buyer@example.com"
    assert send_evt[3] == "help@restamp.in"
    assert "\n" not in send_evt[4] and "\r" not in send_evt[4]
    assert send_evt[5]  # Date header

    # Implicit TLS on 465 does not call STARTTLS
    calls.clear()
    p465 = SmtpProvider(
        "smtp.example.com", 465, "user465", "secret-pass",
        "noreply@restamp.in", "RESTAMP", 10.0, security="ssl",
    )
    assert p465.check_connection()["security"] == "ssl"
    assert ("STARTTLS", True) not in calls
    assert any(c[:2] == ("CONNECT", True) for c in calls)


def test_smtp_error_mapping_and_crlf_recipient_rejection(monkeypatch, caplog):
    p = SmtpProvider("smtp.example.com", 587, "ak-user", "secret-smtp-value", "noreply@restamp.in", "RESTAMP", 5.0)

    # Header injection blocked cleanly
    with pytest.raises(EmailSendError) as ei:
        p.send(EmailMessage("victim@example.com\r\nBcc: evil@example.com", "Sub", "Txt", "<p>H</p>"), "k1")
    assert ei.value.kind == "recipient"

    # Auth error -> config, and credentials never leak into exception or logs
    monkeypatch.setattr(
        smtplib,
        "SMTP",
        lambda host, port, timeout=15: _FakeSMTPClient(
            [], host, port, timeout,
            fail_login=smtplib.SMTPAuthenticationError(535, b"5.7.8 Authentication credentials invalid secret-smtp-value"),
        ),
    )
    with pytest.raises(EmailSendError) as auth_err:
        p.check_connection()
    assert auth_err.value.kind == "config"
    assert "secret-smtp-value" not in str(auth_err.value)
    assert "secret-smtp-value" not in caplog.text

    # SSL verification error -> config
    monkeypatch.setattr(
        smtplib,
        "SMTP",
        lambda host, port, timeout=15: (_ for _ in ()).throw(ssl.SSLError("cert mismatch")),
    )
    with pytest.raises(EmailSendError) as ssl_err:
        p.check_connection()
    assert ssl_err.value.kind == "config"

    # Transient socket error -> retry
    monkeypatch.setattr(
        smtplib,
        "SMTP",
        lambda host, port, timeout=15: (_ for _ in ()).throw(OSError("connection timed out")),
    )
    with pytest.raises(EmailSendError) as net_err:
        p.check_connection()
    assert net_err.value.kind == "retry"

    # Relay rate-limit 421 -> rate_limit
    monkeypatch.setattr(
        smtplib,
        "SMTP",
        lambda host, port, timeout=15: _FakeSMTPClient(
            [], host, port, timeout, fail_send=smtplib.SMTPResponseException(421, b"Throttled"),
        ),
    )
    with pytest.raises(EmailSendError) as rl_err:
        p.send(EmailMessage("u@example.com", "Hi", "Text", "<p>Hi</p>"), "k2")
    assert rl_err.value.kind == "rate_limit"


# --- 2. Branded templates & HTML escaping ---


def test_transactional_templates_render_responsive_branded_html_and_escape():
    # Email-only templates never collide with in-app TEMPLATES
    assert not (set(email_templates.TEMPLATES) & set(email_templates.TRANSACTIONAL_TEMPLATES))

    for tpl, spec in email_templates.TRANSACTIONAL_TEMPLATES.items():
        subj, txt, html = email_templates.render(
            tpl,
            message='Order <script>alert("xss")</script> confirmed for Villa & Co.',
            target_kind="ACCOUNT",
            code="482913" if tpl in ("EMAIL_LOGIN_OTP", "EMAIL_CHANGE_OTP", "ACCOUNT_DELETION_OTP") else None,
        )
        assert subj and ("RESTAMP" in subj or "RESTAMP" in html)
        assert '<meta name="viewport"' in html
        assert "#0E2773" in html
        assert "<script>" not in html
        if tpl in ("EMAIL_LOGIN_OTP", "EMAIL_CHANGE_OTP", "ACCOUNT_DELETION_OTP"):
            assert "482913" in html and "482913" in txt
        elif spec.fixed_message is None:
            assert "&lt;script&gt;" in html
        else:
            assert spec.fixed_message in txt
        assert txt.strip()


# --- 3. Auth / Phone OTP preservation & Onboarding Welcome Email ---


def test_phone_otp_unchanged_and_complete_registration_email_flow(client, mail):
    c, session = client
    phone = "+919876540001"
    r_req = c.post("/auth/otp/request", json={"phone": phone})
    assert r_req.status_code == 200
    code = r_req.json()["debug_code"]
    r_ver = c.post("/auth/otp/verify", json={"phone": phone, "code": code, "account_type": "BUYER"})
    assert r_ver.status_code == 200 and r_ver.json().get("access_token")
    h = auth_header(r_ver.json()["access_token"])
    uid = r_ver.json()["user_id"]

    # Completing registration with optional email triggers one VERIFY_EMAIL outbox row (not auto-verified!)
    r_reg = c.post(
        "/auth/complete-registration",
        json={"display_name": "Anita Sharma", "role": "BUYER", "email": "anita@example.com"},
        headers=h,
    )
    assert r_reg.status_code == 200, r_reg.text
    row = session.get(UserEmail, uid)
    assert row is not None and row.email == "anita@example.com" and row.verified_at is None

    ver_outbox = _outbox(session, uid, "VERIFY_EMAIL")
    assert len(ver_outbox) == 1
    assert _run(session)["sent"] == 1

    # Enqueue welcome email only succeeds once verified, and stays idempotent
    assert email_svc.enqueue_welcome_email(session, uid) is False
    session.get(UserEmail, uid).verified_at = datetime.now(timezone.utc).replace(tzinfo=None)
    session.flush()

    assert email_svc.enqueue_welcome_email(session, uid) is True
    assert email_svc.enqueue_welcome_email(session, uid) is False  # idempotent
    welcome_rows = _outbox(session, uid, "ACCOUNT_WELCOME")
    assert len(welcome_rows) == 1
    assert _run(session)["sent"] == 1
    assert mail.sent[-1][0].subject == "Welcome to RESTAMP"


# --- 4. Property submission, status transition, preferences, and fault resilience ---


def test_listing_submitted_resubmitted_and_status_changed_emails_and_prefs(client, mail):
    c, session = client
    out, otoken = _owner(c)
    oid = out["user_id"]
    oh = auth_header(otoken)
    admin_h, _ = _admin(c, session)
    _verify(c, oh, "owner.events@example.com")

    # Creating listing queues LISTING_SUBMITTED (without touching in-app notifications)
    r_create = c.post("/owner/listings", json=_listing_payload(c, "Sunview Flat"), headers=oh)
    assert r_create.status_code == 201, r_create.text
    lid = r_create.json()["listing_id"]
    assert len(_outbox(session, oid, "LISTING_SUBMITTED")) == 1
    notif_cnt = session.execute(
        text("SELECT COUNT(*) FROM notifications WHERE user_id=:u AND property_listing_id=:l"),
        {"u": oid, "l": lid},
    ).scalar()
    assert notif_cnt == 0

    # Admin rejects, owner grants paid plan & resubmits -> another LISTING_SUBMITTED (:resubmit:)
    assert c.post(f"/admin/listings/{lid}/reject", json={"reason": "Add balcony photo"}, headers=admin_h).status_code == 200
    assert len(_outbox(session, oid, "LISTING_REJECTED")) == 1
    grant_test_posting_plan(c, oh, "OWNER")
    assert c.post(f"/owner/listings/{lid}/submit", headers=oh).status_code == 200
    submitted_rows = _outbox(session, oid, "LISTING_SUBMITTED")
    assert len(submitted_rows) == 2

    # Admin verifies -> LISTING_APPROVED, then owner archives & republishes -> LISTING_STATUS_CHANGED
    admin_verify(c, lid)
    assert c.post(f"/owner/listings/{lid}/archive", headers=oh).status_code == 200
    assert c.post(f"/owner/listings/{lid}/archive", headers=oh).status_code == 200  # repeated no-op
    assert c.post(f"/owner/listings/{lid}/publish", headers=oh).status_code == 200
    status_rows = _outbox(session, oid, "LISTING_STATUS_CHANGED")
    assert len(status_rows) == 2

    # Outbox also includes SUBSCRIPTION_CONFIRMED from admin_assign-like plan grant fixture?
    # `grant_test_posting_plan` uses `_activate` directly rather than `admin_assign`, so sent count is 6 listing emails.
    assert _run(session)["sent"] == 6

    # Disable pref_listings: new listing submit should skip LISTING_SUBMITTED email
    assert c.put("/users/me/email/preferences", json={"enquiries": True, "visits": True, "listings": False}, headers=oh).status_code == 200
    r_create2 = c.post("/owner/listings", json=_listing_payload(c, "Hidden Pref Villa"), headers=oh)
    assert r_create2.status_code == 201
    assert len(_outbox(session, oid, "LISTING_SUBMITTED")) == 2


def test_email_queuing_failure_never_breaks_owner_listing_creation(client, monkeypatch):
    c, _ = client
    _, otoken = _owner(c)
    oh = auth_header(otoken)
    _verify(c, oh, "resilient.owner@example.com")

    monkeypatch.setattr(
        email_svc,
        "_deliverable_address",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("Simulated email failure")),
    )
    r = c.post("/owner/listings", json=_listing_payload(c, "Resilient Listing"), headers=oh)
    assert r.status_code == 201, r.text


# --- 5. Payments, Demo/Bypass Subscriptions, Dealer PIN, Admin Assign & Expiry ---


def test_razorpay_verify_sends_payment_confirmed_once(client, mail):
    from app.config import settings as _settings
    from app.services import cca_avenue as cca_svc

    c, session = client
    tok, h = _pay_user(c)
    uid = tok["user_id"]
    _verify(c, h, "payer@example.com")

    assert c.post("/payments/checkout", json={"kind": "buyer", "code": "RESTAMP_BUYER_PLUS"}, headers=h).status_code == 410
    co, rv1 = ccavenue_checkout_and_verify(
        c, h, {"kind": "buyer", "code": "RESTAMP_BUYER_PLUS"}, tracking_id="CCA-EMAIL-01"
    )
    assert rv1["activated"] is True

    # Replay must stay idempotent and must not duplicate email
    from app.services import cca_avenue as cca_svc
    from tests.conftest import enable_ccavenue

    c_monkey = pytest.MonkeyPatch()
    try:
        enable_ccavenue(c_monkey)

        async def _s2s(oid):
            return {"order_status": "Success", "reference_no": "CCA-EMAIL-01", "order_amt": "1499.00", "order_currncy": "INR", "order_no": oid}

        c_monkey.setattr(cca_svc, "fetch_order_status", _s2s)
        rep_enc = cca_svc.encrypt(
            f"order_id={co['order_id']}&order_status=Success&tracking_id=CCA-EMAIL-01",
            settings.CCAVENUE_WORKING_KEY,
        )
        rv2 = c.post("/payments/cca-avenue/verify", json={"enc_resp": rep_enc}, headers=h)
        assert rv2.status_code == 200 and rv2.json()["activated"] is False
    finally:
        c_monkey.undo()

    rows = _outbox(session, uid, "PAYMENT_CONFIRMED")
    assert len(rows) == 1
    assert _run(session)["sent"] == 1
    msg, _ = mail.sent[-1]
    assert msg.to == "payer@example.com"
    assert "confirmation" in msg.subject.lower()
    assert "confirmed" in msg.text.lower()


def test_bypass_demo_dealer_pin_and_admin_assign_send_subscription_confirmed(master, mail):
    c, session, _ = master

    # Buyer payment activation via CCAvenue (bypass endpoint retired -> 410)
    bh, buid = _loc_user(c)
    _verify(c, bh, "buyer.sub@example.com")
    # Also opt-out of optional email categories to prove mandatory ACCOUNT delivery still fires
    c.put("/users/me/email/preferences", json={"enquiries": False, "visits": False, "listings": False}, headers=bh)

    assert c.post("/subscriptions/bypass", json={"plan_code": "RESTAMP_BUYER_PLUS", "idempotency_key": "sub-k1"}, headers=bh).status_code == 410
    _, br = ccavenue_checkout_and_verify(c, bh, {"kind": "buyer", "code": "RESTAMP_BUYER_PLUS"})
    assert br["activated"] is True
    assert len(_outbox(session, buid, "PAYMENT_CONFIRMED")) == 1

    # Dealer PIN purchase activation via CCAvenue (bypass endpoint retired -> 410)
    pins = _by_pin(c)
    _link(session, "600008")
    dh, duid = _loc_user(c)
    grant_test_role(c, duid, "BROKER")
    assert c.post("/users/me/role", json={"role": "BROKER"}, headers=dh).status_code == 200
    _verify(c, dh, "dealer.pin@example.com")
    assert c.post(
        "/subscriptions/bypass/dealer-pins",
        json={"group_ids": [pins["600008"]["id"]], "duration_days": 30, "idempotency_key": "pin-k1"},
        headers=dh,
    ).status_code == 410
    _, pr = ccavenue_checkout_and_verify(
        c, dh, {"kind": "agent", "code": "RESTAMP_AGENT_PIN_30", "group_ids": [pins["600008"]["id"]], "duration_days": 30}
    )
    assert pr["activated"] is True
    assert len(_outbox(session, duid, "PAYMENT_CONFIRMED")) == 1

    # Admin assign subscription
    ah, _ = _admin(c, session)
    th, tuid = _loc_user(c)
    _verify(c, th, "admin.target@example.com")
    r_adm = c.post(
        f"/admin/users/{tuid}/subscription",
        json={"plan_code": "RESTAMP_BUYER_PLUS", "reason": "Manual test grant", "validity_days": 30},
        headers=ah,
    )
    assert r_adm.status_code == 200, r_adm.text
    assert len(_outbox(session, tuid, "SUBSCRIPTION_CONFIRMED")) == 1

    assert _run(session)["sent"] == 3


def test_subscription_expiry_reminder_scan_and_send_time_drop_guard(client, mail):
    c, session = client
    tok = register_phone(c, "+919876540099")
    uid = tok["user_id"]
    h = auth_header(tok["access_token"])
    _verify(c, h, "expiring@example.com")

    # Activate real paid BUYER plan via CCAvenue so payment_id/subscription invariants match production
    assert ccavenue_checkout_and_verify(c, h, {"kind": "buyer", "code": "RESTAMP_BUYER_PLUS"})[1]["activated"] is True
    sub = session.query(Subscription).filter(Subscription.user_id == uid, Subscription.status == "ACTIVE").one()
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    sub.end_date = now + timedelta(days=2)
    session.flush()

    counts = reminders_svc.run_scan(session_factory=lambda: _Shared(session))
    assert counts["subscription_reminders"] >= 1
    rows = _outbox(session, uid, "SUBSCRIPTION_EXPIRING")
    assert len(rows) == 1

    # Second scan is idempotent
    reminders_svc.run_scan(session_factory=lambda: _Shared(session))
    assert len(_outbox(session, uid, "SUBSCRIPTION_EXPIRING")) == 1

    # If subscription is cancelled/replaced before worker runs, _prepare drops it instead of emailing
    sub.status = "CANCELLED"
    session.flush()
    res = _run(session)
    assert res["dropped"] >= 1
    row = _outbox(session, uid, "SUBSCRIPTION_EXPIRING")[0]
    assert row.status == "FAILED" and row.last_error == "superseded"


# --- 6. Safe Admin SMTP Test Endpoint & CLI Verification Script ---


def test_admin_email_test_endpoint_rbac_validation_and_safe_response(client, monkeypatch):
    c, session = client
    _, buyer_h = _pay_user(c)
    assert c.post("/admin/email-test", headers=buyer_h).status_code in (401, 403)

    sup_h, _ = _admin(c, session, admin_role="SUPER_ADMIN")

    # Without SMTP_TEST_RECIPIENT -> 409
    monkeypatch.setattr(settings, "SMTP_TEST_RECIPIENT", "")
    r_no_rec = c.post("/admin/email-test", headers=sup_h)
    assert r_no_rec.status_code == 409

    # Recipient set, but provider disabled -> 409
    monkeypatch.setattr(settings, "SMTP_TEST_RECIPIENT", "qa-inbox@restamp.in")
    email_providers.set_provider_for_tests(None)
    monkeypatch.setattr(settings, "EMAIL_PROVIDER", "disabled")
    assert c.post("/admin/email-test", headers=sup_h).status_code == 409

    # Transient SMTP relay failure -> 502
    calls: list = []
    monkeypatch.setattr(settings, "EMAIL_PROVIDER", "smtp")
    monkeypatch.setattr(settings, "EMAIL_FROM", "noreply@restamp.in")
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.example.com")
    monkeypatch.setattr(settings, "SMTP_PORT", 587)
    monkeypatch.setattr(settings, "SMTP_SECURITY", "starttls")
    monkeypatch.setattr(settings, "SMTP_USERNAME", "smtp-user")
    monkeypatch.setattr(settings, "SMTP_PASSWORD", "ultra-secret-password")

    monkeypatch.setattr(
        smtplib,
        "SMTP",
        lambda host, port, timeout=15: _FakeSMTPClient(
            calls, host, port, timeout, fail_send=smtplib.SMTPResponseException(421, b"Try later"),
        ),
    )
    r_502 = c.post("/admin/email-test", headers=sup_h)
    assert r_502.status_code == 502
    assert "ultra-secret-password" not in r_502.text

    # Mocked SMTP success -> 200, masked recipient, zero credential leakage, audit log written
    calls.clear()
    monkeypatch.setattr(
        smtplib,
        "SMTP",
        lambda host, port, timeout=15: _FakeSMTPClient(calls, host, port, timeout),
    )
    r_ok = c.post("/admin/email-test", headers=sup_h)
    assert r_ok.status_code == 200, r_ok.text
    body = r_ok.json()
    assert body["status"] == "accepted_by_smtp"
    assert body["provider"] == "smtp"
    assert body["security"] == "starttls"
    assert body["recipient"] == "q***@restamp.in"
    assert body["message_id"]
    assert "ultra-secret-password" not in r_ok.text
    assert "smtp-user" not in r_ok.text
    audits = _audits(session, "ADMIN_SMTP_TEST")
    assert len(audits) == 1

    # Lower admin role lacking settings.configure_platform is refused 403
    ops_h, _ = _admin(c, session, admin_role="OPERATIONS_MANAGER")
    assert c.post("/admin/email-test", headers=ops_h).status_code == 403


def test_cli_smtp_verification_script_safety_and_mocked_run(monkeypatch, capsys):
    email_providers.set_provider_for_tests(None)
    monkeypatch.setattr(settings, "EMAIL_PROVIDER", "disabled")
    assert test_smtp_script.main(["--check-only"]) == 2
    assert "SKIP" in capsys.readouterr().out

    calls: list = []
    monkeypatch.setattr(settings, "EMAIL_PROVIDER", "smtp")
    monkeypatch.setattr(settings, "EMAIL_FROM", "noreply@restamp.in")
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.example.com")
    monkeypatch.setattr(settings, "SMTP_PORT", 587)
    monkeypatch.setattr(settings, "SMTP_SECURITY", "starttls")
    monkeypatch.setattr(settings, "SMTP_USERNAME", "smtp-user")
    monkeypatch.setattr(settings, "SMTP_PASSWORD", "ultra-secret-password")
    monkeypatch.setattr(settings, "SMTP_TEST_RECIPIENT", "qa-inbox@restamp.in")
    monkeypatch.setattr(
        smtplib,
        "SMTP",
        lambda host, port, timeout=15: _FakeSMTPClient(calls, host, port, timeout),
    )

    assert test_smtp_script.main(["--check-only"]) == 0
    out1 = capsys.readouterr().out
    assert "OK: SMTP handshake/auth succeeded" in out1
    assert "ultra-secret-password" not in out1

    # Mismatched --to refused
    assert test_smtp_script.main(["--to", "arbitrary@outside.org"]) == 2
    assert "RESTAMP_SMTP_TEST_RECIPIENT" in capsys.readouterr().out

    # Matching send works and distinguishes relay acceptance
    assert test_smtp_script.main(["--to", "qa-inbox@restamp.in"]) == 0
    out2 = capsys.readouterr().out
    assert "accepted_by_smtp" in out2
    assert "verify recipient inbox/spam" in out2
    assert "ultra-secret-password" not in out2
