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
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import worker as worker_mod
from ..config import (
    DEALER_UNAVAILABLE_MESSAGE,
    dealer_enabled,
    email_otp_per_email_limit_hour,
    email_otp_per_ip_limit_hour,
    email_otp_verify_per_ip_limit_hour,
)
from ..models import AdminCredential, AuthIdentity, EmailVerificationCode, User, UserEmail
from ..security import create_email_registration_token, decode_email_registration_token
from . import capabilities, users_roles
from . import email as email_svc
from . import rate_limit as rl_svc

log = logging.getLogger("restamp.email_otp")

EMAIL_OTP_TTL_SECONDS = 600  # 10 minutes
EMAIL_REG_TOKEN_TTL_SECONDS = 900  # 15 minutes
EMAIL_OTP_MAX_ATTEMPTS = 5
EMAIL_OTP_RESEND_COOLDOWN_SECONDS = 60
EMAIL_OTP_REQ_PER_EMAIL_HOUR = 5
EMAIL_OTP_REQ_PER_IP_HOUR = 20
EMAIL_OTP_DEV_REQ_PER_EMAIL_HOUR = 50
EMAIL_OTP_DEV_REQ_PER_IP_HOUR = 50
EMAIL_OTP_VERIFY_PER_IP_HOUR = 30

UNAVAILABLE_503 = "Email sign-in is not available right now. Please try again later."
INVALID_CODE = "Invalid or expired code"
REG_INVALID_DETAIL = {
    "code": "REGISTRATION_TOKEN_INVALID",
    "message": "Your verification session is invalid or has already been used. Please verify your email again.",
}
REG_EXPIRED_DETAIL = {
    "code": "REGISTRATION_TOKEN_EXPIRED",
    "message": "Your verification session has expired. Please verify your email again.",
}
EMAIL_ALREADY_REGISTERED_CODE = "EMAIL_ALREADY_REGISTERED"
EMAIL_ALREADY_REGISTERED_MESSAGE = (
    "This email address is already associated with an account. Please log in instead."
)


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


def _reg_token_hash(norm_email: str, jti: str) -> str:
    msg = f"reg:{norm_email}:{jti}".encode("utf-8")
    return hmac.new(email_svc._secret(b"restamp-email-reg-hash"), msg, hashlib.sha256).hexdigest()


def _invalidate_reg_tokens(db: Session, norm_email: str, now: datetime) -> None:
    db.execute(
        update(EmailVerificationCode)
        .where(
            EmailVerificationCode.email == norm_email,
            EmailVerificationCode.purpose == "REG",
            EmailVerificationCode.used_at.is_(None),
        )
        .values(used_at=now)
    )


def verify_email_otp(
    db: Session,
    raw_email: str,
    code: str,
    account_type: str | None = None,
    request: Request | None = None,
) -> tuple[User | None, dict | None]:
    """Verify submitted 6-digit Email OTP.

    - Existing verified email account -> returns `(user, None)` to issue session.
    - Brand-new email -> does NOT create a permanent User row, role, or session!
      Issues a single-use, TTL-bound temporary registration token backed by
      `email_verification_codes(purpose='REG')` and returns `(None, reg_info)`.
    """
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
        requested_poster_type = capabilities.normalize_account_type(account_type)
        if requested_poster_type == "BROKER" and not dealer_enabled():
            db.commit()
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail={
                    "code": "DEALER_UNAVAILABLE",
                    "message": DEALER_UNAVAILABLE_MESSAGE,
                },
            )
        # Defer permanent account creation until POST /auth/email/complete-registration.
        _invalidate_reg_tokens(db, norm_email, now)
        jti = secrets.token_urlsafe(32)
        reg_row = EmailVerificationCode(
            user_id=None,
            purpose="REG",
            email=norm_email,
            code_hash=_reg_token_hash(norm_email, jti),
            attempts=0,
            expires_at=now + timedelta(seconds=EMAIL_REG_TOKEN_TTL_SECONDS),
            created_at=now,
        )
        db.add(reg_row)
        db.flush()
        reg_token, ttl = create_email_registration_token(
            int(reg_row.id), norm_email, jti, ttl_seconds=EMAIL_REG_TOKEN_TTL_SECONDS
        )
        db.commit()
        return None, {
            "registration_token": reg_token,
            "registration_expires_in": ttl,
            "verified_email": norm_email,
        }

    _ensure_verified_user_email(db, user.id, norm_email, now)
    db.commit()
    return user, None


