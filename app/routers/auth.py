from __future__ import annotations
"""RESTAMP Phase 4 — authentication routes (phone OTP + Google + self profile).

Phone (registration-capable): unknown phone identities create a user on first
successful verification (standard OTP registration), default role BUYER.
Google: unknown identities NEVER auto-create (404 GOOGLE_UNKNOWN); the client
must onboard through an approved flow before the Google identity can be linked.
"""
import logging
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from .. import schemas
from ..config import (
    DEALER_UNAVAILABLE_MESSAGE,
    dealer_enabled,
    demo_otp_enabled,
    fixed_otp_in_production,
    otp_display_permitted,
    settings,
)
from ..db import get_db
from ..models import AuthIdentity, AuditLog
from ..security import (
    DEMO_OTP_AMR,
    FIXED_OTP_AMR,
    create_access_token,
    ensure_active_user,
    get_current_user,
    get_session_amr,
    is_fixed_otp_session,
)
from ..services import google as google_svc
from ..services import capabilities, users_roles
from ..services import demo_otp as demo_otp_service
from ..services import email_otp as email_otp_service
from ..services import otp as otp_service
from ..services.refresh_tokens import (
    create_refresh_token,
    revoke_user_refresh_tokens,
    rotate_refresh_token,
)

router = APIRouter(prefix="/auth", tags=["auth"])
log = logging.getLogger("restamp.auth")


def _client_meta(request: Request | None) -> tuple[str | None, str | None]:
    if request is None:
        return None, None
    ip = request.client.host if request.client else None
    ua = request.headers.get("user-agent")
    return ip, ua


def _token_for(
    db: Session,
    user_id: int,
    amr: str | None = None,
    *,
    request: Request | None = None,
    refresh_token: str | None = None,
    reconcile: bool = False,
) -> schemas.TokenOut:
    # Every login path (OTP, Google, refresh) issues its token here: a suspended
    # or closed account gets 403 "Account disabled" instead of a session.
    ensure_active_user(db, user_id)
    user = users_roles.get_user(db, user_id)
    completed = users_roles.is_profile_completed(user, db)
    if reconcile and completed:
        try:
            users_roles.reconcile_user_dual_roles(db, user_id)
            db.commit()
            user = users_roles.get_user(db, user_id)
        except Exception as exc:
            db.rollback()
            log.error(
                "login_reconcile_failed user_id=%s error_type=%s",
                user_id,
                exc.__class__.__name__,
                extra={
                    "event": "login_reconcile_failed",
                    "user_id": user_id,
                    "error_type": exc.__class__.__name__,
                },
            )
    avail = users_roles.get_available_roles(db, user_id)
    role = users_roles.resolve_effective_active_role(db, user, avail)
    pending = users_roles.get_pending_role(db, user_id)
    token, ttl = create_access_token(user_id, role, amr=amr)
    if refresh_token is None:
        ip, ua = _client_meta(request)
        refresh_token, _ = create_refresh_token(
            db, user_id, ip_address=ip, user_agent=ua
        )
        db.commit()
    return schemas.TokenOut(
        access_token=token,
        refresh_token=refresh_token,
        expires_in=ttl,
        user_id=user_id,
        role=role,
        profile_completed=completed,
        available_roles=avail,
        pending_role=pending,
        owner_payment_prompt_seen_at=user.owner_payment_prompt_seen_at,
        dealer_payment_prompt_seen_at=user.dealer_payment_prompt_seen_at,
    )


@router.post("/otp/request")
def otp_request(body: schemas.OTPRequest, request: Request, db: Session = Depends(get_db)):
    """Request the login OTP. Indian mobiles only (schemas gate); never logged.

    When RESTAMP_DEMO_OTP_ENABLED=1 is explicitly enabled, issues a time-limited,
    attempt-capped Demo OTP strictly for approved tester phones/IPs (refusing
    admin accounts) and labels the response explicitly as DEMO.

    Otherwise, the fixed testing code (app/services/otp.py TEST_OTP) is
    accepted in local/staging and returned as `debug_code`, or fails closed
    with 503 in production unless RESTAMP_PRODUCTION_FIXED_OTP=1 is set.
    """
    if demo_otp_enabled():
        return demo_otp_service.request_demo_otp(db, body.phone, request)
    code = otp_service.request_code(body.phone)
    resp = {"message": "If the number is valid, an OTP was sent."}
    # Second, independent guard: only a local/staging process puts a code
    # in a response, whatever the OTP service returned.
    if code is not None and otp_display_permitted():
        resp["debug_code"] = code
    return resp


