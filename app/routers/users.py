from __future__ import annotations
"""RESTAMP Phase 4 — user/role/admin routes plus minimal authorization-proof endpoints.

Role-scoped demo endpoints (buyer/welcome, owner/*, broker/scope) exist ONLY to
prove backend authorization with real data; they are not property, enquiry, or
broker-business features. No property CRUD is implemented here.
"""
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from .. import deps, schemas
from ..db import get_db
from ..models import AuthIdentity, BrokerPostcodeAccessCurrent
from ..security import (
    get_current_user,
    get_current_user_id,
    get_session_amr,
    is_fixed_otp_session,
)
from ..services import capabilities, user_locations as user_locations_svc, users_roles

router = APIRouter(tags=["users"])


@router.post("/users", status_code=410)
def create_user(body: schemas.UserCreate):
    """Public registration is disabled (Phase 1 hardening).

    Unauthenticated POST /users allowed arbitrary account creation without
    phone/Google proof, bypassing the OTP registration flow. Legitimate
    registration is POST /auth/otp/verify (auto-creates a BUYER on first
    success) followed by PATCH /users/me for first-time profile setup.
    This route is retained with 410 Gone so existing callers get a clear,
    non-sensitive error instead of silent success. No user is created.
    Owner/Broker roles remain self-serve via POST /users/me/role.
    """
    raise HTTPException(
        status_code=status.HTTP_410_GONE,
        detail="Public registration is disabled. Use OTP registration.",
    )


@router.get("/users/{user_id}", response_model=schemas.UserOut)
def get_user(
    user_id: int,
    db: Session = Depends(get_db),
    caller: int = Depends(get_current_user_id),
):
    # Customer JWTs may only read the caller's own basic profile; reading other
    # accounts requires admin authentication via /admin/users/{user_id}.
    if caller != user_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden")
    user = users_roles.get_user(db, user_id)
    return schemas.UserOut(
        id=user.id, display_name=user.display_name, avatar_url=user.avatar_url, status=user.status
    )


@router.patch("/users/me", response_model=schemas.MeOut)
def update_my_profile(
    body: schemas.UserUpdate,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    if body.display_name is None and body.email is None:
        raise HTTPException(status_code=422, detail="Nothing to update")
    if body.display_name is not None:
        updated = users_roles.update_user_display_name(db, user.id, body.display_name)
    else:
        updated = users_roles.get_user(db, user.id)
    if body.email is not None:
        updated.email = body.email or None
    db.commit()
    db.refresh(updated)
    return users_roles.build_me_out(db, updated)


@router.get("/users/me/role", response_model=schemas.RoleOut)
def my_role(db: Session = Depends(get_db), user=Depends(get_current_user)):
    return schemas.RoleOut(user_id=user.id, role=users_roles.resolve_effective_active_role(db, user))


@router.post("/users/me/role", response_model=schemas.RoleOut)
def set_my_role(
    body: schemas.RoleSet, db: Session = Depends(get_db), user=Depends(get_current_user)
):
    # Mode switch only: grants no capability; users may switch between BUYER,
    # OWNER, and BROKER modes freely.
    role = capabilities.switch_mode(db, user.id, body.role)
    db.commit()
    return schemas.RoleOut(user_id=user.id, role=role)


@router.post("/users/me/first-login-complete", response_model=schemas.MeOut)
def mark_first_login_complete(
    body: schemas.FirstLoginCompleteIn,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    """Record first-time payment-page visibility for OWNER or BROKER (one-way, idempotent)."""
    updated = users_roles.mark_first_login_complete(db, user.id, body.role)
    db.commit()
    db.refresh(updated)
    return users_roles.build_me_out(db, updated)


@router.get("/users/me/capabilities", response_model=schemas.CapabilitiesOut)
def my_capabilities(db: Session = Depends(get_db), user=Depends(get_current_user)):
    """What this account may do, as the backend enforces it (read-only)."""
    return capabilities.capabilities(db, user.id)


@router.get("/users/me/location", response_model=schemas.UserLocationOut | None)
def get_my_location(db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Return the authenticated user's saved location (personalization only), or null."""
    return user_locations_svc.get_user_location(db, user.id)


@router.put("/users/me/location", response_model=schemas.UserLocationOut)
def save_my_location(
    body: schemas.UserLocationIn,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    """Save or update the authenticated user's current/preferred location."""
    out = user_locations_svc.upsert_user_location(db, user.id, body)
    db.commit()
    return out


@router.delete("/users/me/location", status_code=status.HTTP_204_NO_CONTENT)
def delete_my_location(db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Remove the authenticated user's saved location."""
    user_locations_svc.delete_user_location(db, user.id)
    db.commit()


@router.get("/users/me/history")
def my_history(db: Session = Depends(get_db), user=Depends(get_current_user)):
    return [
        {"role": r.role, "changed_at": r.changed_at.isoformat() if r.changed_at else None}
        for r in users_roles.list_role_history(db, user.id)
    ]


# --- Authorization proofs (not features) ------------------------------------


@router.get("/buyer/welcome")
def buyer_only(user_id: int = Depends(deps.require_buyer_entitlement)):
    return {"message": "buyer ok", "user_id": user_id}


@router.get("/owner/vault")
def owner_only(user_id: int = Depends(deps.require_owner)):
    return {"message": "owner ok", "user_id": user_id}


@router.get("/owner/check-ownership/{physical_property_id}")
def owner_owns(row=Depends(deps.require_owner_of_physical_property)):
    return {"message": "ownership confirmed", "physical_property_id": row.id}


@router.get("/broker/scope")
def broker_scope(db: Session = Depends(get_db), user_id: int = Depends(deps.require_broker)):
    rows = (
        db.query(BrokerPostcodeAccessCurrent)
        .filter(BrokerPostcodeAccessCurrent.broker_user_id == user_id)
        .all()
    )
    return {
        "broker_user_id": user_id,
        "postcodes": [r.postcode_id for r in rows],
    }


@router.get("/admin/ping")
def admin_ping(user_id: int = Depends(deps.require_admin)):
    return {"message": "admin ok", "user_id": user_id}


@router.post("/admin/grants", status_code=201)
def admin_grant(
    body: schemas.AdminGrant,
    db: Session = Depends(get_db),
    _admin: int = Depends(deps.require_admin_permission("settings.manage_team")),
):
    """No public admin registration: caller must already be an admin with
    settings.manage_team (otherwise any admin role could mint a full-access
    legacy ADMIN). Prefer POST /admin/staff, which sets an explicit role and
    writes an audit row."""
    users_roles.grant_admin(db, body.user_id)
    db.commit()
    return {"message": "admin granted", "user_id": body.user_id}