def complete_email_registration(
    db: Session,
    *,
    registration_token: str,
    display_name: str,
    phone: str,
    role: str | None = None,
) -> User:
    """Atomically validate the single-use registration token and create the permanent account.

    No permanent `users`, `auth_identities`, `user_emails`, `role_history`, or
    `refresh_tokens` row is written until ALL validations succeed. Duplicate
    phone conflicts leave the token unconsumed so the user can correct the
    mobile number without re-verifying email OTP.
    """
    payload = decode_email_registration_token(registration_token)
    try:
        reg_id = int(payload["sub"])
        norm_email = email_svc.normalize_email(payload["email"])
    except (TypeError, ValueError):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=REG_INVALID_DETAIL)
    jti = str(payload["jti"])

    cleaned_name = (display_name or "").strip()
    if not cleaned_name:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="display_name cannot be empty or whitespace-only",
        )
    if len(cleaned_name) > 255:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="display_name cannot exceed 255 characters",
        )
    cleaned_phone = (phone or "").strip().replace(" ", "")
    if not cleaned_phone:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Phone number is required",
        )
    norm_role = users_roles.normalize_registration_role(role) if role is not None else None

    now = _now()
    reg_row = (
        db.query(EmailVerificationCode)
        .filter(
            EmailVerificationCode.id == reg_id,
            EmailVerificationCode.purpose == "REG",
            EmailVerificationCode.email == norm_email,
        )
        .with_for_update()
        .first()
    )
    if reg_row is None or reg_row.used_at is not None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=REG_INVALID_DETAIL)
    if reg_row.expires_at <= now:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=REG_EXPIRED_DETAIL)
    expected_hash = _reg_token_hash(norm_email, jti)
    if not hmac.compare_digest(reg_row.code_hash, expected_hash):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=REG_INVALID_DETAIL)

    # Reject admin credential collision.
    if db.query(AdminCredential.user_id).filter(AdminCredential.username == norm_email).first() is not None:
        reg_row.used_at = now
        db.commit()
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=REG_INVALID_DETAIL)

    # Check email uniqueness before consuming token.
    if users_roles.find_user_by_identity(db, "email", norm_email) is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": EMAIL_ALREADY_REGISTERED_CODE,
                "message": EMAIL_ALREADY_REGISTERED_MESSAGE,
            },
        )

    # Check phone uniqueness BEFORE consuming token so the user can fix the phone number.
    existing_phone = (
        db.query(AuthIdentity.user_id)
        .filter(AuthIdentity.provider == "phone", AuthIdentity.provider_identifier == cleaned_phone)
        .first()
    )
    if existing_phone is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": users_roles.PHONE_ALREADY_REGISTERED_CODE,
                "message": users_roles.PHONE_ALREADY_REGISTERED_MESSAGE,
            },
        )

    try:
        reg_row.used_at = now
        user = users_roles.create_user(db, display_name="", poster_type=None)
        user.email = norm_email
        ident = users_roles.link_identity(db, user.id, "email", norm_email, verified_by="email_otp")
        ident.verified_at = now
        _ensure_verified_user_email(db, user.id, norm_email, now)
        users_roles.complete_registration(
            db,
            user.id,
            display_name=cleaned_name,
            role=norm_role,
            email=norm_email,
            phone=cleaned_phone,
        )
        db.commit()
    except IntegrityError:
        db.rollback()
        if users_roles.find_user_by_identity(db, "email", norm_email) is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": EMAIL_ALREADY_REGISTERED_CODE,
                    "message": EMAIL_ALREADY_REGISTERED_MESSAGE,
                },
            )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": users_roles.PHONE_ALREADY_REGISTERED_CODE,
                "message": users_roles.PHONE_ALREADY_REGISTERED_MESSAGE,
            },
        )
    db.refresh(user)
    return user
