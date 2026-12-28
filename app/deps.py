from __future__ import annotations
"""RESTAMP Phase 4 — backend authorization (never trust frontend role checks).

- Authentication (who you are) comes from app.security; this module decides
  what you may do (authorization), kept strictly separate.
- Ownership checks read the authoritative user_id columns, which role switches
  never modify — so Owner->Buyer->Owner round-trips preserve management rights.
"""
from fastapi import Depends, HTTPException, status
from sqlalchemy.orm import Session

from .db import get_db
from .models import AdminCredential, PhysicalProperty
from .security import (
    ensure_active_user,
    get_admin_token_claims,
    get_current_user,
    get_current_user_id,
)
from .services import admin_rbac, capabilities, users_roles


def require_role(*allowed: str, detail: str | None = None):
    def _check(db: Session = Depends(get_db), user_id: int = Depends(get_current_user_id)) -> int:
        # Suspended/closed accounts are refused before any role decision.
        ensure_active_user(db, user_id)
        role = users_roles.get_current_role(db, user_id)
        avail = users_roles.get_available_roles(db, user_id)
        if role not in allowed or role not in avail:
            # Actionable detail (caller's own state only, no data leak):
            # e.g. "OWNER role required" tells a 403 recipient exactly why
            # their valid token was refused instead of a bare "Forbidden".
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=detail or f"{'/'.join(allowed)} role required",
            )
        return user_id

    return _check


def require_buyer(db: Session = Depends(get_db), user_id: int = Depends(get_current_user_id)) -> int:
    """Buyer capability for public-tier features (saved, viewed, enquiries,
    visits, call events, and the 3-unlock free allowance): every active
    authenticated user can browse/save properties and consume free unlocks
    independently of purchasing a paid Buyer role plan."""
    ensure_active_user(db, user_id)
    return user_id


def require_buyer_entitlement(
    db: Session = Depends(get_db), user_id: int = Depends(get_current_user_id)
) -> int:
    """Purchased/backfilled BUYER role entitlement (excludes unpaid registrations)."""
    ensure_active_user(db, user_id)
    avail = users_roles.get_available_roles(db, user_id)
    if "BUYER" not in avail:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="BUYER role required",
        )
    return user_id


OWN_PROPERTY_ACTION_BLOCKED_CODE = "OWN_PROPERTY_ACTION_BLOCKED"
OWN_PROPERTY_ACTION_BLOCKED_MESSAGE = "You cannot perform this action on your own property."


def ensure_not_own_listing(owner_id: int | None, actor_id: int | None) -> None:
    """Reject any Buyer action targeting a listing owned by the caller.

    Always compare authoritative database owner IDs against the authenticated
    user ID from the JWT context — never trust frontend payloads or active
    roles alone. Raises HTTP 403 ``OWN_PROPERTY_ACTION_BLOCKED`` before any
    unlock, credit deduction, audit, enquiry, visit, or wishlist write.
    """
    if owner_id is not None and actor_id is not None and int(owner_id) == int(actor_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": OWN_PROPERTY_ACTION_BLOCKED_CODE,
                "message": OWN_PROPERTY_ACTION_BLOCKED_MESSAGE,
            },
        )


def ensure_buyer_action_mode(db: Session, user_id: int) -> None:
    """Re-verify the caller's live active role in DB is not OWNER.

    Called by ``require_buyer_action_mode`` and again right after any
    rate-limit commit inside Buyer mutation endpoints to close the TOCTOU
    window during concurrent role switches.
    """
    role = users_roles.get_current_role(db, user_id)
    if role == "OWNER":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "BUYER_MODE_REQUIRED",
                "message": (
                    "To contact the property owner, view their number, request a site visit "
                    "or send an enquiry, please switch to Buyer mode."
                ),
            },
        )


