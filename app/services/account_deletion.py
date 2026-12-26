"""Permanent account deletion & PII anonymization service.

Supports two verification entrypoints:
1. Authenticated in-app / logged-in web initiation + OTP confirmation
   (`POST /auth/delete-account/request`, `POST /auth/delete-account/confirm`).
2. External public web initiation + OTP confirmation for uninstalled /
   logged-out users (`POST /account-deletion/request`,
   `POST /account-deletion/confirm`, `GET /account-deletion/status/{request_ref}`).

Security & compliance invariants:
- Verification uses random 6-digit OTPs delivered to the verified email via
  SMTP (`EmailVerificationCode` purpose `"DELETE_ACCOUNT"` with domain-separated
  HMAC-SHA256 digest, 10-minute TTL, single-use, 5-attempt lockout, 60s resend
  cooldown, and hourly IP + per-target rate limits). Fixed test codes are NEVER
  accepted for permanent account deletion.
- Public website endpoints prevent user enumeration: `POST /account-deletion/request`
  returns the same generic 200 payload whether or not an active account matches,
  and `POST /account-deletion/confirm` returns a constant 401 on any mismatch.
- `GET /account-deletion/status/{request_ref}` never returns PII (only opaque
  `request_ref`, `status`, `source`, and timestamps).
- Execution runs inside a DB savepoint: partial deletion can never commit; any
  unexpected error rolls back all data mutations and records `status="FAILED"`
  with a sanitized error code.
- Sensitive values (OTPs, tokens, emails, phones) are never logged.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException, Request, status
from sqlalchemy import or_, update
from sqlalchemy.orm import Session

from .. import worker as worker_mod
from ..config import (
    email_otp_per_email_limit_hour,
    email_otp_per_ip_limit_hour,
    email_otp_verify_per_ip_limit_hour,
    settings,
)
from ..db import SessionLocal
from ..models import (
    AccountDeletionRequest,
    ActiveEnquiry,
    AdminNotificationDelivery,
    AuditLog,
    AuthIdentity,
    BrokerPostcodeAccessCurrent,
    BrokerPostcodeAccessHistory,
    ContactCreditAccount,
    ContactRevealAudit,
    ConversationReadState,
    DealerAreaSubscription,
    DealerFreePinGrant,
    DealerPinSubscription,
    EmailOutbox,
    EmailVerificationCode,
    Enquiry,
    Entitlement,
    InvoiceDelivery,
    LeadNote,
    ListingDraft,
    MediaCleanupTask,
    Notification,
    PhysicalProperty,
    PropertyContactUnlock,
    PropertyDocument,
    PropertyListing,
    PropertyMedia,
    PropertyVisit,
    PushDelivery,
    PushDevice,
    PushOutbox,
    PushPreference,
    RefreshToken,
    RoleHistory,
    SavedProperty,
    Subscription,
    User,
    UserCurrentRole,
    UserEmail,
    UserRole,
    ViewedProperty,
)
from . import email as email_svc
from . import rate_limit as rl_svc
from . import storage as storage_svc
from . import users_roles
from .refresh_tokens import revoke_user_refresh_tokens

log = logging.getLogger("restamp.account_deletion")

DELETE_ACCOUNT_PURPOSE = "DELETE_ACCOUNT"
OTP_TTL_SECONDS = 600  # 10 minutes
OTP_MAX_ATTEMPTS = 5
RESEND_COOLDOWN_SECONDS = 60
CONFIRMATION_WORD = "DELETE"
DELETED_USER_DISPLAY_NAME = "Deleted User"
REDACTED_EMAIL = "deleted@redacted.invalid"
MEDIA_CLEANUP_MAX_ATTEMPTS = 8
MEDIA_CLEANUP_BACKOFF_SECONDS = (60, 300, 900, 3600, 14400, 43200)

UNAVAILABLE_503 = "Email verification service is currently unavailable. Please try again later."
PHONE_UNAVAILABLE_503 = (
    "SMS verification is not available right now. Please enter the email address "
    "registered on your Restamp account, or sign in via the app or website."
)
INVALID_OR_EXPIRED_CODE = "Invalid or expired verification code."
CONFIRMATION_REQUIRED_DETAIL = "Please type DELETE to confirm permanent account deletion."


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def _utc_out(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _new_request_ref(now: datetime) -> str:
    return f"DEL-{now.strftime('%Y%m%d')}-{secrets.token_hex(4).upper()}"


def _target_hash(channel: str, identifier: str) -> str:
    msg = f"{channel}:{identifier}".encode("utf-8")
    return hmac.new(email_svc._secret(b"restamp-account-deletion-target"), msg, hashlib.sha256).hexdigest()


def _deletion_code_hash(user_id: int, norm_email: str, code: str) -> str:
    msg = f"delete:{int(user_id)}:{norm_email}:{code}".encode("utf-8")
    return hmac.new(email_svc._secret(b"restamp-account-deletion-code"), msg, hashlib.sha256).hexdigest()


def _mask_email(norm_email: str) -> str:
    local, _, domain = norm_email.partition("@")
    if len(local) <= 2:
        masked_local = local[0] + "*" * max(1, len(local) - 1) if local else "*"
    else:
        masked_local = local[:2] + "*" * min(4, len(local) - 2)
    return f"{masked_local}@{domain}" if domain else masked_local


def _invalidate_deletion_codes(db: Session, *, user_id: int | None = None, norm_email: str | None = None, now: datetime) -> None:
    q = update(EmailVerificationCode).where(
        EmailVerificationCode.purpose == DELETE_ACCOUNT_PURPOSE,
        EmailVerificationCode.used_at.is_(None),
    )
    if user_id is not None:
        q = q.where(EmailVerificationCode.user_id == int(user_id))
    if norm_email is not None:
        q = q.where(EmailVerificationCode.email == norm_email)
    db.execute(q.values(used_at=now))


def _enforce_ip_limit(db: Session, request: Request | None, scope: str, limit: int) -> None:
    ip_id = rl_svc.ip_bucket_id(request) if request is not None else "no-request"
    rl_svc.check_and_hit(
        db,
        f"acctdel:{scope}:ip:{ip_id}",
        (rl_svc.Limit("ip:1h", limit, 3600),),
    )


def _enforce_target_rate_limits(db: Session, t_hash: str, now: datetime) -> None:
    recent = (
        db.query(AccountDeletionRequest.created_at)
        .filter(
            AccountDeletionRequest.target_hash == t_hash,
            AccountDeletionRequest.created_at >= now - timedelta(hours=1),
        )
        .order_by(AccountDeletionRequest.created_at.desc())
        .all()
    )
    if recent:
        elapsed = (now - recent[0][0]).total_seconds()
        if elapsed < RESEND_COOLDOWN_SECONDS:
            wait = max(1, int(RESEND_COOLDOWN_SECONDS - elapsed))
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Please wait before requesting another verification code.",
                headers={"Retry-After": str(wait)},
            )
    if len(recent) >= email_otp_per_email_limit_hour():
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many deletion requests. Please try again later.",
            headers={"Retry-After": "3600"},
        )


def _resolve_user_email_for_deletion(db: Session, user: User) -> str | None:
    """Resolve ONLY a verified email address for account-deletion OTP delivery.

    Unverified `users.email` values (for example from profile edits or unverified
    onboarding payloads) are strictly excluded so deletion OTPs are never sent to
    an unverified address.
    """
    ue = db.get(UserEmail, int(user.id))
    if ue is not None and ue.verified_at is not None and ue.email:
        try:
            return email_svc.normalize_email(ue.email)
        except ValueError:
            pass
    ident = (
        db.query(AuthIdentity)
        .filter(AuthIdentity.user_id == int(user.id), AuthIdentity.provider == "email")
        .first()
    )
    if ident is not None and ident.provider_identifier:
        try:
            return email_svc.normalize_email(ident.provider_identifier)
        except ValueError:
            pass
    return None


def _find_active_non_admin_user_by_email(db: Session, norm_email: str) -> User | None:
    ident = (
        db.query(AuthIdentity)
        .filter(
            AuthIdentity.provider == "email",
            AuthIdentity.provider_identifier == norm_email,
        )
        .first()
    )
    candidate_user: User | None = db.get(User, int(ident.user_id)) if ident is not None else None
    if candidate_user is None:
        ue = (
            db.query(UserEmail)
            .filter(UserEmail.email == norm_email, UserEmail.verified_at.is_not(None))
            .first()
        )
        if ue is not None:
            candidate_user = db.get(User, int(ue.user_id))
    if candidate_user is None or candidate_user.deleted_at is not None:
        return None
    if users_roles.is_admin(db, int(candidate_user.id)):
        return None
    return candidate_user


def get_policy_summary() -> dict:
    return {
        "app_name": "Restamp",
        "developer_name": "RESTAMP Real Estate Marketplace",
        "package_name": "com.restamp.app",
        "deletion_url": "https://restamp.in/account-deletion",
        "support_email": "support@restamp.in",
        "summary": (
            "Permanent account deletion revokes all active sessions, erases or irreversibly "
            "anonymizes your personal profile and login details (releasing both registered "
            "email and phone identities), unpublishes and removes your property listings "
            "and listing media, and cancels active subscriptions and Dealer area access. "
            "Financial invoices, payment ledger records, and non-PII security audit records "
            "are retained only as required under applicable Indian law."
        ),
        "categories": [
            {
                "category": "Profile, login identities & sessions (name, email, mobile number, avatar, Google link, refresh tokens)",
                "handling": "DELETED",
                "retention_period": "Deleted / anonymized immediately upon OTP confirmation",
                "reason": "Permanent account erasure, release of email/phone identities, and prevention of unauthorized future access.",
            },
            {
                "category": "Push notification tokens, saved/viewed history, property drafts & unsubmitted data",
                "handling": "DELETED",
                "retention_period": "Deleted immediately upon OTP confirmation",
                "reason": "No longer required once your account is deleted.",
            },
            {
                "category": "Property listings, media & exact location coordinates",
                "handling": "DELETED",
                "retention_period": "Unpublished, media purged/queued, and personal contact/address details erased immediately",
                "reason": "Removes your listings from public and dealer search immediately.",
            },
            {
                "category": "Enquiries, site visits & historical message threads",
                "handling": "ANONYMIZED",
                "retention_period": "Open leads/visits closed immediately; historical messages shown as 'Deleted User'",
                "reason": "Preserves the other party's transaction context without exposing your name, phone, or email.",
            },
            {
                "category": "Payments, GST tax invoices, refunds & subscription billing records",
                "handling": "RETAINED",
                "retention_period": "Retained only for the period required under applicable Indian tax, GST, and accounting laws",
                "reason": "Tax, GST invoicing, accounting bookkeeping, and dispute resolution (schedule subject to formal legal review). Active entitlements are cancelled immediately.",
            },
            {
                "category": "Security & account-deletion audit records (non-PII reference & timestamp)",
                "handling": "RETAINED",
                "retention_period": "Retained only as needed for security, fraud prevention, and proof of completion",
                "reason": "Proof of deletion (DEL-...) and security audit compliance without storing OTPs, tokens, emails, or phone numbers (schedule subject to formal legal review).",
            },
        ],
    }


def request_authenticated_deletion(
    db: Session,
    user: User,
    *,
    channel: str = "EMAIL",
    request: Request | None = None,
) -> dict:
    if users_roles.is_admin(db, int(user.id)):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin accounts cannot be deleted via customer self-service.",
        )
    if channel != "EMAIL":
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=PHONE_UNAVAILABLE_503)

    norm_email = _resolve_user_email_for_deletion(db, user)
    if not norm_email:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Add and verify an email address on your account before requesting permanent deletion.",
        )
    if not email_svc.delivery_available():
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=UNAVAILABLE_503)

    _enforce_ip_limit(db, request, "req", email_otp_per_ip_limit_hour())
    now = _now()
    t_hash = _target_hash("EMAIL_OTP", norm_email)
    _enforce_target_rate_limits(db, t_hash, now)

    _invalidate_deletion_codes(db, user_id=int(user.id), norm_email=norm_email, now=now)
    code = f"{secrets.randbelow(1_000_000):06d}"
    code_row = EmailVerificationCode(
        user_id=int(user.id),
        purpose=DELETE_ACCOUNT_PURPOSE,
        email=norm_email,
        code_hash=_deletion_code_hash(int(user.id), norm_email, code),
        attempts=0,
        expires_at=now + timedelta(seconds=OTP_TTL_SECONDS),
        created_at=now,
    )
    db.add(code_row)
    db.flush()

    req_row = AccountDeletionRequest(
        request_ref=_new_request_ref(now),
        user_id=int(user.id),
        source="IN_APP",
        channel="EMAIL_OTP",
        target_hash=t_hash,
        status="PENDING_VERIFICATION",
        created_at=now,
        updated_at=now,
    )
    db.add(req_row)
    db.flush()

    queued = email_svc._enqueue(
        db,
        user_id=int(user.id),
        category="VERIFICATION",
        template="ACCOUNT_DELETION_OTP",
        to_email=norm_email,
        payload={
            "code_enc": email_svc._fernet().encrypt(code.encode("ascii")).decode("ascii"),
            "code_id": int(code_row.id),
        },
        dedupe_key=f"acct-del:{int(code_row.id)}",
        notification_id=None,
    )
    if not queued:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=UNAVAILABLE_503)

    db.add(
        AuditLog(
            user_id=int(user.id),
            action="ACCOUNT_DELETION_REQUESTED",
            entity=f"user:{int(user.id)}",
            after_json={"request_ref": req_row.request_ref, "source": "IN_APP"},
            ip_address=request.client.host if request and request.client else None,
            created_at=now,
        )
    )
    db.commit()
    worker_mod.wake_email_worker()
    log.info("Issued in-app account deletion challenge ref=%s", req_row.request_ref)

    return {
        "request_ref": req_row.request_ref,
        "status": "PENDING_VERIFICATION",
        "channel": "EMAIL_OTP",
        "masked_destination": _mask_email(norm_email),
        "expires_in_seconds": OTP_TTL_SECONDS,
        "message": "A 6-digit verification code has been sent to your registered email address.",
    }


def request_external_deletion(
    db: Session,
    *,
    channel: str,
    identifier: str,
    request: Request | None = None,
) -> dict:
    if channel != "EMAIL":
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=PHONE_UNAVAILABLE_503)

    try:
        norm_email = email_svc.normalize_email(identifier)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Enter a valid email address.",
        )

    if not email_svc.delivery_available():
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=UNAVAILABLE_503)

    _enforce_ip_limit(db, request, "req", email_otp_per_ip_limit_hour())
    now = _now()
    t_hash = _target_hash("EMAIL_OTP", norm_email)
    _enforce_target_rate_limits(db, t_hash, now)

    req_row = AccountDeletionRequest(
        request_ref=_new_request_ref(now),
        user_id=None,
        source="WEBSITE",
        channel="EMAIL_OTP",
        target_hash=t_hash,
        status="PENDING_VERIFICATION",
        created_at=now,
        updated_at=now,
    )

    user = _find_active_non_admin_user_by_email(db, norm_email)
    if user is not None:
        req_row.user_id = int(user.id)
        db.add(req_row)
        db.flush()

        _invalidate_deletion_codes(db, user_id=int(user.id), norm_email=norm_email, now=now)
        code = f"{secrets.randbelow(1_000_000):06d}"
        code_row = EmailVerificationCode(
            user_id=int(user.id),
            purpose=DELETE_ACCOUNT_PURPOSE,
            email=norm_email,
            code_hash=_deletion_code_hash(int(user.id), norm_email, code),
            attempts=0,
            expires_at=now + timedelta(seconds=OTP_TTL_SECONDS),
            created_at=now,
        )
        db.add(code_row)
        db.flush()

        queued = email_svc._enqueue(
            db,
            user_id=int(user.id),
            category="VERIFICATION",
            template="ACCOUNT_DELETION_OTP",
            to_email=norm_email,
            payload={
                "code_enc": email_svc._fernet().encrypt(code.encode("ascii")).decode("ascii"),
                "code_id": int(code_row.id),
            },
            dedupe_key=f"acct-del-web:{int(code_row.id)}",
            notification_id=None,
        )
        if not queued:
            db.rollback()
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=UNAVAILABLE_503)

        db.add(
            AuditLog(
                user_id=int(user.id),
                action="ACCOUNT_DELETION_REQUESTED",
                entity=f"user:{int(user.id)}",
                after_json={"request_ref": req_row.request_ref, "source": "WEBSITE"},
                ip_address=request.client.host if request and request.client else None,
                created_at=now,
            )
        )
        db.commit()
        worker_mod.wake_email_worker()
    else:
        # Record a non-user-linked tracking row so rate limits and request_ref status
        # remain uniform and do not leak whether the email exists in Restamp.
        db.add(req_row)
        db.commit()

    log.info("Processed external account deletion request ref=%s", req_row.request_ref)
    return {
        "request_ref": req_row.request_ref,
        "status": "PENDING_VERIFICATION",
        "channel": "EMAIL_OTP",
        "expires_in_seconds": OTP_TTL_SECONDS,
        "message": (
            "If an active Restamp account is associated with that email address, "
            "a 6-digit verification code has been sent."
        ),
    }


def _extract_storage_id(public_id: str | None, url: str | None) -> str | None:
    """Resolve a storage identifier (`local:<name>` or Cloudinary `public_id`) safely."""
    pid = (public_id or "").strip()
    if pid:
        return pid[:255]
    raw_url = (url or "").strip()
    if not raw_url:
        return None
    media_prefix = (settings.MEDIA_URL_PREFIX or "/media").rstrip("/") + "/"
    idx = raw_url.find(media_prefix)
    if idx != -1:
        candidate = raw_url[idx + len(media_prefix):].split("?", 1)[0].strip("/")
        try:
            storage_svc._check_storage_name(candidate)
            return f"{storage_svc.LOCAL_PREFIX}{candidate}"[:255]
        except ValueError:
            return None
    return None


def _collect_exclusive_media_public_ids(db: Session, listing_ids: list[int]) -> list[str]:
    """Return storage IDs belonging exclusively to `listing_ids`.

    Any `public_id` or `url` still referenced by a `PropertyMedia` or
    `PropertyDocument` row outside `listing_ids` is skipped so another user's
    media is never removed.
    """
    if not listing_ids:
        return []
    candidates: dict[str, tuple[str | None, str | None]] = {}
    for pid, url in (
        db.query(PropertyMedia.public_id, PropertyMedia.url)
        .filter(PropertyMedia.property_listing_id.in_(listing_ids))
        .all()
    ):
        sid = _extract_storage_id(pid, url)
        if sid and sid not in candidates:
            candidates[sid] = (pid, url)
    for (url,) in (
        db.query(PropertyDocument.url)
        .filter(PropertyDocument.property_listing_id.in_(listing_ids))
        .all()
    ):
        sid = _extract_storage_id(None, url)
        if sid and sid not in candidates:
            candidates[sid] = (None, url)

    exclusive: list[str] = []
    for sid, (orig_pid, orig_url) in candidates.items():
        if orig_pid:
            other_media_pid = (
                db.query(PropertyMedia.id)
                .filter(
                    PropertyMedia.public_id == orig_pid,
                    ~PropertyMedia.property_listing_id.in_(listing_ids),
                )
                .first()
            )
            if other_media_pid is not None:
                continue
        if orig_url:
            other_media_url = (
                db.query(PropertyMedia.id)
                .filter(
                    PropertyMedia.url == orig_url,
                    ~PropertyMedia.property_listing_id.in_(listing_ids),
                )
                .first()
            )
            if other_media_url is not None:
                continue
            other_doc_url = (
                db.query(PropertyDocument.id)
                .filter(
                    PropertyDocument.url == orig_url,
                    ~PropertyDocument.property_listing_id.in_(listing_ids),
                )
                .first()
            )
            if other_doc_url is not None:
                continue
        exclusive.append(sid)
    return exclusive


def process_pending_media_cleanups(db: Session | None = None, *, batch_size: int = 25) -> dict:
    """Process due remote/local property media deletions with retry backoff."""
    own_session = db is None
    session = SessionLocal() if own_session else db
    counts = {"processed": 0, "completed": 0, "retried": 0, "failed": 0}
    try:
        now = _now()
        due_rows = (
            session.query(MediaCleanupTask)
            .filter(
                MediaCleanupTask.status == "PENDING",
                MediaCleanupTask.next_attempt_at <= now,
            )
            .order_by(MediaCleanupTask.id.asc())
            .limit(max(1, int(batch_size)))
            .with_for_update(skip_locked=True)
            .all()
        )
        if not due_rows:
            return counts
        for row in due_rows:
            row.status = "PROCESSING"
            row.updated_at = now
        session.flush()

        for row in due_rows:
            counts["processed"] += 1
            ok, err = storage_svc.try_delete_photo(row.public_id)
            done_now = _now()
            if ok:
                row.status = "COMPLETED"
                row.completed_at = done_now
                row.last_error = None
                row.updated_at = done_now
                counts["completed"] += 1
            else:
                row.attempts = int(row.attempts or 0) + 1
                row.last_error = (err or "cleanup_failed")[:255]
                row.updated_at = done_now
                if err == "invalid_local_path" or row.attempts >= MEDIA_CLEANUP_MAX_ATTEMPTS:
                    row.status = "FAILED"
                    counts["failed"] += 1
                else:
                    delay = MEDIA_CLEANUP_BACKOFF_SECONDS[
                        min(row.attempts - 1, len(MEDIA_CLEANUP_BACKOFF_SECONDS) - 1)
                    ]
                    row.status = "PENDING"
                    row.next_attempt_at = done_now + timedelta(seconds=delay)
                    counts["retried"] += 1
        session.commit()
        return counts
    except Exception:
        session.rollback()
        raise
    finally:
        if own_session:
            session.close()


def execute_user_deletion_and_anonymization(db: Session, user: User, now: datetime) -> None:
    """Anonymize/delete personal data for *user* while preserving legal financial records.

    Idempotent: if *user.deleted_at* is already set, returns cleanly after ensuring
    session tokens and personal auth identities remain cleared.
    """
    uid = int(user.id)

    # Capture verified email addresses owned by *uid* BEFORE clearing identities
    # so orphaned pre-signup LOGIN / VERIFY OTP rows for the same verified email
    # can also be removed cleanly without touching any other user's OTP rows.
    verified_emails: set[str] = set()
    ue_row = db.get(UserEmail, uid)
    if ue_row is not None and ue_row.verified_at is not None and ue_row.email:
        try:
            verified_emails.add(email_svc.normalize_email(ue_row.email))
        except ValueError:
            pass
    for ident_row in (
        db.query(AuthIdentity)
        .filter(AuthIdentity.user_id == uid, AuthIdentity.provider == "email")
        .all()
    ):
        if ident_row.provider_identifier:
            try:
                verified_emails.add(email_svc.normalize_email(ident_row.provider_identifier))
            except ValueError:
                pass

    # 1. Immediately revoke and purge refresh tokens & sessions.
    revoke_user_refresh_tokens(db, uid)
    db.query(RefreshToken).filter(RefreshToken.user_id == uid).delete(synchronize_session=False)

    # 2. Remove all login identities (phone, email, google) and email contact/OTP rows.
    db.query(AuthIdentity).filter(AuthIdentity.user_id == uid).delete(synchronize_session=False)
    db.query(UserEmail).filter(UserEmail.user_id == uid).delete(synchronize_session=False)
    db.query(EmailVerificationCode).filter(EmailVerificationCode.user_id == uid).delete(synchronize_session=False)
    if verified_emails:
        db.query(EmailVerificationCode).filter(
            EmailVerificationCode.user_id.is_(None),
            EmailVerificationCode.email.in_(sorted(verified_emails)),
            EmailVerificationCode.purpose.in_(("LOGIN", "REG", "VERIFY", "EMAIL_CHANGE", DELETE_ACCOUNT_PURPOSE)),
        ).delete(synchronize_session=False)

    # Scrub email addresses and encrypted OTP payloads from outbox / delivery history
    # while keeping delivery audit counters structurally valid.
    db.execute(
        update(EmailOutbox)
        .where(EmailOutbox.user_id == uid)
        .values(to_email=REDACTED_EMAIL, payload=None)
    )
    db.execute(
        update(EmailOutbox)
        .where(EmailOutbox.user_id == uid, EmailOutbox.status.in_(("PENDING", "PROCESSING")))
        .values(status="FAILED", last_error="account_deleted", failed_at=now)
    )
    db.execute(
        update(InvoiceDelivery)
        .where(InvoiceDelivery.user_id == uid)
        .values(recipient_email=REDACTED_EMAIL)
    )
    db.query(AdminNotificationDelivery).filter(AdminNotificationDelivery.user_id == uid).delete(
        synchronize_session=False
    )

    # 3. Remove push tokens, pending push deliveries, preferences, and in-app notifications.
    outbox_ids = [r[0] for r in db.query(PushOutbox.id).filter(PushOutbox.user_id == uid).all()]
    device_ids = [r[0] for r in db.query(PushDevice.id).filter(PushDevice.user_id == uid).all()]
    if outbox_ids or device_ids:
        clauses = []
        if outbox_ids:
            clauses.append(PushDelivery.outbox_id.in_(outbox_ids))
        if device_ids:
            clauses.append(PushDelivery.device_id.in_(device_ids))
        db.query(PushDelivery).filter(or_(*clauses)).delete(synchronize_session=False)
    db.query(PushOutbox).filter(PushOutbox.user_id == uid).delete(synchronize_session=False)
    db.query(PushDevice).filter(PushDevice.user_id == uid).delete(synchronize_session=False)
    db.query(PushPreference).filter(PushPreference.user_id == uid).delete(synchronize_session=False)
    db.query(Notification).filter(Notification.user_id == uid).delete(synchronize_session=False)

    # 4. Remove saved properties, viewed history, drafts, chat read-states, and roles.
    db.query(SavedProperty).filter(SavedProperty.buyer_user_id == uid).delete(synchronize_session=False)
    db.query(ViewedProperty).filter(ViewedProperty.buyer_user_id == uid).delete(synchronize_session=False)
    db.query(ListingDraft).filter(ListingDraft.user_id == uid).delete(synchronize_session=False)
    db.query(ConversationReadState).filter(ConversationReadState.user_id == uid).delete(synchronize_session=False)
    db.query(UserCurrentRole).filter(UserCurrentRole.user_id == uid).delete(synchronize_session=False)
    db.query(UserRole).filter(UserRole.user_id == uid).delete(synchronize_session=False)
    db.query(RoleHistory).filter(RoleHistory.user_id == uid).delete(synchronize_session=False)

    # 5. Unpublish/close owned property listings, delete media/docs, queue remote cleanup, and scrub exact PII location fields.
    listing_ids = [r[0] for r in db.query(PropertyListing.id).filter(PropertyListing.user_id == uid).all()]
    if listing_ids:
        exclusive_media_ids = _collect_exclusive_media_public_ids(db, listing_ids)
        for pid in exclusive_media_ids:
            db.add(
                MediaCleanupTask(
                    public_id=pid,
                    status="PENDING",
                    attempts=0,
                    next_attempt_at=now,
                    created_at=now,
                    updated_at=now,
                )
            )
        db.query(PropertyMedia).filter(PropertyMedia.property_listing_id.in_(listing_ids)).delete(
            synchronize_session=False
        )
        db.query(PropertyDocument).filter(PropertyDocument.property_listing_id.in_(listing_ids)).delete(
            synchronize_session=False
        )
        db.query(ActiveEnquiry).filter(ActiveEnquiry.property_listing_id.in_(listing_ids)).delete(
            synchronize_session=False
        )
        db.execute(
            update(PropertyListing)
            .where(PropertyListing.id.in_(listing_ids))
            .values(
                listing_status="CLOSED",
                closed_reason="Account deleted",
                deleted_at=now,
                contact_phone=None,
                contact_email=None,
            )
        )
    db.execute(
        update(PhysicalProperty)
        .where(PhysicalProperty.user_id == uid)
        .values(
            address_line=None,
            house_no=None,
            formatted_address=None,
            landmark=None,
            society_name=None,
            latitude=None,
            longitude=None,
            google_place_id=None,
        )
    )

    # 6. Close open enquiries & visits cleanly so counterparty threads remain intact & non-leaking.
    db.query(ActiveEnquiry).filter(ActiveEnquiry.buyer_user_id == uid).delete(synchronize_session=False)
    db.query(LeadNote).filter(LeadNote.owner_user_id == uid).delete(synchronize_session=False)
    db.execute(
        update(Enquiry)
        .where(
            or_(Enquiry.buyer_user_id == uid, Enquiry.owner_user_id == uid),
            Enquiry.status.in_(("NEW", "CONTACTED")),
        )
        .values(status="CLOSED", closing_reason="Account deleted")
    )
    db.execute(
        update(PropertyVisit)
        .where(
            or_(PropertyVisit.buyer_user_id == uid, PropertyVisit.owner_user_id == uid),
            PropertyVisit.status.in_(("PENDING", "REQUESTED", "PROPOSED", "CONFIRMED", "RESCHEDULED")),
        )
        .values(status="CANCELLED", note=None)
    )

    # 7. Clear non-financial credit unlocks while keeping PURCHASE credit ledger entries intact.
    db.execute(
        update(ContactCreditAccount)
        .where(ContactCreditAccount.user_id == uid)
        .values(credit_balance=0, updated_at=now)
    )
    db.query(PropertyContactUnlock).filter(PropertyContactUnlock.user_id == uid).delete(synchronize_session=False)
    db.query(ContactRevealAudit).filter(ContactRevealAudit.user_id == uid).delete(synchronize_session=False)

    # 8. Cancel active subscriptions & revoke active Dealer PIN/area entitlements,
    #    preserving Payment / PaymentRefund / Invoice / Subscription rows for tax/accounting compliance.
    sub_ids = [r[0] for r in db.query(Subscription.id).filter(Subscription.user_id == uid).all()]
    db.execute(
        update(Subscription)
        .where(Subscription.user_id == uid, Subscription.status == "ACTIVE")
        .values(status="CANCELLED", suspended_at=now, ended_reason="Account deleted", updated_at=now)
    )
    if sub_ids:
        db.execute(
            update(Entitlement)
            .where(
                Entitlement.subscription_id.in_(sub_ids),
                or_(Entitlement.expires_at.is_(None), Entitlement.expires_at > now),
            )
            .values(expires_at=now)
        )
    db.execute(
        update(DealerPinSubscription)
        .where(DealerPinSubscription.user_id == uid, DealerPinSubscription.revoked_at.is_(None))
        .values(revoked_at=now)
    )
    db.execute(
        update(DealerAreaSubscription)
        .where(DealerAreaSubscription.user_id == uid, DealerAreaSubscription.revoked_at.is_(None))
        .values(revoked_at=now)
    )
    db.execute(
        update(DealerFreePinGrant)
        .where(DealerFreePinGrant.user_id == uid, DealerFreePinGrant.revoked_at.is_(None))
        .values(revoked_at=now)
    )
    db.query(BrokerPostcodeAccessCurrent).filter(
        BrokerPostcodeAccessCurrent.broker_user_id == uid
    ).delete(synchronize_session=False)
    db.execute(
        update(BrokerPostcodeAccessHistory)
        .where(
            BrokerPostcodeAccessHistory.broker_user_id == uid,
            BrokerPostcodeAccessHistory.status == "ACTIVE",
        )
        .values(status="REVOKED", revoked_at=now, reason="Account deleted")
    )

    # 9. Irreversibly anonymize the user profile row while retaining the surrogate ID for FKs.
    user.display_name = DELETED_USER_DISPLAY_NAME
    user.email = None
    user.avatar_url = None
    user.status = "closed"
    user.poster_type = None
    user.owner_payment_prompt_seen_at = None
    user.dealer_payment_prompt_seen_at = None
    if user.deleted_at is None:
        user.deleted_at = now
    db.flush()


def _verify_otp_and_execute(
    db: Session,
    *,
    norm_email: str,
    code: str,
    confirmation_text: str,
    source: str,
    scoped_user_id: int | None = None,
    request_ref: str | None = None,
    request: Request | None = None,
) -> dict:
    _enforce_ip_limit(db, request, "ver", email_otp_verify_per_ip_limit_hour())

    if (confirmation_text or "").strip().upper() != CONFIRMATION_WORD:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=CONFIRMATION_REQUIRED_DETAIL,
        )

    candidate = (code or "").strip()
    if not (candidate.isdigit() and len(candidate) == 6):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=INVALID_OR_EXPIRED_CODE)

    now = _now()
    query = db.query(EmailVerificationCode).filter(
        EmailVerificationCode.purpose == DELETE_ACCOUNT_PURPOSE,
        EmailVerificationCode.email == norm_email,
        EmailVerificationCode.used_at.is_(None),
    )
    if scoped_user_id is not None:
        query = query.filter(EmailVerificationCode.user_id == int(scoped_user_id))
    record = query.order_by(EmailVerificationCode.id.desc()).with_for_update().first()

    if (
        record is None
        or record.user_id is None
        or record.expires_at <= now
        or int(record.attempts or 0) >= OTP_MAX_ATTEMPTS
    ):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=INVALID_OR_EXPIRED_CODE)

    expected = _deletion_code_hash(int(record.user_id), norm_email, candidate)
    if not hmac.compare_digest(record.code_hash, expected):
        record.attempts = int(record.attempts or 0) + 1
        if record.attempts >= OTP_MAX_ATTEMPTS:
            record.used_at = now
        db.commit()
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=INVALID_OR_EXPIRED_CODE)

    target_user_id = int(record.user_id)
    user = db.query(User).filter(User.id == target_user_id).with_for_update().first()
    if user is None or users_roles.is_admin(db, target_user_id):
        record.used_at = now
        db.commit()
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=INVALID_OR_EXPIRED_CODE)

    # Consume this challenge and invalidate any remaining open challenges for the target.
    record.used_at = now
    _invalidate_deletion_codes(db, user_id=target_user_id, norm_email=norm_email, now=now)
    db.flush()

    t_hash = _target_hash("EMAIL_OTP", norm_email)
    req_row = None
    if request_ref:
        req_row = (
            db.query(AccountDeletionRequest)
            .filter(
                AccountDeletionRequest.request_ref == request_ref.strip(),
                AccountDeletionRequest.target_hash == t_hash,
            )
            .with_for_update()
            .first()
        )
    if req_row is None:
        req_row = (
            db.query(AccountDeletionRequest)
            .filter(
                AccountDeletionRequest.user_id == target_user_id,
                AccountDeletionRequest.status == "PENDING_VERIFICATION",
            )
            .order_by(AccountDeletionRequest.id.desc())
            .with_for_update()
            .first()
        )
    if req_row is None:
        req_row = AccountDeletionRequest(
            request_ref=_new_request_ref(now),
            user_id=target_user_id,
            source=source,
            channel="EMAIL_OTP",
            target_hash=t_hash,
            status="PROCESSING",
            confirmed_at=now,
            created_at=now,
            updated_at=now,
        )
        db.add(req_row)
    else:
        req_row.user_id = target_user_id
        req_row.status = "PROCESSING"
        req_row.confirmed_at = now
        req_row.failure_reason = None
        req_row.updated_at = now
    db.commit()

    # Execute deletion inside a savepoint so partial deletion is impossible; on error
    # the savepoint rolls back automatically and the request lifecycle moves to FAILED.
    try:
        with db.begin_nested():
            user = db.query(User).filter(User.id == target_user_id).with_for_update().one()
            prev_status = str(user.status)
            execute_user_deletion_and_anonymization(db, user, now)
            # Also delete the just-used DELETE_ACCOUNT EmailVerificationCode rows for zero PII retention.
            db.query(EmailVerificationCode).filter(
                EmailVerificationCode.email == norm_email,
                EmailVerificationCode.purpose == DELETE_ACCOUNT_PURPOSE,
            ).delete(synchronize_session=False)
            db.add(
                AuditLog(
                    user_id=target_user_id,
                    action="ACCOUNT_DELETED",
                    entity=f"user:{target_user_id}",
                    before_json={"status": prev_status},
                    after_json={
                        "status": "closed",
                        "deleted": True,
                        "request_ref": req_row.request_ref,
                        "source": req_row.source,
                    },
                    ip_address=request.client.host if request and request.client else None,
                    created_at=now,
                )
            )
    except Exception as exc:
        err_kind = exc.__class__.__name__[:120]
        log.error("Account deletion failed ref=%s err=%s", req_row.request_ref, err_kind)
        req_failed = db.get(AccountDeletionRequest, int(req_row.id))
        if req_failed is not None:
            req_failed.status = "FAILED"
            req_failed.failure_reason = f"DELETION_FAILED:{err_kind}"[:255]
            req_failed.updated_at = _now()
            db.commit()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Could not complete account deletion right now. Please try again or contact support.",
        )

    req_done = db.get(AccountDeletionRequest, int(req_row.id))
    if req_done is not None:
        req_done.status = "COMPLETED"
        req_done.completed_at = now
        req_done.failure_reason = None
        req_done.updated_at = now
    db.commit()

    # Run remote/local media cleanup after the deletion transaction has committed.
    # Transient failures leave PENDING MediaCleanupTask rows for automatic retries.
    try:
        cleanup_res = process_pending_media_cleanups(db, batch_size=50)
        if cleanup_res.get("retried"):
            worker_mod.wake_media_cleanup_worker()
    except Exception as exc:
        log.warning("Post-deletion media cleanup deferred err=%s", type(exc).__name__)
        worker_mod.wake_media_cleanup_worker()

    log.info("Account deletion completed ref=%s source=%s", req_row.request_ref, req_row.source)
    return {
        "request_ref": req_row.request_ref,
        "status": "COMPLETED",
        "completed_at": _utc_out(now),
        "message": (
            "Your Restamp account has been permanently deleted and your personal details "
            "have been erased or anonymized."
        ),
    }


def confirm_authenticated_deletion(
    db: Session,
    user: User,
    *,
    code: str,
    confirmation_text: str,
    request_ref: str | None = None,
    request: Request | None = None,
) -> dict:
    if users_roles.is_admin(db, int(user.id)):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin accounts cannot be deleted via customer self-service.",
        )
    norm_email = _resolve_user_email_for_deletion(db, user)
    if not norm_email:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=INVALID_OR_EXPIRED_CODE)
    return _verify_otp_and_execute(
        db,
        norm_email=norm_email,
        code=code,
        confirmation_text=confirmation_text,
        source="IN_APP",
        scoped_user_id=int(user.id),
        request_ref=request_ref,
        request=request,
    )


def confirm_external_deletion(
    db: Session,
    *,
    channel: str,
    identifier: str,
    code: str,
    confirmation_text: str,
    request_ref: str | None = None,
    request: Request | None = None,
) -> dict:
    if channel != "EMAIL":
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=PHONE_UNAVAILABLE_503)
    try:
        norm_email = email_svc.normalize_email(identifier)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Enter a valid email address.",
        )
    return _verify_otp_and_execute(
        db,
        norm_email=norm_email,
        code=code,
        confirmation_text=confirmation_text,
        source="WEBSITE",
        scoped_user_id=None,
        request_ref=request_ref,
        request=request,
    )


def get_deletion_request_status(
    db: Session,
    *,
    request_ref: str,
    request: Request | None = None,
) -> dict:
    _enforce_ip_limit(db, request, "status", email_otp_verify_per_ip_limit_hour())
    cleaned = (request_ref or "").strip().upper()
    row = (
        db.query(AccountDeletionRequest)
        .filter(AccountDeletionRequest.request_ref == cleaned)
        .first()
    )
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Deletion request not found")
    return {
        "request_ref": row.request_ref,
        "status": row.status,
        "source": row.source,
        "created_at": _utc_out(row.created_at),
        "completed_at": _utc_out(row.completed_at) if row.completed_at else None,
    }
