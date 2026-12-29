"""Dedicated password-based Admin authentication (completely separate from customer OTP/Google).

Security invariants:
- Strong password hashing with hashlib.scrypt (N=16384, r=8, p=1, dklen=64) and
  per-password 16-byte CSPRNG salt; constant-time digest comparison.
- Admin tokens are minted with `type='admin_access'`, `amr='admin_password'`,
  `scope='admin'`, and `pwd_v=<password_updated_at_epoch>`; customer JWTs
  (`type='access'`) are structurally rejected by all admin dependencies.
- Rate limiting (per-IP and per-username via rate_limit_windows) AND database-backed
  account lockout (`admin_credentials.failed_attempts` + `locked_until`).
- Every login success, login failure, lockout, password rotation, and staff
  credential assignment is recorded in `audit_logs` without ever logging
  passwords, hashes, phone numbers, or JWTs.
- No public registration endpoint exists; initial admin bootstrap happens out
  of band via scripts/bootstrap_admin.py, subsequent staff via POST /admin/staff.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import re
import secrets
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException, Request, status
from sqlalchemy.orm import Session

from ..config import settings
from ..models import AdminAccount, AdminCredential, User
from ..security import create_admin_access_token
from . import admin as admin_svc
from . import admin_rbac
from . import rate_limit as rl_svc

log = logging.getLogger("restamp.admin_auth")

_SCRYPT_N = 16384
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 64
_MAX_MEM = 64 * 1024 * 1024

_USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.@+-]{2,190}$")
_SPECIAL_RE = re.compile(r"[^A-Za-z0-9\s]")
# Default bootstrap allowlist used ONLY when RESTAMP_AUTHORIZED_ADMIN_EMAILS
# is unset. Subsequent admins provisioned by an authorized active SUPER_ADMIN
# (via POST /admin/staff or scripts/create_admin_staff.py) are authorized by
# the operator's live DB permissions rather than this single-email constant.
AUTHORIZED_ADMIN_EMAIL = "s.roshan0202@gmail.com"
AUTHORIZED_ADMIN_EMAILS_ENV = "RESTAMP_AUTHORIZED_ADMIN_EMAILS"

_DUMMY_SALT = b"restamp-admin-dummy-salt"


def authorized_admin_emails() -> tuple[str, ...]:
    """Normalized emails allowed for out-of-band bootstrap / allowlist checks.

    Reads comma-separated emails from RESTAMP_AUTHORIZED_ADMIN_EMAILS when set
    (failing closed if set with no valid entries). When unset, preserves the
    single legacy default AUTHORIZED_ADMIN_EMAIL for backward compatibility.
    """
    raw = os.environ.get(AUTHORIZED_ADMIN_EMAILS_ENV)
    if raw is None or raw == "":
        return (AUTHORIZED_ADMIN_EMAIL.strip().lower(),)
    if not raw.strip():
        return ()
    emails: list[str] = []
    seen: set[str] = set()
    for part in raw.split(","):
        cleaned = part.strip().lower()
        if cleaned and _USERNAME_RE.match(cleaned) and cleaned not in seen:
            seen.add(cleaned)
            emails.append(cleaned)
    return tuple(emails)


def is_authorized_admin_email(email: str | None) -> bool:
    """Return True only when the normalized email is in authorized_admin_emails()."""
    normalized = str(email or "").strip().lower()
    if not normalized:
        return False
    allowed = authorized_admin_emails()
    if not allowed:
        return False
    matched = False
    for candidate in allowed:
        if hmac.compare_digest(normalized, candidate):
            matched = True
    return matched


def _utcnow_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def next_password_updated_at(previous: datetime | None, now: datetime) -> datetime:
    """The new password_updated_at for a rotation: strictly later than the
    previous value, in whole seconds (naive UTC).

    Admin JWTs carry pwd_v = password_version_epoch(password_updated_at), and a
    token is valid only while pwd_v matches. The column (MySQL DATETIME, no
    fractional seconds) and the epoch are whole seconds, so a rotation in the
    same second as the previous one (or as a token's issue) would reproduce
    the same pwd_v and leave old tokens valid. Advancing to at least
    previous + 1s guarantees every rotation changes pwd_v. Callers hold the
    credential row lock (SELECT ... FOR UPDATE), so concurrent rotations are
    serialised and each one advances past the last committed value.
    """
    now = now.replace(microsecond=0)
    if previous is None:
        return now
    if previous.tzinfo is not None:
        previous = previous.astimezone(timezone.utc).replace(tzinfo=None)
    floor = previous.replace(microsecond=0) + timedelta(seconds=1)
    return now if now >= floor else floor


def password_version_epoch(dt: datetime) -> int:
    if dt.tzinfo is None:
        return int(dt.replace(tzinfo=timezone.utc).timestamp())
    return int(dt.astimezone(timezone.utc).timestamp())


def normalize_username(raw: str) -> str:
    value = str(raw or "").strip().lower()
    if not _USERNAME_RE.match(value):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Username must be 3-191 characters (letters, digits, . _ @ + -).",
        )
    return value


def validate_password_strength(password: str) -> None:
    if not isinstance(password, str) or len(password) < 12 or len(password) > 128:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Admin password must be between 12 and 128 characters.",
        )
    if (
        not re.search(r"[A-Z]", password)
        or not re.search(r"[a-z]", password)
        or not re.search(r"[0-9]", password)
        or not _SPECIAL_RE.search(password)
    ):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Admin password must include uppercase, lowercase, digit, and special characters.",
        )


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_SCRYPT_DKLEN,
        maxmem=_MAX_MEM,
    )
    salt_b64 = base64.b64encode(salt).decode("ascii")
    dig_b64 = base64.b64encode(digest).decode("ascii")
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt_b64}${dig_b64}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        scheme, n_s, r_s, p_s, salt_b64, dig_b64 = str(encoded).split("$", 5)
        if scheme != "scrypt":
            return False
        n, r, p = int(n_s), int(r_s), int(p_s)
        salt = base64.b64decode(salt_b64.encode("ascii"))
        expected = base64.b64decode(dig_b64.encode("ascii"))
    except Exception:
        return False
    derived = hashlib.scrypt(
        str(password).encode("utf-8"),
        salt=salt,
        n=n,
        r=r,
        p=p,
        dklen=len(expected),
        maxmem=_MAX_MEM,
    )
    return hmac.compare_digest(derived, expected)


def _dummy_verify(password: str) -> None:
    hashlib.scrypt(
        str(password).encode("utf-8"),
        salt=_DUMMY_SALT,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_SCRYPT_DKLEN,
        maxmem=_MAX_MEM,
    )


def _username_bucket_id(username: str) -> str:
    return hmac.new(
        rl_svc._hmac_key(),
        f"admin-user:{username}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()[:32]


def _enforce_login_rate_limits(db: Session, username: str, request: Request | None) -> None:
    window = max(60, int(settings.ADMIN_LOGIN_LOCKOUT_SECONDS or 900))
    ip_max = max(5, int(settings.ADMIN_LOGIN_MAX_ATTEMPTS or 5) * 4)
    user_max = max(3, int(settings.ADMIN_LOGIN_MAX_ATTEMPTS or 5) * 2)
    ip_id = rl_svc.ip_bucket_id(request) if request is not None else "no-request"
    blocked: list[HTTPException] = []
    for bucket, lim in (
        (f"admin_auth:login:ip:{ip_id}", (rl_svc.Limit("ip", ip_max, window),)),
        (
            f"admin_auth:login:user:{_username_bucket_id(username)}",
            (rl_svc.Limit("user", user_max, window),),
        ),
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
            detail="Too many admin login attempts. Please try again later.",
            headers={"Retry-After": str(wait)},
        )


def set_admin_credentials(
    db: Session,
    *,
    actor_admin_id: int | None,
    target_user_id: int,
    username: str,
    password: str,
    audit_action: str = "ADMIN_CREDENTIALS_SET",
) -> AdminCredential:
    """Create or rotate an admin's dedicated login username + password hash."""
    norm_user = normalize_username(username)
    validate_password_strength(password)

    admin_acct = db.get(AdminAccount, target_user_id)
    if admin_acct is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    if actor_admin_id is not None and actor_admin_id != target_user_id:
        actor_user = db.get(User, actor_admin_id)
        actor_acct = db.get(AdminAccount, actor_admin_id)
        if (
            actor_user is None
            or actor_user.status != "active"
            or actor_acct is None
            or not admin_rbac.has_permission(actor_acct.admin_role, "settings.manage_team")
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="settings.manage_team permission required",
            )
    if actor_admin_id is None and not is_authorized_admin_email(norm_user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This email is not authorized for admin access.",
        )
    user = db.get(User, target_user_id)
    if user is None or user.status != "active":
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="User account is not active",
        )
    if actor_admin_id is None and user.email and not is_authorized_admin_email(user.email):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This email is not authorized for admin access.",
        )

    conflict = (
        db.query(AdminCredential)
        .filter(
            AdminCredential.username == norm_user,
            AdminCredential.user_id != target_user_id,
        )
        .first()
    )
    if conflict is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Admin username is already in use.",
        )

    now = _utcnow_naive()
    # populate_existing(): the row lock must come with the row's CURRENT
    # values. A caller (change_own_password) may already hold this object in
    # the session from before the lock; reusing that stale copy could let two
    # concurrent rotations compute the same password version.
    cred = (
        db.query(AdminCredential)
        .filter(AdminCredential.user_id == target_user_id)
        .with_for_update()
        .populate_existing()
        .first()
    )
    pw_hash = hash_password(password)
    if cred is None:
        cred = AdminCredential(
            user_id=target_user_id,
            username=norm_user,
            password_hash=pw_hash,
            password_updated_at=now,
            failed_attempts=0,
            locked_until=None,
        )
        db.add(cred)
    else:
        cred.username = norm_user
        cred.password_hash = pw_hash
        cred.password_updated_at = next_password_updated_at(cred.password_updated_at, now)
        cred.failed_attempts = 0
        cred.locked_until = None

    if actor_admin_id is not None:
        admin_svc.record_audit(
            db,
            actor_admin_id,
            audit_action,
            "admin_credentials",
            None,
            {"target_user_id": target_user_id, "username": norm_user},
        )
    db.flush()
    return cred