def require_buyer_action_mode(
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id),
) -> int:
    """Enforce that OWNER-mode sessions cannot execute Buyer action mutations.

    Browsing, search, property details, read-only saved list (`GET /buyer/saved`),
    viewed history, and plan reads stay accessible in OWNER mode. Contact reveal,
    enquiries, site visit writes, call-event writes, and saved-property writes
    (`POST`/`DELETE /buyer/saved/{listing_id}`) are refused with 403
    ``BUYER_MODE_REQUIRED`` until the user explicitly switches to BUYER mode.
    BROKER (Dealer) area-gated behavior and role-less legacy test accounts
    remain unaffected.
    """
    ensure_active_user(db, user_id)
    ensure_buyer_action_mode(db, user_id)
    return user_id


# Buyer activity (wishlist, enquiries, visits, viewed, call taps, owner
# contact) works independently of a paid Buyer plan; agents (BROKER mode)
# keep their PIN-area gate inside the endpoints.
require_buyer_or_agent = require_buyer
require_owner = require_role("OWNER")
require_broker = require_role("BROKER")
# Listing management (/owner/*) for both poster types: Owner mode or Dealer
# (BROKER) mode, with the Owner/Dealer exclusivity check of require_role.
# Ownership stays the per-object user_id check in the services; restricted
# (paid) operations additionally call capabilities.ensure_can_post. The 403
# text is unchanged for existing clients.
require_poster = require_role("OWNER", "BROKER", detail="OWNER role required")


def _verify_admin_claims(db: Session, claims: dict) -> tuple[int, str]:
    """Validate admin JWT subject, active user status, AdminAccount, and active
    AdminCredential (including pwd_v rotation check). Rejects all customer JWTs."""
    from datetime import timezone

    try:
        user_id = int(claims["sub"])
    except (KeyError, TypeError, ValueError):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")
    user = ensure_active_user(db, user_id)
    admin_role = users_roles.get_admin_role(db, user_id)
    if admin_role is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden")
    cred = db.get(AdminCredential, user_id)
    if cred is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden")
    dt = cred.password_updated_at
    pwd_epoch = int((dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)).timestamp())
    if claims.get("pwd_v") != pwd_epoch:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Token expired")
    return user_id, admin_role


def require_admin(
    db: Session = Depends(get_db),
    claims: dict = Depends(get_admin_token_claims),
) -> int:
    user_id, _admin_role = _verify_admin_claims(db, claims)
    return user_id


def require_admin_permission(permission: str):
    """Admin AND a specific permission of their admin_role (admin_rbac).

    Validates an admin-scoped JWT (`type=admin_access`, `amr=admin_password`),
    active user status, database AdminAccount row, AdminCredential currency,
    and RBAC permission on EVERY request. Customer JWTs (OTP / Google) are
    always rejected with 403 Forbidden across all environments.
    """
    if permission not in admin_rbac.PERMISSIONS:  # programming error, not a request error
        raise ValueError(f"Unknown admin permission: {permission}")

    def _check(
        db: Session = Depends(get_db),
        claims: dict = Depends(get_admin_token_claims),
    ) -> int:
        user_id, admin_role = _verify_admin_claims(db, claims)
        if not admin_rbac.has_permission(admin_role, permission):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail=f"{permission} permission required"
            )
        return user_id

    return _check


def require_owner_of_physical_property(
    physical_property_id: int,
    db: Session = Depends(get_db),
    user_id: int = Depends(require_owner),
):
    """Ownership proof: caller must hold the OWNER role AND own the record."""
    row = db.get(PhysicalProperty, physical_property_id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    if row.user_id != user_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden")
    return row


__all__ = [
    "get_current_user",
    "get_current_user_id",
    "require_admin",
    "require_admin_permission",
    "require_broker",
    "require_buyer",
    "require_buyer_action_mode",
    "require_buyer_entitlement",
    "require_buyer_or_agent",
    "require_owner",
    "require_owner_of_physical_property",
    "require_poster",
    "require_role",
]
