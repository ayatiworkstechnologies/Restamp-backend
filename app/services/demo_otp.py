"""Controlled server Demo OTP (explicitly separate from production SMS OTP).

Activated ONLY when RESTAMP_DEMO_OTP_ENABLED=1 (never implicitly, never via
RESTAMP_ENV=demo). Designed so a future SMS provider can be integrated in
app/services/otp.py without sharing display or demo state with real SMS flows.

Security controls:
- Restricted to approved tester phone numbers (RESTAMP_DEMO_OTP_PHONES) and/or
  configured tester IP ranges (RESTAMP_DEMO_OTP_ALLOWED_CIDRS); fails closed
  when no allowlist entry is configured.
- Admin accounts are unconditionally refused (never exposed, never verified).
- Cryptographically random 6-digit codes stored ONLY as keyed HMAC-SHA256
  digests in MySQL (rate_limit_windows), shared across backend workers.
- Enforces expiry TTL, single-use consumption, per-challenge verify attempt
  cap, and per-phone / per-IP request & verification rate limits.
- Never logs OTP codes.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import logging
import secrets
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException, Request, status
from sqlalchemy.orm import Session

from ..config import (
    demo_otp_enabled,
    parse_demo_cidrs,
    parse_demo_phones,
    settings,
)
from ..models import AdminAccount, AuthIdentity, RateLimitWindow
from . import rate_limit as rl_svc

log = logging.getLogger("restamp.demo_otp")

DEMO_OTP_LABEL = "DEMO"
DEMO_OTP_MESSAGE = "DEMO OTP generated for approved tester (not sent via SMS)."
UNAVAILABLE_503 = "OTP sign-in is not available. Try again later."

_CHALLENGE_PREFIX = "demootp:v1:"
_HOUR = 3600


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def _ttl_seconds() -> int:
    return max(60, min(900, int(settings.DEMO_OTP_TTL_SECONDS or 300)))


def _max_attempts() -> int:
    return max(1, min(10, int(settings.DEMO_OTP_MAX_VERIFY_ATTEMPTS or 5)))


def _key() -> bytes:
    return rl_svc._hmac_key()


def _phone_hmac(phone: str) -> str:
    return hmac.new(_key(), f"phone:{phone}".encode("utf-8"), hashlib.sha256).hexdigest()[:32]


def _challenge_digest(phone: str, nonce: str, code: str) -> str:
    msg = f"demootp|{phone}|{nonce}|{code}".encode("utf-8")
    return hmac.new(_key(), msg, hashlib.sha256).hexdigest()[:48]


def _parse_ip(raw_ip: str | None):
    value = (raw_ip or "").strip()
    if not value:
        return None
    try:
        addr = ipaddress.ip_address(value)
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


def is_request_allowed(phone: str, request: Request | None) -> bool:
    """Fail-closed allowlist check over tester phones and/or tester IP CIDRs.

    - Requires at least one configured allowlist entry.
    - When DEMO_OTP_PHONES is set, `phone` must match it.
    - When DEMO_OTP_ALLOWED_CIDRS is set, the client IP must match a CIDR.
    """
    phones = parse_demo_phones(settings.DEMO_OTP_PHONES)
    cidrs = parse_demo_cidrs(settings.DEMO_OTP_ALLOWED_CIDRS)
    if not phones and not cidrs:
        return False
    if phones and phone not in phones:
        return False
    if cidrs:
        raw_ip = rl_svc.client_ip(request) if request is not None else ""
        addr = _parse_ip(raw_ip)
        if addr is None or not any(addr in net for net in cidrs):
            return False
    return True


def is_admin_phone(db: Session, phone: str) -> bool:
    """True if `phone` is linked to any admin_accounts row."""
    row = (
        db.query(AdminAccount.user_id)
        .join(AuthIdentity, AuthIdentity.user_id == AdminAccount.user_id)
        .filter(
            AuthIdentity.provider == "phone",
            AuthIdentity.provider_identifier == phone,
        )
        .first()
    )
    return row is not None


def _enforce_request_rate_limits(db: Session, phone: str, request: Request | None) -> None:
    per_phone = max(1, int(settings.DEMO_OTP_REQ_PER_PHONE_HOUR or 5))
    per_ip = max(1, int(settings.DEMO_OTP_REQ_PER_IP_HOUR or 20))
    ip_id = rl_svc.ip_bucket_id(request) if request is not None else "no-request"
    blocked: list[HTTPException] = []
    for bucket, lim in (
        (f"demootp:req:phone:{_phone_hmac(phone)}", (rl_svc.Limit("phone:1h", per_phone, _HOUR),)),
        (f"demootp:req:ip:{ip_id}", (rl_svc.Limit("ip:1h", per_ip, _HOUR),)),
    ):
        try:
            rl_svc.check_and_hit(db, bucket, lim)
        except HTTPException as exc:
            if exc.status_code != status.HTTP_429_TOO_MANY_REQUESTS:
                raise
            blocked.append(exc)
    if blocked:
        wait = max(int(e.headers["Retry-After"]) for e in blocked)
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many OTP requests. Please try again later.",
            headers={"Retry-After": str(wait)},
        )


def _enforce_verify_rate_limit(db: Session, request: Request | None) -> None:
    per_ip = max(1, int(settings.DEMO_OTP_VERIFY_PER_IP_HOUR or 30))
    ip_id = rl_svc.ip_bucket_id(request) if request is not None else "no-request"
    rl_svc.check_and_hit(
        db,
        f"demootp:ver:ip:{ip_id}",
        (rl_svc.Limit("ip:1h", per_ip, _HOUR),),
    )


def request_demo_otp(db: Session, phone: str, request: Request | None = None) -> dict:
    """Issue a time-limited, single-use, attempt-capped Demo OTP for approved testers.

    Never logs the OTP code. Returns the response payload explicitly tagged as DEMO.
    """
    if not demo_otp_enabled():
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=UNAVAILABLE_503)

    _enforce_request_rate_limits(db, phone, request)

    if not is_request_allowed(phone, request):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Demo OTP is restricted to approved testers.",
        )

    if is_admin_phone(db, phone):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Demo OTP is not available for admin accounts.",
        )

    ttl = _ttl_seconds()
    code = f"{secrets.randbelow(1_000_000):06d}"
    nonce = secrets.token_hex(8)
    ph = _phone_hmac(phone)
    digest = _challenge_digest(phone, nonce, code)
    bucket_key = f"{_CHALLENGE_PREFIX}{ph}:{nonce}:{digest}"
    expires_at = _now() + timedelta(seconds=ttl)

    # One active challenge per phone: replace any prior unused challenge.
    db.query(RateLimitWindow).filter(
        RateLimitWindow.bucket_key.like(f"{_CHALLENGE_PREFIX}{ph}:%")
    ).delete(synchronize_session=False)
    db.add(
        RateLimitWindow(
            bucket_key=bucket_key,
            window_start=expires_at,
            hit_count=0,
        )
    )
    db.commit()
    log.info("Issued DEMO OTP challenge for approved tester (code omitted)")

    return {
        "message": DEMO_OTP_MESSAGE,
        "demo_mode": True,
        "demo_label": DEMO_OTP_LABEL,
        "demo_otp": code,
        "debug_code": code,
        "expires_in_seconds": ttl,
    }


def verify_demo_otp(
    db: Session, phone: str, code: str, request: Request | None = None
) -> bool:
    """Verify a submitted Demo OTP code with attempt limits, expiry, and single-use."""
    if not demo_otp_enabled():
        return False

    _enforce_verify_rate_limit(db, request)

    if not is_request_allowed(phone, request):
        return False
    if is_admin_phone(db, phone):
        return False
    if not code or len(code) != 6 or not code.isdigit():
        return False

    ph = _phone_hmac(phone)
    row = (
        db.query(RateLimitWindow)
        .filter(RateLimitWindow.bucket_key.like(f"{_CHALLENGE_PREFIX}{ph}:%"))
        .order_by(RateLimitWindow.id.desc())
        .with_for_update()
        .first()
    )
    if row is None:
        return False

    now = _now()
    max_attempts = _max_attempts()
    if row.window_start <= now or row.hit_count >= max_attempts:
        return False

    parts = row.bucket_key.split(":")
    if len(parts) != 5:
        return False
    nonce, stored_digest = parts[3], parts[4]
    expected_digest = _challenge_digest(phone, nonce, code)

    if not hmac.compare_digest(expected_digest, stored_digest):
        row.hit_count += 1
        db.commit()
        return False

    # Valid code: consume challenge atomically so it is strictly single-use.
    db.delete(row)
    db.commit()
    return True
