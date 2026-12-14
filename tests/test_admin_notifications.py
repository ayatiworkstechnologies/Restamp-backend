"""Module 4 tests: Admin Push & Email Notification Management."""
from __future__ import annotations

import uuid

from sqlalchemy import text

from app.services import email as email_svc
from app.services import email_providers, push as push_svc, push_providers
from app.services.email_providers import MemoryProvider as EmailMem
from app.services.push_providers import MemoryProvider as PushMem
from tests.conftest import auth_header, captured_otp_code, grant_test_role
from tests.test_admin import _admin, _user


class _Shared:
    def __init__(self, session):
        self._s = session

    def __getattr__(self, name):
        return getattr(self._s, name)

    def close(self):
        pass


def _make_user(c, session, *, role: str, email_addr: str | None = None, expo_token: str | None = None):
    phone = f"+91655{int(uuid.uuid4().hex[:7], 16) % 10000000:07d}"
    assert c.post("/auth/otp/request", json={"phone": phone}).status_code == 200
    v = c.post(
        "/auth/otp/verify",
        json={"phone": phone, "code": captured_otp_code(phone), "account_type": "DEALER" if role == "BROKER" else role},
    )
    assert v.status_code == 200, v.text
    uid = int(v.json()["user_id"])
    uh = auth_header(v.json()["access_token"])
    norm_role = "BROKER" if role == "DEALER" else role
    grant_test_role(c, uid, norm_role)
    assert c.post("/users/me/role", json={"role": norm_role}, headers=uh).status_code == 200
    if email_addr:
        session.execute(
            text(
                "INSERT INTO user_emails (user_id, email, verified_at, created_at, updated_at) "
                "VALUES (:u, :e, NOW(), NOW(), NOW()) "
                "ON DUPLICATE KEY UPDATE email=:e, verified_at=NOW()"
            ),
            {"u": uid, "e": email_addr},
        )
        session.flush()
    if expo_token:
        r_dev = c.post("/users/me/push/devices", headers=uh, json={"token": expo_token, "platform": "android"})
        assert r_dev.status_code in (200, 201), r_dev.text
    return uid, uh


def test_notification_channel_validation_and_rbac(client):
    c, session = client
    ah, _ = _admin(c, session)
    uh, _ = _user(c)

    # Unauthenticated & non-admin blocked
    assert c.post("/admin/notifications", json={"title": "Hi", "message": "Body", "target_type": "ALL", "send_push": True}).status_code == 401
    assert c.post("/admin/notifications", headers=uh, json={"title": "Hi", "message": "Body", "target_type": "ALL", "send_push": True}).status_code == 403

    # Neither channel enabled -> rejected 422
    r_none = c.post(
        "/admin/notifications",
        headers=ah,
        json={"title": "Hi", "message": "Body", "target_type": "ALL", "send_push": False, "send_email": False},
    )
    assert r_none.status_code == 422

    # Notification privilege uses dedicated notifications.send/notifications.view (never users.suspend)
    rev_h, _ = _admin(c, session, "LISTING_REVIEWER")
    r_rev_send = c.post(
        "/admin/notifications",
        headers=rev_h,
        json={"title": "Hi", "message": "Body", "target_type": "ALL", "send_push": True},
    )
    assert r_rev_send.status_code == 403 and r_rev_send.json() == {"detail": "notifications.send permission required"}
    r_rev_list = c.get("/admin/notifications", headers=rev_h)
    assert r_rev_list.status_code == 403 and r_rev_list.json() == {"detail": "notifications.view permission required"}


