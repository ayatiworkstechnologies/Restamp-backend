"""Real Email OTP authentication (sign-in via company SMTP / email outbox).

Completely distinct from phone OTP (`app/services/otp.py`) and Demo OTP
(`app/services/demo_otp.py`):
- Uses cryptographically secure 6-digit random codes (`secrets.randbelow`).
- Stores ONLY a keyed HMAC-SHA256 digest (`code_hash`) in
  ``email_verification_codes`` (`purpose="LOGIN"`).
- Queues and delivers messages via ``EmailOutbox`` (`EMAIL_LOGIN_OTP`) and
  ``SmtpProvider`` (waking the outbox worker immediately on commit).
- Enforces TTL expiry, maximum wrong attempts, resend cooldown, per-email
  hourly cap, and per-IP rate limits.
- Invalidates all prior unused login OTPs for that email whenever a new code
  is successfully issued.
- Prevents email enumeration (constant generic request response) and account
  takeover (only verified ``auth_identities(provider='email')`` resolves an
  existing account; admin accounts cannot sign in via customer email OTP;
  phone-less email users must supply an unowned phone number during onboarding).
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException, Request, status
from sqlalchemy import update
from sqlalchemy.orm import Session

from .. import worker as worker_mod
from ..config import (
    email_otp_per_email_limit_hour,
    email_otp_per_ip_limit_hour,
    email_otp_verify_per_ip_limit_hour,
)
from ..models import AdminCredential, EmailVerificationCode, User, UserEmail
from . import capabilities, users_roles
from . import email as email_svc
from . import rate_limit as rl_svc

log = logging.getLogger("restamp.email_otp")

EMAIL_OTP_TTL_SECONDS = 600  # 10 minutes
EMAIL_OTP_MAX_ATTEMPTS = 5
EMAIL_OTP_RESEND_COOLDOWN_SECONDS = 60
EMAIL_OTP_REQ_PER_EMAIL_HOUR = 5
EMAIL_OTP_REQ_PER_IP_HOUR = 20
EMAIL_OTP_DEV_REQ_PER_EMAIL_HOUR = 50
EMAIL_OTP_DEV_REQ_PER_IP_HOUR = 50
EMAIL_OTP_VERIFY_PER_IP_HOUR = 30

UNAVAILABLE_503 = "Email sign-in is not available right now. Please try again later."
INVALID_CODE = "Invalid or expired code"


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def _login_code_hash(norm_email: str, code: str) -> str:
    msg = f"login:{norm_email}:{code}".encode("utf-8")
    return hmac.new(email_svc._secret(b"restamp-email-login-hash"), msg, hashlib.sha256).hexdigest()


def _invalidate_login_codes(db: Session, norm_email: str, now: datetime) -> None:
    db.execute(
        update(EmailVerificationCode)
        .where(
            EmailVerificationCode.email == norm_email,
            EmailVerificationCode.purpose == "LOGIN",
            EmailVerificationCode.used_at.is_(None),
        )
        .values(used_at=now)
    )


def _enforce_ip_limit(db: Session, request: Request | None, scope: str, limit: int) -> None:
    ip_id = rl_svc.ip_bucket_id(request) if request is not None else "no-request"
    rl_svc.check_and_hit(
        db,
        f"emailotp:{scope}:ip:{ip_id}",
        (rl_svc.Limit("ip:1h", limit, 3600),),
    )


def request_email_otp(db: Session, raw_email: str, request: Request | None = None) -> dict:
    """Validate/normalize email, rate-limit, issue hashed 6-digit OTP, and queue outbox."""
    try:
        norm_email = email_svc.normalize_email(raw_email)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Invalid email address",
        )

    if not email_svc.delivery_available():
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=UNAVAILABLE_503)

    _enforce_ip_limit(db, request, "req", email_otp_per_ip_limit_hour())

    now = _now()
    per_email_limit = email_otp_per_email_limit_hour()
    recent = (
        db.query(EmailVerificationCode.created_at)
        .filter(
            EmailVerificationCode.email == norm_email,
            EmailVerificationCode.purpose == "LOGIN",
            EmailVerificationCode.created_at >= now - timedelta(hours=1),
        )
        .order_by(EmailVerificationCode.created_at.desc())
        .all()
    )
    if recent:
        elapsed = (now - recent[0][0]).total_seconds()
        if elapsed < EMAIL_OTP_RESEND_COOLDOWN_SECONDS:
            wait = max(1, int(EMAIL_OTP_RESEND_COOLDOWN_SECONDS - elapsed))
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Please wait before requesting another verification code.",
                headers={"Retry-After": str(wait)},
            )
    if len(recent) >= per_email_limit:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many OTP requests. Please try again later.",
            headers={"Retry-After": "3600"},
        )

    existing_user = users_roles.find_user_by_identity(db, "email", norm_email)
    existing_uid = int(existing_user.id) if existing_user is not None else None

    _invalidate_login_codes(db, norm_email, now)
    code = f"{secrets.randbelow(1_000_000):06d}"
    record = EmailVerificationCode(
        user_id=existing_uid,
        purpose="LOGIN",
        email=norm_email,
        code_hash=_login_code_hash(norm_email, code),
        attempts=0,
        expires_at=now + timedelta(seconds=EMAIL_OTP_TTL_SECONDS),
        created_at=now,
    )
    db.add(record)
    db.flush()

    queued = email_svc._enqueue(
        db,
        user_id=existing_uid,
        category="VERIFICATION",
        template="EMAIL_LOGIN_OTP",
        to_email=norm_email,
        payload={
            "code_enc": email_svc._fernet().encrypt(code.encode("ascii")).decode("ascii"),
            "code_id": int(record.id),
        },
        dedupe_key=f"email-login:{int(record.id)}",
        notification_id=None,
    )
    if not queued:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=UNAVAILABLE_503)

    db.commit()
    worker_mod.wake_email_worker()
    log.info("Issued Email Login OTP challenge (code omitted)")
    return {
        "message": "If the email is valid, an OTP has been sent.",
        "expires_in_seconds": EMAIL_OTP_TTL_SECONDS,
    }


def _ensure_verified_user_email(db: Session, user_id: int, norm_email: str, now: datetime) -> None:
    row = db.get(UserEmail, int(user_id))
    if row is None:
        db.add(
            UserEmail(
                user_id=int(user_id),
                email=norm_email,
                verified_at=now,
                created_at=now,
                updated_at=now,
            )
        )
        db.flush()
    elif row.email == norm_email and row.verified_at is None:
        row.verified_at = now
        row.updated_at = now
        db.flush()


def verify_email_otp(
    db: Session,
    raw_email: str,
    code: str,
    account_type: str | None = None,
    request: Request | None = None,
) -> User:
    """Verify submitted 6-digit Email OTP and return resolved/created User."""
    _enforce_ip_limit(db, request, "ver", email_otp_verify_per_ip_limit_hour())

    try:
        norm_email = email_svc.normalize_email(raw_email)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Invalid email address",
        )

    candidate = (code or "").strip()
    if not (candidate.isdigit() and len(candidate) == 6):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=INVALID_CODE)

    now = _now()
    record = (
        db.query(EmailVerificationCode)
        .filter(
            EmailVerificationCode.email == norm_email,
            EmailVerificationCode.purpose == "LOGIN",
            EmailVerificationCode.used_at.is_(None),
        )
        .order_by(EmailVerificationCode.id.desc())
        .with_for_update()
        .first()
    )
    if record is None or record.expires_at <= now or int(record.attempts or 0) >= EMAIL_OTP_MAX_ATTEMPTS:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=INVALID_CODE)

    expected = _login_code_hash(norm_email, candidate)
    if not hmac.compare_digest(record.code_hash, expected):
        record.attempts = int(record.attempts or 0) + 1
        if record.attempts >= EMAIL_OTP_MAX_ATTEMPTS:
            record.used_at = now
        db.commit()
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=INVALID_CODE)

    record.used_at = now
    db.flush()

    # Admin accounts can never open via customer OTP login.
    admin_cred = db.query(AdminCredential.user_id).filter(AdminCredential.username == norm_email).first()
    if admin_cred is not None:
        db.commit()
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=INVALID_CODE)

    user = users_roles.find_user_by_identity(db, "email", norm_email)
    if user is not None and users_roles.is_admin(db, user.id):
        db.commit()
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=INVALID_CODE)

    if user is None:
        user = users_roles.create_user(
            db,
            display_name="",
            poster_type=capabilities.normalize_account_type(account_type),
        )
        user.email = norm_email
        ident = users_roles.link_identity(db, user.id, "email", norm_email, verified_by="email_otp")
        ident.verified_at = now
        _ensure_verified_user_email(db, user.id, norm_email, now)
    else:
        _ensure_verified_user_email(db, user.id, norm_email, now)
    db.commit()
    return user
