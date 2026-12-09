"""Real SMTP OTP email change workflow for authenticated accounts.

Security invariants:
- Never modifies `users.email`, `user_emails`, or `auth_identities` before OTP
  verification succeeds.
- Stores ONLY a keyed HMAC-SHA256 digest bound to `(user_id, new_email, code)`
  with purpose `"EMAIL_CHANGE"` (distinct HMAC domain separation from `"LOGIN"`
  and `"VERIFY"` so OTPs can never be interchanged across flows).
- Never exposes OTP codes in API responses or logs (even in development).
- Fails closed (503) when email delivery is unavailable.
- Atomically replaces the caller's `"email"` `AuthIdentity`, updates
  `users.email`, and upserts `user_emails` as verified inside one transaction,
  leaving `"phone"` and other identities untouched.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException, Request, status
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import worker as worker_mod
from ..config import (
    email_otp_per_email_limit_hour,
    email_otp_per_ip_limit_hour,
    email_otp_verify_per_ip_limit_hour,
)
from ..models import AdminCredential, AuthIdentity, EmailVerificationCode, User, UserEmail
from . import email as email_svc
from . import rate_limit as rl_svc

log = logging.getLogger("restamp.email_change")

EMAIL_CHANGE_PURPOSE = "EMAIL_CHANGE"
EMAIL_CHANGE_TTL_SECONDS = 600  # 10 minutes
EMAIL_CHANGE_MAX_ATTEMPTS = 5
EMAIL_CHANGE_RESEND_COOLDOWN_SECONDS = 60

UNAVAILABLE_503 = "Email verification service is currently unavailable. Please try again later."
INVALID_OR_EXPIRED_CODE = "Invalid or expired verification code."
EMAIL_ALREADY_REGISTERED = "This email address is already registered with another account."
SAME_AS_CURRENT_EMAIL = "New email address must be different from your current email address."


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def _change_code_hash(user_id: int, new_email: str, code: str) -> str:
    msg = f"change:{int(user_id)}:{new_email}:{code}".encode("utf-8")
    return hmac.new(email_svc._secret(b"restamp-email-change-hash"), msg, hashlib.sha256).hexdigest()


def _invalidate_change_codes(db: Session, user_id: int, now: datetime) -> None:
    db.execute(
        update(EmailVerificationCode)
        .where(
            EmailVerificationCode.user_id == int(user_id),
            EmailVerificationCode.purpose == EMAIL_CHANGE_PURPOSE,
            EmailVerificationCode.used_at.is_(None),
        )
        .values(used_at=now)
    )


def _invalidate_legacy_verify_codes(db: Session, user_id: int, now: datetime) -> None:
    db.execute(
        update(EmailVerificationCode)
        .where(
            EmailVerificationCode.user_id == int(user_id),
            EmailVerificationCode.purpose == "VERIFY",
            EmailVerificationCode.used_at.is_(None),
        )
        .values(used_at=now)
    )


def _enforce_ip_limit(db: Session, request: Request | None, scope: str, limit: int) -> None:
    ip_id = rl_svc.ip_bucket_id(request) if request is not None else "no-request"
    rl_svc.check_and_hit(
        db,
        f"emailchange:{scope}:ip:{ip_id}",
        (rl_svc.Limit("ip:1h", limit, 3600),),
    )


def _email_in_use_by_other(db: Session, norm_email: str, user_id: int) -> bool:
    uid = int(user_id)
    if (
        db.query(AuthIdentity.id)
        .filter(
            AuthIdentity.provider == "email",
            AuthIdentity.provider_identifier == norm_email,
            AuthIdentity.user_id != uid,
        )
        .first()
        is not None
    ):
        return True
    if (
        db.query(AdminCredential.user_id)
        .filter(
            AdminCredential.username == norm_email,
            AdminCredential.user_id != uid,
        )
        .first()
        is not None
    ):
        return True
    if (
        db.query(UserEmail.user_id)
        .filter(
            UserEmail.email == norm_email,
            UserEmail.verified_at.is_not(None),
            UserEmail.user_id != uid,
        )
        .first()
        is not None
    ):
        return True
    return False


def _is_current_verified_email(db: Session, user: User, norm_email: str) -> bool:
    uid = int(user.id)
    ident = (
        db.query(AuthIdentity.provider_identifier)
        .filter(AuthIdentity.user_id == uid, AuthIdentity.provider == "email")
        .first()
    )
    if ident and (ident[0] or "").strip().lower() == norm_email:
        return True
    row = db.get(UserEmail, uid)
    if row is not None and row.verified_at is not None and (row.email or "").strip().lower() == norm_email:
        return True
    return False


def request_email_change(
    db: Session,
    user_id: int,
    raw_new_email: str,
    request: Request | None = None,
) -> dict:
    """Validate new email, enforce conflict/cooldown/rate limits, and queue SMTP OTP."""
    try:
        norm_email = email_svc.normalize_email(raw_new_email)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Invalid email address",
        )

    user = db.query(User).filter(User.id == int(user_id)).with_for_update().first()
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    if user.status != "active":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Account disabled")

    if _is_current_verified_email(db, user, norm_email):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": "SAME_AS_CURRENT_EMAIL", "message": SAME_AS_CURRENT_EMAIL},
        )

    if not email_svc.delivery_available():
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=UNAVAILABLE_503)

    if _email_in_use_by_other(db, norm_email, int(user.id)):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "EMAIL_ALREADY_REGISTERED", "message": EMAIL_ALREADY_REGISTERED},
        )

    _enforce_ip_limit(db, request, "req", email_otp_per_ip_limit_hour())

    now = _now()
    per_user_limit = email_otp_per_email_limit_hour()
    recent = (
        db.query(EmailVerificationCode.created_at)
        .filter(
            EmailVerificationCode.user_id == int(user.id),
            EmailVerificationCode.purpose == EMAIL_CHANGE_PURPOSE,
            EmailVerificationCode.created_at >= now - timedelta(hours=1),
        )
        .order_by(EmailVerificationCode.created_at.desc())
        .all()
    )
    if recent:
        elapsed = (now - recent[0][0]).total_seconds()
        if elapsed < EMAIL_CHANGE_RESEND_COOLDOWN_SECONDS:
            wait = max(1, int(EMAIL_CHANGE_RESEND_COOLDOWN_SECONDS - elapsed))
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Please wait before requesting another verification code.",
                headers={"Retry-After": str(wait)},
            )
    if len(recent) >= per_user_limit:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many email change requests. Please try again later.",
            headers={"Retry-After": "3600"},
        )

    _invalidate_change_codes(db, int(user.id), now)
    code = f"{secrets.randbelow(1_000_000):06d}"
    record = EmailVerificationCode(
        user_id=int(user.id),
        purpose=EMAIL_CHANGE_PURPOSE,
        email=norm_email,
        code_hash=_change_code_hash(int(user.id), norm_email, code),
        attempts=0,
        expires_at=now + timedelta(seconds=EMAIL_CHANGE_TTL_SECONDS),
        created_at=now,
    )
    db.add(record)
    db.flush()

    queued = email_svc._enqueue(
        db,
        user_id=int(user.id),
        category="VERIFICATION",
        template="EMAIL_CHANGE_OTP",
        to_email=norm_email,
        payload={
            "code_enc": email_svc._fernet().encrypt(code.encode("ascii")).decode("ascii"),
            "code_id": int(record.id),
        },
        dedupe_key=f"email-change:{int(record.id)}",
        notification_id=None,
    )
    if not queued:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=UNAVAILABLE_503)

    db.commit()
    worker_mod.wake_email_worker()
    log.info("Issued Email Change OTP challenge for user_id=%s (code omitted)", int(user.id))
    return {
        "message": "We've sent a verification code to your new email address.",
        "new_email": norm_email,
        "expires_in_seconds": EMAIL_CHANGE_TTL_SECONDS,
        "resend_cooldown_seconds": EMAIL_CHANGE_RESEND_COOLDOWN_SECONDS,
    }


def verify_email_change(
    db: Session,
    user_id: int,
    raw_new_email: str,
    code: str,
    request: Request | None = None,
) -> dict:
    """Verify emailed 6-digit OTP and atomically commit the verified new email."""
    try:
        norm_email = email_svc.normalize_email(raw_new_email)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Invalid email address",
        )

    _enforce_ip_limit(db, request, "ver", email_otp_verify_per_ip_limit_hour())

    user = db.query(User).filter(User.id == int(user_id)).with_for_update().first()
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    if user.status != "active":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Account disabled")

    candidate = (code or "").strip()
    if not (candidate.isdigit() and len(candidate) == 6):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": "INVALID_OR_EXPIRED_CODE", "message": INVALID_OR_EXPIRED_CODE},
        )

    now = _now()
    record = (
        db.query(EmailVerificationCode)
        .filter(
            EmailVerificationCode.user_id == int(user.id),
            EmailVerificationCode.purpose == EMAIL_CHANGE_PURPOSE,
            EmailVerificationCode.email == norm_email,
            EmailVerificationCode.used_at.is_(None),
        )
        .order_by(EmailVerificationCode.id.desc())
        .with_for_update()
        .first()
    )
    if record is None or record.expires_at <= now or int(record.attempts or 0) >= EMAIL_CHANGE_MAX_ATTEMPTS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": "INVALID_OR_EXPIRED_CODE", "message": INVALID_OR_EXPIRED_CODE},
        )

    expected = _change_code_hash(int(user.id), norm_email, candidate)
    if not hmac.compare_digest(record.code_hash, expected):
        record.attempts = int(record.attempts or 0) + 1
        if record.attempts >= EMAIL_CHANGE_MAX_ATTEMPTS:
            record.used_at = now
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": "INVALID_OR_EXPIRED_CODE", "message": INVALID_OR_EXPIRED_CODE},
        )

    if _email_in_use_by_other(db, norm_email, int(user.id)):
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "EMAIL_ALREADY_REGISTERED", "message": EMAIL_ALREADY_REGISTERED},
        )

    record.used_at = now
    _invalidate_change_codes(db, int(user.id), now)
    _invalidate_legacy_verify_codes(db, int(user.id), now)

    ident = (
        db.query(AuthIdentity)
        .filter(AuthIdentity.user_id == int(user.id), AuthIdentity.provider == "email")
        .with_for_update()
        .first()
    )
    sp = db.begin_nested()
    try:
        if ident is not None:
            ident.provider_identifier = norm_email
            ident.verified_at = now
            ident.verified_by = "email_otp"
        else:
            db.add(
                AuthIdentity(
                    user_id=int(user.id),
                    provider="email",
                    provider_identifier=norm_email,
                    verified_at=now,
                    verified_by="email_otp",
                )
            )
        db.flush()
    except IntegrityError:
        sp.rollback()
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "EMAIL_ALREADY_REGISTERED", "message": EMAIL_ALREADY_REGISTERED},
        )
    sp.commit()

    user.email = norm_email
    row = email_svc._row(db, int(user.id), lock=True)
    if row is None:
        row = UserEmail(
            user_id=int(user.id),
            email=norm_email,
            verified_at=now,
            created_at=now,
            updated_at=now,
        )
        db.add(row)
    else:
        row.email = norm_email
        row.verified_at = now
        row.updated_at = now
    db.flush()
    db.commit()

    status_out = email_svc.get_status(db, int(user.id))
    return {
        "message": "Your email address has been updated successfully.",
        **status_out,
    }