def test_push_only_email_only_both_and_targeting(client):
    c, session = client
    email_mem = EmailMem()
    push_mem = PushMem()
    email_providers.set_provider_for_tests(email_mem)
    push_providers.set_provider_for_tests(push_mem)
    try:
        ah, _ = _admin(c, session)
        uid_owner, _ = _make_user(
            c, session, role="OWNER", email_addr="owner_notif@example.com", expo_token="ExpoPushToken[ownerToken12345678901234]"
        )
        uid_buyer, _ = _make_user(
            c, session, role="BUYER", email_addr="buyer_notif@example.com", expo_token="ExpoPushToken[buyerToken12345678901234]"
        )
        uid_dealer, _ = _make_user(
            c, session, role="BROKER", email_addr="dealer_notif@example.com", expo_token="ExpoPushToken[dealeToken12345678901234]"
        )
        # Flush welcome emails first
        email_svc.process_outbox(session_factory=lambda: _Shared(session))
        email_mem.sent.clear()
        push_mem.sent.clear()

        # 1) Push only to OWNER role
        r_push = c.post(
            "/admin/notifications",
            headers=ah,
            json={
                "title": "Owner Promo",
                "message": "Special owner benefits today",
                "target_type": "ROLE",
                "target_role": "OWNER",
                "send_push": True,
                "send_email": False,
            },
        )
        assert r_push.status_code == 201, r_push.text
        cid_push = r_push.json()["id"]
        push_svc.process_outbox(session_factory=lambda: _Shared(session))
        assert any("ownerToken12345678901234" in m.to for m, _k in push_mem.sent)
        assert not any(m.to == "owner_notif@example.com" for m, _k in email_mem.sent)
        c_push = c.get(f"/admin/notifications/{cid_push}", headers=ah).json()
        assert c_push["stats"]["push_sent"] >= 1 and c_push["stats"]["email_total"] == 0

        push_mem.sent.clear()
        email_mem.sent.clear()

        # 2) Email only to BUYER role
        r_mail = c.post(
            "/admin/notifications",
            headers=ah,
            json={
                "title": "Buyer Alert",
                "message": "New listings in Chennai",
                "target_type": "ROLE",
                "target_role": "BUYER",
                "send_push": False,
                "send_email": True,
            },
        )
        assert r_mail.status_code == 201, r_mail.text
        cid_mail = r_mail.json()["id"]
        email_svc.process_outbox(session_factory=lambda: _Shared(session))
        assert any(m.to == "buyer_notif@example.com" for m, _k in email_mem.sent)
        assert len(push_mem.sent) == 0
        assert c.get(f"/admin/notifications/{cid_mail}", headers=ah).json()["stats"]["email_sent"] >= 1

        push_mem.sent.clear()
        email_mem.sent.clear()

        # 3) Both channels to individually targeted DEALER & OWNER users
        r_both = c.post(
            "/admin/notifications",
            headers=ah,
            json={
                "title": "Dual Notice",
                "message": "Important update for your account",
                "kind": "ALERT",
                "target_type": "USERS",
                "user_ids": [uid_dealer, uid_owner],
                "send_push": True,
                "send_email": True,
                "link": "/pricing",
            },
        )
        assert r_both.status_code == 201, r_both.text
        cid_both = r_both.json()["id"]
        assert r_both.json()["total_recipients"] == 2
        email_svc.process_outbox(session_factory=lambda: _Shared(session))
        push_svc.process_outbox(session_factory=lambda: _Shared(session))
        assert {m.to for m, _k in email_mem.sent} == {"dealer_notif@example.com", "owner_notif@example.com"}
        assert len(push_mem.sent) == 2

        delivs = c.get(f"/admin/notifications/{cid_both}/deliveries", headers=ah).json()
        assert delivs["total"] == 4
        assert all(d["status"] == "SENT" for d in delivs["items"])

        # 3b) Both BROKER and DEALER target_role map cleanly to BROKER accounts
        email_mem.sent.clear()
        r_dealer = c.post(
            "/admin/notifications",
            headers=ah,
            json={
                "title": "Dealer Channel",
                "message": "Dealer PIN offer",
                "target_type": "ROLE",
                "target_role": "DEALER",
                "send_email": True,
            },
        )
        assert r_dealer.status_code == 201 and r_dealer.json()["target_role"] == "BROKER"
        email_svc.process_outbox(session_factory=lambda: _Shared(session))
        assert any(m.to == "dealer_notif@example.com" for m, _k in email_mem.sent)

        email_mem.sent.clear()
        r_broker = c.post(
            "/admin/notifications",
            headers=ah,
            json={
                "title": "Broker Channel",
                "message": "Broker PIN offer",
                "target_type": "ROLE",
                "target_role": "BROKER",
                "send_email": True,
            },
        )
        assert r_broker.status_code == 201 and r_broker.json()["target_role"] == "BROKER"
        email_svc.process_outbox(session_factory=lambda: _Shared(session))
        assert any(m.to == "dealer_notif@example.com" for m, _k in email_mem.sent)

        # 4) ALL targeting creates campaign covering active users
        r_all = c.post(
            "/admin/notifications",
            headers=ah,
            json={"title": "All Users", "message": "System maintenance notice", "target_type": "ALL", "send_push": True},
        )
        assert r_all.status_code == 201
        assert r_all.json()["total_recipients"] >= 3
    finally:
        email_providers.set_provider_for_tests(None)
        push_providers.set_provider_for_tests(None)