@router.post("/otp/verify", response_model=schemas.TokenOut)
def otp_verify(body: schemas.OTPVerify, request: Request, db: Session = Depends(get_db)):
    """Verify the code and authenticate the requested phone account.

    The fixed OTP is accepted in local/staging, and in production only with
    RESTAMP_PRODUCTION_FIXED_OTP=1; every other code — and every code in
    production without the opt-in — is a 401 with the static detail (no
    state, no counters, no lockout). Under the production opt-in an
    existing admin account is refused with that same 401, and the issued
    token carries amr=fixed_otp (ordinary-user session only). On success
    the account resolution is unchanged: the existing user for the phone identity is
    authenticated, a first-time number is registered (BUYER, display name
    = phone), and the normal JWT/session pipeline issues the token
    (ensure_active_user + role lookup included).
    """
    demo_mode = demo_otp_enabled()
    if demo_mode:
        if not demo_otp_service.verify_demo_otp(db, body.phone, body.code, request):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid code"
            )
    elif not otp_service.verify_code(body.phone, body.code):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid code"
        )
    user = users_roles.find_user_by_identity(db, "phone", body.phone)
    production_fixed_otp = (not demo_mode) and fixed_otp_in_production()
    if (demo_mode or production_fixed_otp) and user is not None and users_roles.is_admin(db, user.id):
        # Customer Demo OTP and the published production code must never open an
        # admin account. Same static 401 as a wrong code.
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid code"
        )
    if user is None:
        # The declared account type applies only to a brand-new account: it
        # never changes an existing account's poster type or mode.
        requested_poster_type = capabilities.normalize_account_type(body.account_type)
        if requested_poster_type == "BROKER" and not dealer_enabled():
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail={
                    "code": "DEALER_UNAVAILABLE",
                    "message": DEALER_UNAVAILABLE_MESSAGE,
                },
            )
        user = users_roles.create_user(
            db,
            display_name=body.phone,
            poster_type=requested_poster_type,
        )
        users_roles.link_identity(db, user.id, "phone", body.phone, verified_by="otp")
        db.commit()
    else:
        db.commit()
    # Production fixed-OTP sessions are marked so they can never reach
    # admin endpoints or link a Google identity (app/deps.py, google_link).
    amr = DEMO_OTP_AMR if demo_mode else (FIXED_OTP_AMR if production_fixed_otp else None)
    return _token_for(
        db,
        user.id,
        amr=amr,
        request=request,
        reconcile=True,
    )


@router.post("/email/otp/request", response_model=schemas.EmailOTPRequestOut)
def email_otp_request(
    body: schemas.EmailOTPRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    """Request a real 6-digit OTP via email (SMTP outbox). Never exposes OTP codes."""
    return email_otp_service.request_email_otp(db, body.email, request=request)


@router.post("/email/otp/verify", response_model=schemas.EmailOTPVerifyOut)
def email_otp_verify(
    body: schemas.EmailOTPVerify,
    request: Request,
    db: Session = Depends(get_db),
):
    """Verify the 6-digit email OTP.

    - Existing user: returns a normal authenticated TokenOut session.
    - New email: does NOT create a permanent user row or issue a session;
      returns a short-lived single-use `registration_token` for
      POST /auth/email/complete-registration.
    """
    user, reg_info = email_otp_service.verify_email_otp(
        db,
        body.email,
        body.code,
        account_type=body.account_type,
        request=request,
    )
    if reg_info is not None:
        return schemas.EmailOTPVerifyOut(
            requires_registration=True,
            registration_token=reg_info["registration_token"],
            registration_expires_in=reg_info["registration_expires_in"],
            verified_email=reg_info["verified_email"],
            profile_completed=False,
            available_roles=[],
            pending_role=None,
        )
    tok = _token_for(
        db,
        user.id,
        amr="email_otp",
        request=request,
        reconcile=True,
    )
    return schemas.EmailOTPVerifyOut(
        requires_registration=False,
        verified_email=user.email,
        **tok.model_dump(),
    )


@router.post("/email/complete-registration", response_model=schemas.CompleteEmailRegistrationOut)
def complete_email_registration(
    body: schemas.CompleteEmailRegistrationIn,
    request: Request,
    db: Session = Depends(get_db),
):
    """Finalize deferred email registration in one transaction and issue session."""
    user = email_otp_service.complete_email_registration(
        db,
        registration_token=body.registration_token,
        display_name=body.display_name,
        phone=body.phone,
        role=body.role,
    )
    tok = _token_for(
        db,
        user.id,
        amr="email_otp",
        request=request,
    )
    return schemas.CompleteEmailRegistrationOut(
        token=tok,
        user=_me_out(db, user),
    )


# OTP is the ONLY sign-in method (owner decision, 2026-11-25). Both Google
# routes are refused unless RESTAMP_GOOGLE_ENABLED=1 — an explicit opt-in that
# startup already validates (it requires a real RESTAMP_GOOGLE_CLIENT_ID and
# refuses Google dev mode in production). Default: disabled everywhere,
# including production (render.yaml does not set it). The check runs as a
# route-level dependency, i.e. BEFORE authentication, Google token
# verification or any database access, so the refusal is identical for every
# caller and reveals nothing. Existing google rows in auth_identities are
# left untouched (no deletion); they simply cannot be used to sign in.
GOOGLE_SIGNIN_DISABLED = "Google sign-in is not available. Sign in with your phone number and OTP."


def require_google_signin_enabled() -> None:
    if not settings.GOOGLE_ENABLED:
        raise HTTPException(status_code=status.HTTP_501_NOT_IMPLEMENTED, detail=GOOGLE_SIGNIN_DISABLED)


@router.post("/google", response_model=schemas.TokenOut, dependencies=[Depends(require_google_signin_enabled)])
def google_auth(body: schemas.GoogleAuthIn, request: Request, db: Session = Depends(get_db)):
    subject = google_svc.get_verifier().verify(body.id_token)
    user = users_roles.find_user_by_identity(db, "google", subject)
    if user is None:
        # Deliberately no user creation: unknown Google identity cannot sign in.
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="GOOGLE_UNKNOWN"
        )
    return _token_for(db, user.id, request=request)