def authenticate_admin(
    db: Session,
    *,
    username: str,
    password: str,
    request: Request | None = None,
) -> dict:
    """Authenticate an admin via dedicated password credentials + lockout + audit."""
    raw_user = str(username or "").strip().lower()
    if not raw_user or not _USERNAME_RE.match(raw_user) or not password:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid admin credentials",
        )

    _enforce_login_rate_limits(db, raw_user, request)

    cred = (
        db.query(AdminCredential)
        .filter(AdminCredential.username == raw_user)
        .with_for_update()
        .first()
    )
    if cred is None:
        _dummy_verify(password)
        log.warning("Admin login rejected for unknown username bucket=%s", _username_bucket_id(raw_user))
        if not is_authorized_admin_email(raw_user):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This email is not authorized for admin access.",
            )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid admin credentials",
        )

    now = _utcnow_naive()
    if cred.locked_until is not None and cred.locked_until > now:
        retry_after = max(1, int((cred.locked_until - now).total_seconds()))
        admin_svc.record_audit(
            db,
            cred.user_id,
            "ADMIN_LOGIN_LOCKED",
            "admin_session",
            None,
            {"user_id": cred.user_id, "locked_until": cred.locked_until.isoformat()},
        )
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Admin account temporarily locked due to repeated failed logins.",
            headers={"Retry-After": str(retry_after)},
        )

    user = db.get(User, cred.user_id)
    admin_acct = db.get(AdminAccount, cred.user_id)
    if user is None or user.status != "active" or admin_acct is None:
        _dummy_verify(password)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account disabled",
        )

    if not verify_password(password, cred.password_hash):
        max_attempts = max(1, int(settings.ADMIN_LOGIN_MAX_ATTEMPTS or 5))
        lock_seconds = max(60, int(settings.ADMIN_LOGIN_LOCKOUT_SECONDS or 900))
        cred.failed_attempts = int(cred.failed_attempts or 0) + 1
        if cred.failed_attempts >= max_attempts:
            cred.locked_until = now + timedelta(seconds=lock_seconds)
            admin_svc.record_audit(
                db,
                cred.user_id,
                "ADMIN_LOGIN_LOCKED",
                "admin_session",
                None,
                {"user_id": cred.user_id, "failed_attempts": cred.failed_attempts},
            )
            db.commit()
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Admin account temporarily locked due to repeated failed logins.",
                headers={"Retry-After": str(lock_seconds)},
            )
        admin_svc.record_audit(
            db,
            cred.user_id,
            "ADMIN_LOGIN_FAILED",
            "admin_session",
            None,
            {"user_id": cred.user_id, "failed_attempts": cred.failed_attempts},
        )
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid admin credentials",
        )

    cred.failed_attempts = 0
    cred.locked_until = None
    cred.last_login_at = now
    pwd_v = password_version_epoch(cred.password_updated_at)
    token, expires_in = create_admin_access_token(
        cred.user_id, admin_acct.admin_role, pwd_version=pwd_v
    )
    admin_svc.record_audit(
        db,
        cred.user_id,
        "ADMIN_LOGIN_SUCCESS",
        "admin_session",
        None,
        {"user_id": cred.user_id, "admin_role": admin_acct.admin_role},
    )
    db.commit()

    return {
        "access_token": token,
        "token_type": "bearer",
        "expires_in": expires_in,
        "user_id": int(cred.user_id),
        "admin_role": admin_acct.admin_role,
        "role_label": admin_rbac.ROLE_LABELS.get(admin_acct.admin_role, admin_acct.admin_role),
        "permissions": sorted(admin_rbac.permissions_for(admin_acct.admin_role)),
    }


def change_own_password(
    db: Session, *, admin_id: int, current_password: str, new_password: str
) -> None:
    cred = (
        db.query(AdminCredential)
        .filter(AdminCredential.user_id == admin_id)
        .with_for_update()
        .first()
    )
    if cred is None or not verify_password(current_password, cred.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Current password is incorrect.",
        )
    if current_password == new_password:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="New password must differ from current password.",
        )
    set_admin_credentials(
        db,
        actor_admin_id=admin_id,
        target_user_id=admin_id,
        username=cred.username,
        password=new_password,
        audit_action="ADMIN_PASSWORD_CHANGED",
    )