def test_failed_deliveries_invalid_token_and_retry_without_duplicates(client):
    c, session = client
    email_mem = EmailMem()
    push_mem = PushMem()
    email_providers.set_provider_for_tests(email_mem)
    push_providers.set_provider_for_tests(push_mem)
    try:
        ah, _ = _admin(c, session)
        u_good, uh_good = _make_user(
            c, session, role="OWNER", email_addr="good_retry@example.com", expo_token="ExpoPushToken[goodRetryToken1234567890]"
        )
        u_bad, _ = _make_user(
            c, session, role="OWNER", email_addr="bad_retry@example.com", expo_token="ExpoPushToken[badRetryToken12345678901]"
        )
        email_svc.process_outbox(session_factory=lambda: _Shared(session))
        email_mem.sent.clear()
        push_mem.sent.clear()

        # Make u_bad's email permanently fail and u_bad's device fail via recipient rejection
        # First send email+push to both
        r = c.post(
            "/admin/notifications",
            headers=ah,
            json={
                "title": "Retry Campaign",
                "message": "Verify retry safety",
                "target_type": "USERS",
                "user_ids": [u_good, u_bad],
                "send_push": True,
                "send_email": True,
            },
        )
        assert r.status_code == 201
        cid = r.json()["id"]

        # Simulate push failing permanently for u_bad's device and email failing permanently for u_bad
        push_mem.fail_with = "recipient"
        # First let u_good succeed? Easier: send u_bad failed by marking fail_with then processing one batch, OR fail recipient via email recipient refusal!
        push_mem.fail_with = None
        push_svc.process_outbox(session_factory=lambda: _Shared(session))
        assert len(push_mem.sent) == 2

        # Now test permanent email failure for u_bad ONLY: fail EMAIL via recipient error before processing u_bad
        bad_outbox_id = session.execute(
            text("SELECT email_outbox_id FROM admin_notification_deliveries WHERE campaign_id=:c AND user_id=:u AND channel='EMAIL'"),
            {"c": cid, "u": u_bad},
        ).scalar()
        # Process u_good email successfully first by temporarily setting u_bad's next_attempt_at far away
        session.execute(text("UPDATE email_outbox SET next_attempt_at = UTC_TIMESTAMP() + INTERVAL 1 HOUR WHERE id=:i"), {"i": bad_outbox_id})
        session.flush()
        assert email_svc.process_outbox(session_factory=lambda: _Shared(session))["sent"] == 1
        assert len(email_mem.sent) == 1 and email_mem.sent[0][0].to == "good_retry@example.com"

        # Now process u_bad email with permanent recipient rejection
        session.execute(text("UPDATE email_outbox SET next_attempt_at = UTC_TIMESTAMP() - INTERVAL 5 SECOND WHERE id=:i"), {"i": bad_outbox_id})
        session.flush()
        email_mem.fail_with = "recipient"
        assert email_svc.process_outbox(session_factory=lambda: _Shared(session))["failed"] == 1
        email_mem.fail_with = None

        camp = c.get(f"/admin/notifications/{cid}", headers=ah).json()
        assert camp["stats"]["email_sent"] == 1 and camp["stats"]["email_failed"] == 1
        assert camp["status"] == "PARTIAL"

        # Retry ONLY failed deliveries -> ONLY u_bad is queued again, NEVER u_good!
        email_mem.sent.clear()
        r_retry = c.post(f"/admin/notifications/{cid}/retry", headers=ah, json={"channel": "EMAIL"})
        assert r_retry.status_code == 200, r_retry.text
        assert r_retry.json()["attempted"] == 1 and r_retry.json()["queued"] == 1

        email_svc.process_outbox(session_factory=lambda: _Shared(session))
        assert [m.to for m, _k in email_mem.sent] == ["bad_retry@example.com"]
        final_camp = c.get(f"/admin/notifications/{cid}", headers=ah).json()
        assert final_camp["status"] == "SENT"
        assert final_camp["stats"]["email_sent"] == 2 and final_camp["stats"]["email_failed"] == 0

        # Invalid device token handling test via push receipt / send failure
        u_inv, uh_inv = _make_user(c, session, role="BUYER", expo_token="ExpoPushToken[invalidTok123456789012]")
        r_inv = c.post(
            "/admin/notifications",
            headers=ah,
            json={"title": "Inv Token Test", "message": "Check token", "target_type": "USERS", "user_ids": [u_inv], "send_push": True},
        )
        assert r_inv.status_code == 201
        cid_inv = r_inv.json()["id"]
        push_mem.fail_with = "recipient"
        push_svc.process_outbox(session_factory=lambda: _Shared(session))
        push_mem.fail_with = None
        inv_camp = c.get(f"/admin/notifications/{cid_inv}", headers=ah).json()
        assert inv_camp["status"] == "FAILED" and inv_camp["stats"]["push_failed"] == 1
        dev_status = session.execute(text("SELECT status FROM push_devices WHERE user_id=:u"), {"u": u_inv}).scalar()
        assert dev_status == "INVALID"
    finally:
        email_providers.set_provider_for_tests(None)
        push_providers.set_provider_for_tests(None)