def _me_out(db: Session, user) -> schemas.MeOut:
    return users_roles.build_me_out(db, user)


@router.post("/google/link", response_model=schemas.MeOut, dependencies=[Depends(require_google_signin_enabled)])
def google_link(
    body: schemas.GoogleAuthIn,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
    amr: str | None = Depends(get_session_amr),
):
    """Link the caller's account to a Google identity.

    The user_id comes exclusively from the Bearer session JWT (never the
    body). The Google ID token is verified exactly like /auth/google
    (fail-closed 401; the token itself is never logged or stored — only the
    verified `sub` is persisted). Unknown-subject login via /auth/google is
    untouched (still 404); cross-user links surface the service 409.

    A fixed-OTP session (amr=fixed_otp) is refused with 403 BEFORE the
    Google token is verified: otherwise anyone using the published code
    could attach their own Google account to someone else's phone account
    and keep access after the fixed OTP is switched off.
    """
    if is_fixed_otp_session(amr):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden")
    subject = google_svc.get_verifier().verify(body.id_token)
    users_roles.link_identity(db, user.id, "google", subject, verified_by="google")
    db.commit()
    return _me_out(db, user)


@router.get("/me", response_model=schemas.MeOut)
def me(db: Session = Depends(get_db), user=Depends(get_current_user)):
    return _me_out(db, user)


@router.post("/complete-registration", response_model=schemas.MeOut)
def complete_registration(
    body: schemas.CompleteRegistrationIn,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    """Complete first-time onboarding with required name, optional email, and
    the single selected initial role (BUYER, OWNER, or DEALER/BROKER)."""
    updated = users_roles.complete_registration(
        db,
        user.id,
        display_name=body.display_name,
        role=body.role,
        email=body.email,
        phone=body.phone,
    )
    db.commit()
    db.refresh(updated)
    return _me_out(db, updated)


@router.post("/refresh", response_model=schemas.TokenOut)
def refresh_access_token(
    body: schemas.RefreshTokenIn,
    request: Request,
    db: Session = Depends(get_db),
):
    """Exchange a valid refresh token for a fresh access token and rotated refresh token.

    - Hashes the opaque refresh token and matches `refresh_tokens.token_hash`.
    - Validates expiry, revocation state, and active user status.
    - Atomically revokes the presented token and issues a new token + new JTI.
    - Rejects expired, revoked, unknown, or replayed tokens with 401.
    """
    ip, ua = _client_meta(request)
    user_id, new_refresh_token, _ = rotate_refresh_token(
        db,
        body.refresh_token,
        ip_address=ip,
        user_agent=ua,
    )
    if demo_otp_enabled() and not users_roles.is_admin(db, user_id):
        amr = DEMO_OTP_AMR
    elif fixed_otp_in_production() and not users_roles.is_admin(db, user_id):
        amr = FIXED_OTP_AMR
    else:
        amr = None
    out = _token_for(
        db,
        user_id,
        amr=amr,
        refresh_token=new_refresh_token,
    )
    db.commit()
    return out


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    """Server-side invalidate the refresh token session for the current user.

    - Revokes ALL valid refresh tokens associated with the authenticated user.
    - Idempotent: if tokens are already revoked, no error is raised.
    - After this call, the client must discard its credentials; any subsequent
      refresh attempt is rejected with 401.
    """
    revoke_user_refresh_tokens(db, user.id)
    db.commit()


@router.post("/close-account", status_code=status.HTTP_204_NO_CONTENT)
def close_account(
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    """Non-destructively close the authenticated user's account.

    - Sets the user's status to ``closed``, preventing future authentication.
    - Preserves ALL account data: property listings, enquiries, conversations,
      messages, site visits, verification records, contact credits, subscriptions,
      payment records, audit logs, and dealer locality entitlements.
    - Idempotent: closing an already-closed account is a no-op.
    - Auditable: the status change is recorded in the user row.
    - Does NOT cancel subscriptions, issue refunds, or delete any records.

    Returns 204 No Content on success. If the account is already closed,
    returns 204 without error (idempotent).
    """
    from ..models import User

    # Only transition from active to closed; if already closed, it is idempotent.
    if user.status == "active":
        user.status = "closed"
        db.add(AuditLog(
            user_id=user.id,
            action="ACCOUNT_CLOSED",
            entity=f"user:{user.id}",
            before_json={"status": "active"},
            after_json={"status": "closed"},
            created_at=datetime.now(timezone.utc),
        ))
        db.commit()
    elif user.status == "closed":
        # Idempotent: already closed, no error.
        db.commit()
    else:
        # User is suspended or otherwise disabled; still idempotent —
        # nothing to do for "close" operation.
        db.commit()
