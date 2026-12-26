"""Comprehensive regression & security tests for permanent account deletion.

Runs against the isolated local test DB (`restamp_test`) using `MemoryProvider`
(no real emails are ever sent) and rolled-back test transactions.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import pytest

from app.config import settings
from app.models import (
    AccountDeletionRequest,
    ActiveEnquiry,
    AuditLog,
    AuthIdentity,
    BrokerPostcodeAccessCurrent,
    BrokerPostcodeAccessHistory,
    ContactCreditAccount,
    ContactCreditLedger,
    DealerAreaSubscription,
    DealerFreePinGrant,
    DealerPinSubscription,
    EmailOutbox,
    EmailVerificationCode,
    Enquiry,
    Entitlement,
    Invoice,
    InvoiceDelivery,
    InvoiceTemplate,
    LeadNote,
    ListingDraft,
    Notification,
    Payment,
    PhysicalProperty,
    Plan,
    PropertyContactUnlock,
    PropertyDocument,
    PropertyListing,
    PropertyMedia,
    PropertyVisit,
    PushDevice,
    PushOutbox,
    PushPreference,
    RefreshToken,
    SavedProperty,
    Subscription,
    User,
    UserCurrentRole,
    UserEmail,
    UserRole,
    ViewedProperty,
)
from app.services import account_deletion as deletion_svc
from app.services import email_otp as email_otp_svc
from app.services import email_providers
from app.services.email_providers import MemoryProvider
from tests.conftest import auth_header, grant_test_posting_plan
from tests.test_email import _run
from tests.test_visits import FUTURE, _buyer, _listing


@pytest.fixture()
def mail():
    provider = MemoryProvider()
    email_providers.set_provider_for_tests(provider)
    yield provider
    email_providers.set_provider_for_tests(None)


def _extract_latest_otp(session, mail_provider: MemoryProvider, expected_to: str) -> str:
    res = _run(session)
    assert res["sent"] >= 1
    msg, _ = mail_provider.sent[-1]
    assert msg.to == expected_to
    m = re.search(r"\b(\d{6})\b", msg.text)
    assert m is not None, msg.text
    return m.group(1)


def _register_email_user(client, session, mail_provider: MemoryProvider, email: str, *, name: str = "Test User", phone: str = "+919876509001"):
    req = client.post("/auth/email/otp/request", json={"email": email})
    assert req.status_code == 200, req.text
    otp = _extract_latest_otp(session, mail_provider, email)
    ver = client.post("/auth/email/otp/verify", json={"email": email, "code": otp})
    assert ver.status_code == 200, ver.text
    body = ver.json()
    if body.get("requires_registration"):
        reg_token = body.get("registration_token")
        assert reg_token, f"Expected registration_token in {body}"
        comp = client.post(
            "/auth/email/complete-registration",
            json={
                "registration_token": reg_token,
                "display_name": name,
                "phone": phone,
            },
        )
        assert comp.status_code == 200, comp.text
        comp_body = comp.json()
        tok = comp_body["token"]
        return tok, auth_header(tok["access_token"])
    headers = auth_header(body["access_token"])
    comp = client.post(
        "/auth/complete-registration",
        json={"display_name": name, "email": email, "phone": phone},
        headers=headers,
    )
    assert comp.status_code == 200, comp.text
    return body, headers


def test_policy_endpoint_and_email_template(client):
    c, _session = client
    r = c.get("/account-deletion/policy")
    assert r.status_code == 200
    body = r.json()
    assert body["app_name"] == "Restamp"
    assert body["package_name"] == "com.restamp.app"
    assert body["deletion_url"] == "https://restamp.in/account-deletion"
    handlings = {item["handling"] for item in body["categories"]}
    assert {"DELETED", "ANONYMIZED", "RETAINED"}.issubset(handlings)


def test_authenticated_deletion_full_lifecycle_pii_privacy_and_financial_retention(client, mail, monkeypatch):
    c, db = client
    now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)

    # Create target user via Email OTP + onboarding
    tok, headers = _register_email_user(
        c,
        db,
        mail,
        "delete.me@example.com",
        name="Aarav Sharma",
        phone="+919876543210",
    )
    uid = int(tok["user_id"])
    refresh_tok = tok["refresh_token"]

    # Create a counterparty buyer who interacts with this owner
    buyer_tok = _buyer(c, "+919876500888")
    buyer_id = int(buyer_tok["user_id"])
    buyer_headers = auth_header(buyer_tok["access_token"])

    # Grant OWNER posting plan and create a verified listing for this owner
    grant_test_posting_plan(c, headers)
    assert c.post("/users/me/role", json={"role": "OWNER"}, headers=headers).status_code == 200
    lid = _listing(c, tok["access_token"], title="Confidential Villa")
    listing = db.get(PropertyListing, lid)
    listing.contact_phone = "+919876543210"
    listing.contact_email = "delete.me@example.com"
    phys = db.get(PhysicalProperty, listing.physical_property_id)
    phys.address_line = "42 Secret Villa Street"
    phys.house_no = "42"
    phys.formatted_address = "42 Secret Villa Street, Adyar, Chennai"
    phys.landmark = "Near Secret Park"
    phys.society_name = "Secret Enclave"
    phys.latitude = 13.0012345
    phys.longitude = 80.2512345
    phys.google_place_id = "ChIJSecretPlace"

    db.add(
        PropertyMedia(
            property_listing_id=lid,
            url="https://t.test/secret-villa.jpg",
            media_type="image",
            order_index=0,
            uploaded_by=uid,
            moderation_status="APPROVED",
        )
    )
    db.add(
        PropertyDocument(
            property_listing_id=lid,
            title="Deed.pdf",
            url="https://t.test/secret-deed.pdf",
            uploaded_by=uid,
        )
    )
    db.add(
        ListingDraft(
            user_id=uid,
            transaction_type="SELL",
            title="Draft Secret",
            current_step=3,
            form_data={"phone": "+919876543210", "address": "Draft Address"},
        )
    )
    db.add(
        PushDevice(
            user_id=uid,
            platform="android",
            token_hash="a" * 64,
            token_enc="enc-token",
            token_prefix="ExponentPushToken[abc...",
            device_name="Pixel Test",
            status="ACTIVE",
            registered_at=now,
            refreshed_at=now,
            created_at=now,
            updated_at=now,
        )
    )
    db.add(
        PushPreference(
            user_id=uid,
            pref_enquiries=True,
            pref_visits=True,
            pref_listings=True,
            created_at=now,
            updated_at=now,
        )
    )
    db.add(
        Notification(
            user_id=uid,
            audience="ACCOUNT",
            type="ACCOUNT_WELCOME",
            category="SYSTEM",
            title="Welcome",
            body="Welcome body",
            dedupe_key="welcome-1",
            created_at=now,
        )
    )
    db.add(SavedProperty(buyer_user_id=uid, property_listing_id=lid))
    db.add(ViewedProperty(buyer_user_id=uid, property_listing_id=lid, viewed_at=now))
    db.add(UserRole(user_id=uid, role="BROKER", source="PAYMENT"))

    enq = Enquiry(
        property_listing_id=lid,
        buyer_user_id=buyer_id,
        owner_user_id=uid,
        message="Interested in visiting",
        status="CONTACTED",
        source_role="BUYER",
        created_at=now,
    )
    db.add(enq)
    db.flush()
    db.add(ActiveEnquiry(enquiry_id=enq.id, buyer_user_id=buyer_id, property_listing_id=lid, started_at=now))
    db.add(LeadNote(enquiry_id=enq.id, owner_user_id=uid, body="Private owner note", created_at=now))
    db.add(
        PropertyVisit(
            property_listing_id=lid,
            buyer_user_id=buyer_id,
            owner_user_id=uid,
            scheduled_at=now + timedelta(days=7),
            status="CONFIRMED",
            initiator="BUYER",
            note="Please ring bell",
        )
    )

    plan = db.query(Plan).first()
    assert plan is not None
    payment = Payment(
        user_id=uid,
        provider="CCAVENUE",
        provider_payment_id="CCA-PAY-DEL-01",
        provider_order_id="CCA-ORD-DEL-01",
        amount_paise=49900,
        currency="INR",
        status="SUCCESS",
        plan_id=plan.id,
        idempotency_key="idem-del-01",
        created_at=now,
        paid_at=now,
    )
    db.add(payment)
    db.flush()

    sub = Subscription(
        user_id=uid,
        plan_id=plan.id,
        payment_id=payment.id,
        start_date=now,
        end_date=now + timedelta(days=30),
        status="ACTIVE",
        created_at=now,
    )
    db.add(sub)
    db.flush()
    db.add(Entitlement(subscription_id=sub.id, kind="OWNER_LISTING", granted_at=now, expires_at=now + timedelta(days=30)))

    tpl = db.query(InvoiceTemplate).first()
    if tpl is None:
        tpl = InvoiceTemplate(
            version=99,
            status="PUBLISHED",
            created_at=now,
            updated_at=now,
        )
        db.add(tpl)
        db.flush()
    inv = Invoice(
        invoice_number=f"INV-DEL-{uid}",
        payment_id=payment.id,
        user_id=uid,
        subscription_id=sub.id,
        template_id=tpl.id,
        template_version=tpl.version,
        issued_at=now,
        transaction_id="CCA-PAY-DEL-01",
        provider="CCAVENUE",
        plan_code=plan.code,
        plan_name=plan.name,
        customer_name="Aarav Sharma",
        customer_phone="+919876543210",
        customer_email="delete.me@example.com",
        currency="INR",
        gross_paise=49900,
        taxable_paise=42288,
        cgst_bps=900,
        sgst_bps=900,
        cgst_paise=3806,
        sgst_paise=3806,
        total_paise=49900,
        template_snapshot={},
        snapshot_payload={},
        created_at=now,
    )
    db.add(inv)
    db.flush()
    db.add(
        InvoiceDelivery(
            invoice_id=inv.id,
            user_id=uid,
            channel="EMAIL",
            recipient_email="delete.me@example.com",
            status="SENT",
            created_at=now,
            delivered_at=now,
        )
    )
    db.add(ContactCreditAccount(user_id=uid, free_unlocks_used=1, credit_balance=5, created_at=now, updated_at=now))
    db.add(
        ContactCreditLedger(
            user_id=uid,
            entry_type="PURCHASE",
            credits_delta=5,
            free_delta=0,
            balance_after=5,
            payment_id=payment.id,
            reference="credit-pack",
            created_at=now,
        )
    )
    db.add(PropertyContactUnlock(user_id=uid, property_listing_id=lid, source="CREDIT", unlocked_at=now))
    db.add(
        BrokerPostcodeAccessCurrent(
            broker_user_id=uid,
            postcode_id=phys.postcode_id,
            granted_at=now,
            granted_by=uid,
            expires_at=now + timedelta(days=30),
        )
    )
    db.add(
        BrokerPostcodeAccessHistory(
            broker_user_id=uid,
            postcode_id=phys.postcode_id,
            granted_at=now,
            granted_by=uid,
            status="ACTIVE",
        )
    )
    db.commit()

    # Unauthenticated request must fail 401
    assert c.post("/auth/delete-account/request", json={"channel": "EMAIL"}).status_code == 401
    assert c.post("/auth/delete-account/confirm", json={"code": "123456", "confirmation_text": "DELETE"}).status_code == 401

    # Request deletion OTP
    req = c.post("/auth/delete-account/request", json={"channel": "EMAIL"}, headers=headers)
    assert req.status_code == 200, req.text
    req_data = req.json()
    assert req_data["status"] == "PENDING_VERIFICATION"
    assert req_data["masked_destination"].startswith("de")
    assert "delete.me@example.com" not in req_data["masked_destination"]
    request_ref = req_data["request_ref"]

    otp_code = _extract_latest_otp(db, mail, "delete.me@example.com")

    # Resend cooldown blocks immediate repeat 429
    resend = c.post("/auth/delete-account/request", json={"channel": "EMAIL"}, headers=headers)
    assert resend.status_code == 429

    # Missing/wrong confirmation word fails 422 without consuming code
    bad_word = c.post(
        "/auth/delete-account/confirm",
        json={"code": otp_code, "confirmation_text": "REMOVE", "request_ref": request_ref},
        headers=headers,
    )
    assert bad_word.status_code == 422

    # Wrong OTP fails 401
    bad_otp = c.post(
        "/auth/delete-account/confirm",
        json={"code": "000000", "confirmation_text": "DELETE", "request_ref": request_ref},
        headers=headers,
    )
    assert bad_otp.status_code == 401

    # Valid confirmation completes deletion atomically
    conf = c.post(
        "/auth/delete-account/confirm",
        json={"code": otp_code, "confirmation_text": "DELETE", "request_ref": request_ref},
        headers=headers,
    )
    assert conf.status_code == 200, conf.text
    conf_data = conf.json()
    assert conf_data["status"] == "COMPLETED"
    assert conf_data["request_ref"] == request_ref

    # 1. Verify old JWT and refresh token are invalidated
    assert c.get("/auth/me", headers=headers).status_code == 403
    assert c.post("/auth/refresh", json={"refresh_token": refresh_tok}).status_code in (401, 403)
    assert db.query(RefreshToken).filter(RefreshToken.user_id == uid).count() == 0

    # 2. Verify PII erasure and User anonymization
    db.expire_all()
    deleted_user = db.get(User, uid)
    assert deleted_user is not None
    assert deleted_user.display_name == "Deleted User"
    assert deleted_user.email is None
    assert deleted_user.avatar_url is None
    assert deleted_user.status == "closed"
    assert deleted_user.poster_type is None
    assert deleted_user.deleted_at is not None

    assert db.query(AuthIdentity).filter(AuthIdentity.user_id == uid).count() == 0
    assert db.query(UserEmail).filter(UserEmail.user_id == uid).count() == 0
    assert db.query(EmailVerificationCode).filter(EmailVerificationCode.user_id == uid).count() == 0
    assert db.query(PushDevice).filter(PushDevice.user_id == uid).count() == 0
    assert db.query(PushPreference).filter(PushPreference.user_id == uid).count() == 0
    assert db.query(ListingDraft).filter(ListingDraft.user_id == uid).count() == 0
    assert db.query(SavedProperty).filter(SavedProperty.buyer_user_id == uid).count() == 0
    assert db.query(ViewedProperty).filter(ViewedProperty.buyer_user_id == uid).count() == 0
    assert db.query(UserRole).filter(UserRole.user_id == uid).count() == 0
    assert db.query(UserCurrentRole).filter(UserCurrentRole.user_id == uid).count() == 0
    for outbox in db.query(EmailOutbox).filter(EmailOutbox.user_id == uid).all():
        assert outbox.to_email == "deleted@redacted.invalid"
        assert outbox.payload is None

    # 3. Verify listing privacy: hidden from public API & sensitive fields scrubbed
    assert c.get(f"/listings/{lid}").status_code == 404
    refreshed_listing = db.get(PropertyListing, lid)
    assert refreshed_listing.listing_status == "CLOSED"
    assert refreshed_listing.deleted_at is not None
    assert refreshed_listing.contact_phone is None
    assert refreshed_listing.contact_email is None
    assert db.query(PropertyMedia).filter(PropertyMedia.property_listing_id == lid).count() == 0
    assert db.query(PropertyDocument).filter(PropertyDocument.property_listing_id == lid).count() == 0
    refreshed_phys = db.get(PhysicalProperty, refreshed_listing.physical_property_id)
    assert refreshed_phys.address_line is None
    assert refreshed_phys.latitude is None
    assert refreshed_phys.google_place_id is None

    # 4. Verify enquiry / visit counterparty privacy
    buyer_enquiries = c.get("/buyer/enquiries", headers=buyer_headers)
    assert buyer_enquiries.status_code == 200
    items = [it for it in buyer_enquiries.json()["items"] if it["id"] == enq.id]
    assert len(items) == 1
    assert items[0]["status"] == "CLOSED"
    assert items[0]["closing_reason"] == "Account deleted"
    assert db.query(LeadNote).filter(LeadNote.owner_user_id == uid).count() == 0
    visit = db.query(PropertyVisit).filter(PropertyVisit.property_listing_id == lid).one()
    assert visit.status == "CANCELLED"
    assert visit.note is None

    # 5. Verify financial records retained while active entitlements revoked
    assert db.get(Payment, payment.id) is not None
    assert db.get(Invoice, inv.id) is not None
    assert db.get(Subscription, sub.id).status == "CANCELLED"
    assert db.get(ContactCreditAccount, uid).credit_balance == 0
    assert db.query(ContactCreditLedger).filter(ContactCreditLedger.user_id == uid, ContactCreditLedger.entry_type == "PURCHASE").count() == 1
    assert db.query(BrokerPostcodeAccessCurrent).filter(BrokerPostcodeAccessCurrent.broker_user_id == uid).count() == 0
    assert db.query(BrokerPostcodeAccessHistory).filter(BrokerPostcodeAccessHistory.broker_user_id == uid).one().status == "REVOKED"

    # 6. Verify public status endpoint reveals no PII
    status_res = c.get(f"/account-deletion/status/{request_ref}")
    assert status_res.status_code == 200
    status_json = status_res.json()
    assert status_json["status"] == "COMPLETED"
    assert "user_id" not in status_json
    assert "email" not in status_json

    # 7. Verify re-login with same email requires fresh registration (no permanent user restored)
    monkeypatch.setattr(email_otp_svc, "EMAIL_OTP_RESEND_COOLDOWN_SECONDS", 0)
    re_req = c.post("/auth/email/otp/request", json={"email": "delete.me@example.com"})
    assert re_req.status_code == 200
    re_otp = _extract_latest_otp(db, mail, "delete.me@example.com")
    re_ver = c.post("/auth/email/otp/verify", json={"email": "delete.me@example.com", "code": re_otp})
    assert re_ver.status_code == 200
    re_body = re_ver.json()
    assert re_body["requires_registration"] is True
    assert re_body["registration_token"]
    assert re_body["profile_completed"] is False
    re_comp = c.post(
        "/auth/email/complete-registration",
        json={
            "registration_token": re_body["registration_token"],
            "display_name": "Fresh Aarav",
            "phone": "+919876543210",
        },
    )
    assert re_comp.status_code == 200, re_comp.text
    assert int(re_comp.json()["token"]["user_id"]) != uid

    # 8. Verify execute_user_deletion_and_anonymization is idempotent if called again
    deletion_svc.execute_user_deletion_and_anonymization(db, deleted_user, now)
    db.flush()
    assert db.get(User, uid).display_name == "Deleted User"
    assert db.get(User, uid).deleted_at is not None


def test_external_website_deletion_zero_enumeration_expiry_attempts_and_closed_accounts(client, mail, monkeypatch):
    c, db = client
    tok, headers = _register_email_user(
        c,
        db,
        mail,
        "external.user@example.com",
        name="Meera Nair",
        phone="+919876540002",
    )
    uid = int(tok["user_id"])

    # Also test soft-closed legacy account (user.status == "closed", deleted_at is None) can delete externally
    close_res = c.post("/auth/close-account", headers=headers)
    assert close_res.status_code == 204

    # Unknown email returns IDENTICAL 200 shape with zero enumeration (and sends no mail)
    unk = c.post(
        "/account-deletion/request",
        json={"channel": "EMAIL", "identifier": "nobody.registered@example.com"},
    )
    assert unk.status_code == 200
    unk_body = unk.json()
    assert unk_body["status"] == "PENDING_VERIFICATION"
    assert len(mail.sent) == 1  # only the registration login OTP from earlier, nothing for unknown email

    # Unknown confirm always returns 401
    assert (
        c.post(
            "/account-deletion/confirm",
            json={
                "channel": "EMAIL",
                "identifier": "nobody.registered@example.com",
                "code": "123456",
                "confirmation_text": "DELETE",
            },
        ).status_code
        == 401
    )

    # Known email returns identical 200 shape and delivers OTP via outbox
    ext_req = c.post(
        "/account-deletion/request",
        json={"channel": "EMAIL", "identifier": "external.user@example.com"},
    )
    assert ext_req.status_code == 200
    ext_body = ext_req.json()
    assert set(ext_body.keys()) == set(unk_body.keys())
    otp = _extract_latest_otp(db, mail, "external.user@example.com")

    # Cross-flow guard: EMAIL_LOGIN_OTP from another user cannot confirm deletion
    monkeypatch.setattr(email_otp_svc, "EMAIL_OTP_RESEND_COOLDOWN_SECONDS", 0)
    assert c.post("/auth/email/otp/request", json={"email": "other.login@example.com"}).status_code == 200
    other_login_otp = _extract_latest_otp(db, mail, "other.login@example.com")
    assert (
        c.post(
            "/account-deletion/confirm",
            json={
                "channel": "EMAIL",
                "identifier": "external.user@example.com",
                "code": other_login_otp,
                "confirmation_text": "DELETE",
                "request_ref": ext_body["request_ref"],
            },
        ).status_code
        == 401
    )

    # 5 wrong attempts lock out the deletion OTP
    for _ in range(5):
        r = c.post(
            "/account-deletion/confirm",
            json={
                "channel": "EMAIL",
                "identifier": "external.user@example.com",
                "code": "999999",
                "confirmation_text": "DELETE",
                "request_ref": ext_body["request_ref"],
            },
        )
        assert r.status_code == 401

    # Even the previously valid OTP is now invalidated after 5 failures
    locked = c.post(
        "/account-deletion/confirm",
        json={
            "channel": "EMAIL",
            "identifier": "external.user@example.com",
            "code": otp,
            "confirmation_text": "DELETE",
            "request_ref": ext_body["request_ref"],
        },
    )
    assert locked.status_code == 401

    # Bypass cooldown for fresh request and test expiry
    monkeypatch.setattr(deletion_svc, "RESEND_COOLDOWN_SECONDS", 0)
    ext_req2 = c.post(
        "/account-deletion/request",
        json={"channel": "EMAIL", "identifier": "external.user@example.com"},
    )
    assert ext_req2.status_code == 200
    otp2 = _extract_latest_otp(db, mail, "external.user@example.com")

    # Force expiry on latest code
    code_row = (
        db.query(EmailVerificationCode)
        .filter(
            EmailVerificationCode.email == "external.user@example.com",
            EmailVerificationCode.purpose == "DELETE_ACCOUNT",
            EmailVerificationCode.used_at.is_(None),
        )
        .order_by(EmailVerificationCode.id.desc())
        .one()
    )
    code_row.expires_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=1)
    db.commit()

    exp_res = c.post(
        "/account-deletion/confirm",
        json={
            "channel": "EMAIL",
            "identifier": "external.user@example.com",
            "code": otp2,
            "confirmation_text": "DELETE",
            "request_ref": ext_req2.json()["request_ref"],
        },
    )
    assert exp_res.status_code == 401

    # Issue one more and confirm cleanly
    ext_req3 = c.post(
        "/account-deletion/request",
        json={"channel": "EMAIL", "identifier": "external.user@example.com"},
    )
    assert ext_req3.status_code == 200
    otp3 = _extract_latest_otp(db, mail, "external.user@example.com")
    ok = c.post(
        "/account-deletion/confirm",
        json={
            "channel": "EMAIL",
            "identifier": "external.user@example.com",
            "code": otp3,
            "confirmation_text": "DELETE",
            "request_ref": ext_req3.json()["request_ref"],
        },
    )
    assert ok.status_code == 200
    assert ok.json()["status"] == "COMPLETED"
    assert db.get(User, uid).deleted_at is not None

    # Replay of same code fails 401
    replay = c.post(
        "/account-deletion/confirm",
        json={
            "channel": "EMAIL",
            "identifier": "external.user@example.com",
            "code": otp3,
            "confirmation_text": "DELETE",
            "request_ref": ext_req3.json()["request_ref"],
        },
    )
    assert replay.status_code == 401


def test_admin_self_deletion_blocked_and_phone_channel_fails_closed(client, mail):
    c, db = client
    from app.models import AdminAccount

    tok, _headers = _register_email_user(
        c,
        db,
        mail,
        "admin.del@example.com",
        name="Admin User",
        phone="+919876540077",
    )
    admin_id = int(tok["user_id"])
    db.add(AdminAccount(user_id=admin_id, admin_role="SUPER_ADMIN"))
    db.commit()

    # Customer token for admin cannot exist normally, verify service-level block directly
    with pytest.raises(Exception) as exc:
        deletion_svc.request_authenticated_deletion(db, db.get(User, admin_id))
    assert getattr(exc.value, "status_code", None) == 403

    # Phone channel fails closed 503 (never accepts fixed TEST_OTP 349086)
    res_phone = c.post(
        "/account-deletion/request",
        json={"channel": "PHONE", "identifier": "+919876500111"},
    )
    assert res_phone.status_code == 503


def test_transaction_rollback_records_failed_status_without_partial_deletion(client, mail, monkeypatch):
    c, db = client
    tok, headers = _register_email_user(
        c,
        db,
        mail,
        "rollback.user@example.com",
        name="Karthik R",
        phone="+919876540009",
    )
    uid = int(tok["user_id"])

    req = c.post("/auth/delete-account/request", json={"channel": "EMAIL"}, headers=headers)
    assert req.status_code == 200
    ref = req.json()["request_ref"]
    otp = _extract_latest_otp(db, mail, "rollback.user@example.com")

    def _boom(db_arg, user_arg, now_arg):
        # Perform a destructive flush first, then crash to prove savepoint rolls it back!
        db_arg.query(AuthIdentity).filter(AuthIdentity.user_id == int(user_arg.id)).delete(synchronize_session=False)
        raise RuntimeError("Simulated DB error mid-deletion")

    monkeypatch.setattr(deletion_svc, "execute_user_deletion_and_anonymization", _boom)

    fail = c.post(
        "/auth/delete-account/confirm",
        json={"code": otp, "confirmation_text": "DELETE", "request_ref": ref},
        headers=headers,
    )
    assert fail.status_code == 500

    db.expire_all()
    user_after = db.get(User, uid)
    assert user_after.status == "active"
    assert user_after.deleted_at is None
    assert user_after.display_name == "Karthik R"
    # AuthIdentity rolled back cleanly!
    assert db.query(AuthIdentity).filter(AuthIdentity.user_id == uid).count() >= 1
    req_after = db.query(AccountDeletionRequest).filter(AccountDeletionRequest.request_ref == ref).one()
    assert req_after.status == "FAILED"
    assert req_after.failure_reason.startswith("DELETION_FAILED:")

    # Unknown status ref returns 404
    assert c.get("/account-deletion/status/DEL-00000000-MISSING").status_code == 404


def test_unverified_email_rejected_for_deletion_otp(client, mail):
    """Unverified users.email / unverified UserEmail rows must never receive deletion OTPs."""
    c, db = client
    tok = _buyer(c, "+919876540011")
    uid = int(tok["user_id"])
    headers = auth_header(tok["access_token"])

    # Set an unverified email via PATCH /users/me and unverified UserEmail row
    patch = c.patch("/users/me", json={"email": "unverified.target@example.com"}, headers=headers)
    assert patch.status_code == 200
    assert patch.json()["email_verified"] is False
    db.add(
        UserEmail(
            user_id=uid,
            email="unverified.target@example.com",
            verified_at=None,
            created_at=datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0),
            updated_at=datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0),
        )
    )
    db.commit()

    # In-app deletion must reject with 422 and queue zero emails
    outbox_before = db.query(EmailOutbox).count()
    res_auth = c.post("/auth/delete-account/request", json={"channel": "EMAIL"}, headers=headers)
    assert res_auth.status_code == 422
    assert db.query(EmailOutbox).count() == outbox_before

    # External deletion must never send OTP to unverified email either (generic 200, zero mail)
    res_ext = c.post(
        "/account-deletion/request",
        json={"channel": "EMAIL", "identifier": "unverified.target@example.com"},
    )
    assert res_ext.status_code == 200
    assert db.query(EmailOutbox).count() == outbox_before
    assert len(mail.sent) == 0


def test_email_and_phone_release_fresh_reregistration_and_orphan_otp_cleanup(client, mail):
    """Deleting a verified account releases both email & phone for new registrations with
    a brand-new user_id, zero restored entitlements/credits, and cleans orphan LOGIN/VERIFY OTPs."""
    c, db = client
    now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
    reusable_email = "release.both@example.com"
    reusable_phone = "+919876541234"
    other_email = "other.safe@example.com"

    # Seed a protected other user + their OTP code
    other_tok, _ = _register_email_user(c, db, mail, other_email, name="Other User", phone="+919876549999")
    other_uid = int(other_tok["user_id"])
    db.add(
        EmailVerificationCode(
            user_id=other_uid,
            purpose="LOGIN",
            email=other_email,
            code_hash="b" * 64,
            attempts=0,
            expires_at=now + timedelta(minutes=10),
            created_at=now,
        )
    )

    # Register target user (creates LOGIN EmailVerificationCode rows, some orphaned with user_id=None)
    tok, headers = _register_email_user(c, db, mail, reusable_email, name="Release Me", phone=reusable_phone)
    old_uid = int(tok["user_id"])
    db.add(ContactCreditAccount(user_id=old_uid, free_unlocks_used=3, credit_balance=12, created_at=now, updated_at=now))
    if db.query(UserRole).filter(UserRole.user_id == old_uid, UserRole.role == "OWNER").first() is None:
        db.add(UserRole(user_id=old_uid, role="OWNER", source="PAYMENT"))
    db.add(
        EmailVerificationCode(
            user_id=None,
            purpose="LOGIN",
            email=reusable_email,
            code_hash="c" * 64,
            attempts=0,
            expires_at=now + timedelta(minutes=10),
            created_at=now,
        )
    )
    db.add(
        EmailVerificationCode(
            user_id=None,
            purpose="VERIFY",
            email=reusable_email,
            code_hash="d" * 64,
            attempts=0,
            expires_at=now + timedelta(minutes=10),
            created_at=now,
        )
    )
    db.commit()

    # Delete account
    req = c.post("/auth/delete-account/request", json={"channel": "EMAIL"}, headers=headers)
    assert req.status_code == 200
    del_otp = _extract_latest_otp(db, mail, reusable_email)
    conf = c.post(
        "/auth/delete-account/confirm",
        json={"code": del_otp, "confirmation_text": "DELETE", "request_ref": req.json()["request_ref"]},
        headers=headers,
    )
    assert conf.status_code == 200
    assert conf.json()["status"] == "COMPLETED"

    # Orphan LOGIN/VERIFY/DELETE_ACCOUNT OTP rows for reusable_email are purged; other user's OTP intact
    assert (
        db.query(EmailVerificationCode)
        .filter(EmailVerificationCode.email == reusable_email)
        .count()
        == 0
    )
    assert (
        db.query(EmailVerificationCode)
        .filter(EmailVerificationCode.user_id == other_uid, EmailVerificationCode.email == other_email)
        .count()
        == 1
    )

    # Re-register using the SAME email and SAME phone immediately -> brand-new user_id, zero old entitlements
    tok_new, headers_new = _register_email_user(c, db, mail, reusable_email, name="Fresh Owner", phone=reusable_phone)
    new_uid = int(tok_new["user_id"])
    assert new_uid != old_uid
    me_new = c.get("/auth/me", headers=headers_new)
    assert me_new.status_code == 200
    me_json = me_new.json()
    assert me_json["id"] == new_uid
    assert set(me_json["available_roles"]) == {"BUYER", "OWNER"}
    cc_new = db.query(ContactCreditAccount).filter(ContactCreditAccount.user_id == new_uid).first()
    assert cc_new is None or (cc_new.credit_balance == 0 and cc_new.free_unlocks_used == 0)


def test_remote_media_cleanup_exclusive_isolation_and_retry(client, mail, monkeypatch, tmp_path):
    """Deleting an account cleans exclusive local & Cloudinary media, leaves another user's
    media untouched, and retries transient remote cleanup failures via MediaCleanupTask."""
    from app.models import MediaCleanupTask
    from app.services import photo_storage, storage as storage_svc

    c, db = client
    monkeypatch.setenv("RESTAMP_MEDIA_ROOT", str(tmp_path))

    # Other user with their own listing & media (plus a shared public_id edge case)
    other_tok = _buyer(c, "+919876500777")
    other_uid = int(other_tok["user_id"])
    grant_test_posting_plan(c, auth_header(other_tok["access_token"]))
    c.post("/users/me/role", json={"role": "OWNER"}, headers=auth_header(other_tok["access_token"]))
    other_lid = _listing(c, other_tok["access_token"], title="Other Safe Home")
    other_hex = "a" * 32
    other_storage_name = f"{other_lid}/{other_hex}.jpg"
    other_local_dir = tmp_path / "listings" / str(other_lid)
    other_local_dir.mkdir(parents=True, exist_ok=True)
    other_file = other_local_dir / f"{other_hex}.jpg"
    other_file.write_bytes(b"keep-other-image")
    db.add(
        PropertyMedia(
            property_listing_id=other_lid,
            url=f"https://t.test/media/{other_storage_name}",
            media_type="IMAGE",
            order_index=0,
            public_id=f"local:{other_storage_name}",
            uploaded_by=other_uid,
            moderation_status="APPROVED",
        )
    )
    db.add(
        PropertyMedia(
            property_listing_id=other_lid,
            url="https://t.test/shared-remote.jpg",
            media_type="IMAGE",
            order_index=1,
            public_id="restamp/listings/shared/asset.jpg",
            uploaded_by=other_uid,
            moderation_status="APPROVED",
        )
    )

    # Target user with exclusive local file + exclusive Cloudinary public_id + shared public_id
    tok, headers = _register_email_user(c, db, mail, "media.owner@example.com", name="Media Owner", phone="+919876542222")
    uid = int(tok["user_id"])
    grant_test_posting_plan(c, headers)
    c.post("/users/me/role", json={"role": "OWNER"}, headers=headers)
    lid = _listing(c, tok["access_token"], title="Delete Media Villa")
    target_hex = "b" * 32
    target_storage_name = f"{lid}/{target_hex}.jpg"
    target_dir = tmp_path / "listings" / str(lid)
    target_dir.mkdir(parents=True, exist_ok=True)
    target_file = target_dir / f"{target_hex}.jpg"
    target_file.write_bytes(b"delete-me-image")
    db.add(
        PropertyMedia(
            property_listing_id=lid,
            url=f"https://t.test/media/{target_storage_name}",
            media_type="IMAGE",
            order_index=0,
            public_id=f"local:{target_storage_name}",
            uploaded_by=uid,
            moderation_status="APPROVED",
        )
    )
    db.add(
        PropertyMedia(
            property_listing_id=lid,
            url="https://t.test/exclusive-cloud.jpg",
            media_type="IMAGE",
            order_index=1,
            public_id=f"restamp/listings/{lid}/photos/exclusive.jpg",
            uploaded_by=uid,
            moderation_status="APPROVED",
        )
    )
    db.add(
        PropertyMedia(
            property_listing_id=lid,
            url="https://t.test/shared-remote.jpg",
            media_type="IMAGE",
            order_index=2,
            public_id="restamp/listings/shared/asset.jpg",
            uploaded_by=uid,
            moderation_status="APPROVED",
        )
    )
    db.commit()

    # Simulate transient failure on first remote Cloudinary delete, then success on retry
    destroyed = []
    call_count = {"n": 0}

    def _mock_cloud_delete(pid: str):
        call_count["n"] += 1
        if call_count["n"] == 1:
            return False, "TimeoutError"
        destroyed.append(pid)
        return True, None

    monkeypatch.setattr(photo_storage, "delete_uploaded_image_result", _mock_cloud_delete)
    assert storage_svc.uploads_use_local_storage() in (True, False)

    req = c.post("/auth/delete-account/request", json={"channel": "EMAIL"}, headers=headers)
    assert req.status_code == 200
    otp = _extract_latest_otp(db, mail, "media.owner@example.com")
    conf = c.post(
        "/auth/delete-account/confirm",
        json={"code": otp, "confirmation_text": "DELETE", "request_ref": req.json()["request_ref"]},
        headers=headers,
    )
    assert conf.status_code == 200
    assert conf.json()["status"] == "COMPLETED"

    # Exclusive local file is deleted immediately; other user's file is intact
    assert not target_file.exists()
    assert other_file.exists()
    # Shared remote asset was NEVER scheduled/deleted
    assert "restamp/listings/shared/asset.jpg" not in destroyed
    assert (
        db.query(MediaCleanupTask)
        .filter(MediaCleanupTask.public_id == "restamp/listings/shared/asset.jpg")
        .count()
        == 0
    )

    # Exclusive remote Cloudinary task failed once -> queued PENDING with backoff for retry
    task = (
        db.query(MediaCleanupTask)
        .filter(MediaCleanupTask.public_id == f"restamp/listings/{lid}/photos/exclusive.jpg")
        .one()
    )
    assert task.status == "PENDING"
    assert task.attempts == 1
    assert task.last_error == "TimeoutError"

    # When retry becomes due, background cleanup completes cleanly
    task.next_attempt_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=1)
    db.commit()
    retry_res = deletion_svc.process_pending_media_cleanups(db, batch_size=10)
    assert retry_res["completed"] == 1
    db.expire(task)
    assert task.status == "COMPLETED"
    assert f"restamp/listings/{lid}/photos/exclusive.jpg" in destroyed
    assert "restamp/listings/shared/asset.jpg" not in destroyed


def test_reg_tokens_cleaned_on_deletion_and_repeated_cycle_twice(client, mail, monkeypatch):
    """Repeated register -> delete -> register cycles with the same email & phone
    must purge orphaned `purpose='REG'` rows without touching other users' OTP rows."""
    c, db = client
    monkeypatch.setattr(email_otp_svc, "EMAIL_OTP_RESEND_COOLDOWN_SECONDS", 0)
    monkeypatch.setattr(deletion_svc, "RESEND_COOLDOWN_SECONDS", 0)
    now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)

    cycle_email = "cycle.user@example.com"
    cycle_phone = "+919876543333"
    unrelated_email = "unrelated.keep@example.com"

    # Seed unrelated user's LOGIN and REG records that must NEVER be deleted
    db.add(
        EmailVerificationCode(
            user_id=None,
            purpose="REG",
            email=unrelated_email,
            code_hash="e" * 64,
            attempts=0,
            expires_at=now + timedelta(minutes=15),
            created_at=now,
        )
    )
    db.add(
        EmailVerificationCode(
            user_id=None,
            purpose="LOGIN",
            email=unrelated_email,
            code_hash="f" * 64,
            attempts=0,
            expires_at=now + timedelta(minutes=10),
            created_at=now,
        )
    )
    db.commit()

    seen_uids = set()
    for cycle in range(2):
        # Register (creates purpose='LOGIN' and purpose='REG' rows)
        tok, headers = _register_email_user(
            c, db, mail, cycle_email, name=f"Cycle User {cycle}", phone=cycle_phone
        )
        uid = int(tok["user_id"])
        assert uid not in seen_uids
        seen_uids.add(uid)

        # Add an extra orphaned unconsumed REG row for the same email
        db.add(
            EmailVerificationCode(
                user_id=None,
                purpose="REG",
                email=cycle_email,
                code_hash=f"{cycle}" * 64,
                attempts=0,
                expires_at=now + timedelta(minutes=15),
                created_at=now,
            )
        )
        db.commit()

        # Delete account
        req = c.post("/auth/delete-account/request", json={"channel": "EMAIL"}, headers=headers)
        assert req.status_code == 200, req.text
        del_otp = _extract_latest_otp(db, mail, cycle_email)
        conf = c.post(
            "/auth/delete-account/confirm",
            json={"code": del_otp, "confirmation_text": "DELETE", "request_ref": req.json()["request_ref"]},
            headers=headers,
        )
        assert conf.status_code == 200, conf.text
        assert conf.json()["status"] == "COMPLETED"

        # ALL OTP / REG records for cycle_email are purged
        remaining_target = (
            db.query(EmailVerificationCode)
            .filter(EmailVerificationCode.email == cycle_email)
            .count()
        )
        assert remaining_target == 0

        # Unrelated user's REG and LOGIN records remain intact
        remaining_unrelated = (
            db.query(EmailVerificationCode)
            .filter(EmailVerificationCode.email == unrelated_email)
            .count()
        )
        assert remaining_unrelated == 2


def test_duplicate_otp_verify_consumes_once(client, mail, monkeypatch):
    """Submitting the same email OTP twice must succeed only once; the second call returns 401."""
    c, db = client
    monkeypatch.setattr(email_otp_svc, "EMAIL_OTP_RESEND_COOLDOWN_SECONDS", 0)
    email = "singleuse.otp@example.com"

    req = c.post("/auth/email/otp/request", json={"email": email})
    assert req.status_code == 200, req.text
    otp = _extract_latest_otp(db, mail, email)

    first = c.post("/auth/email/otp/verify", json={"email": email, "code": otp})
    assert first.status_code == 200, first.text
    assert first.json()["requires_registration"] is True

    second = c.post("/auth/email/otp/verify", json={"email": email, "code": otp})
    assert second.status_code == 401, second.text
