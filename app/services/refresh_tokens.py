"""RESTAMP — refresh-token lifecycle.

- Cryptographically random opaque refresh tokens (SHA-256 hash stored; raw token
  is returned once on issuance/rotation and never stored or logged).
- Every issued and rotated refresh token receives a fresh unique `jti`.
- Rotation is atomic: `SELECT ... FOR UPDATE` plus an unconditional single-use
  `UPDATE ... WHERE id = :id AND revoked_at IS NULL` check prevents concurrent
  requests from rotating or reusing the same token twice.
- User status (`ensure_active_user`) is enforced before issuing or rotating.
- Refresh tokens are opaque secrets and can never be accepted as access JWTs.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from hashlib import sha256
import secrets
import uuid

from fastapi import HTTPException, status
from sqlalchemy import update
from sqlalchemy.orm import Session

from ..config import settings
from ..models import RefreshToken
from ..security import ensure_active_user


def _utcnow() -> datetime:
    """Naive UTC timestamp matching MySQL DATETIME precision."""
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def hash_refresh_token(raw_token: str) -> str:
    """Return the lowercase hex SHA-256 digest of a raw opaque refresh token."""
    return sha256(raw_token.encode("utf-8")).hexdigest()


def _new_jti() -> str:
    return f"rt-{uuid.uuid4().hex}"


def create_refresh_token(
    db: Session,
    user_id: int,
    jti: str | None = None,
    ip_address: str | None = None,
    user_agent: str | None = None,
) -> tuple[str, RefreshToken]:
    """Create and flush a new refresh token row; returns (raw_token, row).

    Only the SHA-256 hash is persisted in `refresh_tokens.token_hash`.
    """
    ensure_active_user(db, user_id)
    now = _utcnow()
    raw_token = secrets.token_urlsafe(48)
    token_hash = hash_refresh_token(raw_token)
    expires_at = now + timedelta(minutes=max(1, int(settings.REFRESH_TOKEN_EXPIRE_MINUTES)))
    safe_ip = (ip_address or "")[:45] or None
    safe_ua = (user_agent or "")[:512] or None

    rt = RefreshToken(
        user_id=user_id,
        token_hash=token_hash,
        jti=jti or _new_jti(),
        created_at=now,
        expires_at=expires_at,
        revoked_at=None,
        ip_address=safe_ip,
        user_agent=safe_ua,
    )
    db.add(rt)
    db.flush()
    return raw_token, rt


def rotate_refresh_token(
    db: Session,
    raw_token: str,
    ip_address: str | None = None,
    user_agent: str | None = None,
) -> tuple[int, str, RefreshToken]:
    """Atomically validate, revoke, and rotate a presented refresh token.

    Returns `(user_id, new_raw_token, new_row)`.
    Raises:
    - 401 for unknown, expired, revoked, or concurrently consumed tokens.
    - 403 ("Account disabled") if the user account is suspended or closed.
    """
    candidate = (raw_token or "").strip()
    if not candidate:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid refresh token",
        )

    token_hash = hash_refresh_token(candidate)
    now = _utcnow()

    rt = (
        db.query(RefreshToken)
        .filter(RefreshToken.token_hash == token_hash)
        .with_for_update()
        .first()
    )
    if rt is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid refresh token",
        )
    if rt.revoked_at is not None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid refresh token",
        )
    if rt.expires_at is not None and rt.expires_at <= now:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Refresh token expired",
        )

    # Check account status BEFORE consuming/rotating so a disabled user gets 403
    # without minting replacement credentials.
    ensure_active_user(db, int(rt.user_id))

    # Single-use atomic revocation guard: under InnoDB concurrency or non-locking
    # backends at most one caller observes rowcount == 1.
    res = db.execute(
        update(RefreshToken)
        .where(
            RefreshToken.id == rt.id,
            RefreshToken.revoked_at.is_(None),
        )
        .values(revoked_at=now)
    )
    if res.rowcount != 1:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid refresh token",
        )

    new_raw, new_rt = create_refresh_token(
        db,
        user_id=int(rt.user_id),
        ip_address=ip_address,
        user_agent=user_agent,
    )
    return int(rt.user_id), new_raw, new_rt


def revoke_user_refresh_tokens(db: Session, user_id: int) -> int:
    """Revoke all active refresh tokens belonging to *user_id* (idempotent)."""
    now = _utcnow()
    res = db.execute(
        update(RefreshToken)
        .where(
            RefreshToken.user_id == user_id,
            RefreshToken.revoked_at.is_(None),
        )
        .values(revoked_at=now)
    )
    return int(res.rowcount or 0)
