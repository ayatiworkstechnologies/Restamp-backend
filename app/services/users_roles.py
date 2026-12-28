"""RESTAMP Phase 4 — user/role/admin foundation over the existing 28-table schema.

Business rules enforced here (never in the frontend):
- Roles are exactly BUYER / OWNER / BROKER (+ ADMIN via the separate admin_accounts table).
- One account holds exactly ONE current role, so Owner+Broker simultaneity is
  structurally impossible; switching roles appends role_history, never deletes.
- Owner -> Buyer (or any switch) never deletes physical_properties / listings /
  verifications / media / enquiries rows: this service performs zero deletes.
- Switching back to Owner restores management because ownership checks read the
  authoritative user_id columns, which role switches never touch.
- ADMIN is never assignable through role switching or public registration; only
  grant_admin() (itself gated behind the admin-only endpoint) creates it.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from fastapi import HTTPException, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..config import DEALER_UNAVAILABLE_MESSAGE, dealer_enabled
from ..models import (
    AdminAccount,
    AuthIdentity,
    ContactCreditLedger,
    Plan,
    RoleHistory,
    Subscription,
    User,
    UserCurrentRole,
    UserRole,
)

USER_ROLES = ("BUYER", "OWNER", "BROKER")
log = logging.getLogger("restamp.users_roles")
BUYER_FREE_PLAN_CODE = "RESTAMP_BUYER_FREE"
PHONE_ALREADY_REGISTERED_CODE = "PHONE_ALREADY_REGISTERED"
PHONE_ALREADY_REGISTERED_MESSAGE = (
    "This phone number is already associated with an account. Please log in using your existing account."
)


def is_profile_completed(user: User | None, db: Session | None = None) -> bool:
    """True once the user has saved a real name and (for email logins) a phone identity."""
    if user is None:
        return False
    name = (user.display_name or "").strip()
    if not name or name.startswith("+"):
        return False
    if db is not None:
        identities = {
            r[0]
            for r in db.query(AuthIdentity.provider)
            .filter(AuthIdentity.user_id == user.id)
            .all()
        }
        if "email" in identities and "phone" not in identities:
            return False
    return True


def normalize_registration_role(role: str | None) -> str:
    """Normalize client registration role names (DEALER alias -> BROKER).

    When DEALER_ENABLED is false, new DEALER/BROKER registrations are rejected
    with HTTP 422 while existing Dealer accounts remain untouched.
    """
    v = (role or "").strip().upper()
    if v == "DEALER":
        v = "BROKER"
    if v == "BROKER" and not dealer_enabled():
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "code": "DEALER_UNAVAILABLE",
                "message": DEALER_UNAVAILABLE_MESSAGE,
            },
        )
    if v not in USER_ROLES:
        allowed = "BUYER, OWNER, or DEALER" if dealer_enabled() else "BUYER or OWNER"
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Role must be {allowed}",
        )
    return v


def grant_role(db: Session, user_id: int, role: str, *, source: str = "SYSTEM") -> None:
    """Idempotently record an independent role grant for `user_id`.

    If a provisional legacy `source="REGISTRATION"` row exists and a real
    entitlement grant arrives (`source != "REGISTRATION"`), upgrade the row's
    source in place so `get_available_roles()` recognizes the entitlement
    without creating a duplicate record.
    """
    if role not in USER_ROLES:
        return
    existing = (
        db.query(UserRole)
        .filter(UserRole.user_id == user_id, UserRole.role == role)
        .first()
    )
    if existing is not None:
        if existing.source == "REGISTRATION" and source != "REGISTRATION":
            existing.source = source[:32]
            db.flush()
        return
    db.flush()
    sp = db.begin_nested()
    db.add(UserRole(user_id=user_id, role=role, source=source[:32]))
    try:
        db.flush()
    except IntegrityError:
        sp.rollback()
        return
    sp.commit()


def get_available_roles(db: Session, user_id: int) -> list[str]:
    """Authoritative entitled roles the account holds for login routing and Switch Role.

    Entitlements come ONLY from:
    - persisted `user_roles` grants excluding provisional `REGISTRATION` rows
      (covers BACKFILL for existing accounts, PAYMENT, SUBSCRIPTION, TRIAL, ADMIN),
    - `users.poster_type` (OWNER/BROKER, set only by backfill/payment/admin activation),
    - ACTIVE/EXPIRED paid subscriptions (excluding RESTAMP_BUYER_FREE), and
    - ContactCreditLedger purchases (which grant BUYER).

    Selecting a role during onboarding NEVER grants an entitlement. App mode
    switches alone never grant new roles, and unentitled new users receive `[]`.
    """
    user = db.get(User, user_id)
    if user is None:
        return []

    roles: set[str] = set()
    persisted_roles = (
        db.query(UserRole.role)
        .filter(
            UserRole.user_id == user_id,
            UserRole.role.in_(USER_ROLES),
            UserRole.source != "REGISTRATION",
        )
        .all()
    )
    for (persisted_role,) in persisted_roles:
        if persisted_role in USER_ROLES:
            roles.add(persisted_role)

    if user.poster_type in ("OWNER", "BROKER"):
        roles.add(user.poster_type)

    sub_roles = (
        db.query(Plan.role)
        .join(Subscription, Subscription.plan_id == Plan.id)
        .filter(
            Subscription.user_id == user_id,
            Subscription.status.in_(("ACTIVE", "EXPIRED")),
            Plan.role.in_(USER_ROLES),
            Plan.code != BUYER_FREE_PLAN_CODE,
        )
        .distinct()
        .all()
    )
    for (sub_role,) in sub_roles:
        if sub_role in USER_ROLES:
            roles.add(sub_role)

    has_credit_purchase = (
        db.query(ContactCreditLedger.id)
        .filter(
            ContactCreditLedger.user_id == user_id,
            ContactCreditLedger.entry_type == "PURCHASE",
        )
        .first()
        is not None
    )
    if has_credit_purchase:
        roles.add("BUYER")

    return [r for r in USER_ROLES if r in roles]


def get_pending_role(db: Session, user_id: int) -> str | None:
    """Return the selected/pending onboarding role when the account has no
    purchased role entitlement yet, otherwise None."""
    if get_available_roles(db, user_id):
        return None
    latest = (
        db.query(RoleHistory.role)
        .filter(RoleHistory.user_id == user_id)
        .order_by(RoleHistory.id.desc())
        .first()
    )
    if latest and latest[0] in USER_ROLES:
        return latest[0]
    return None


def resolve_effective_active_role(db: Session, user: User, avail: list[str] | None = None) -> str | None:
    """Return the active role ONLY when it is genuinely entitled on this account."""
    entitled = get_available_roles(db, user.id) if avail is None else avail
    if not entitled:
        return None
    cur = get_current_role(db, user.id)
    if cur in entitled:
        return cur
    if user.poster_type in entitled:
        return user.poster_type
    return entitled[0]


def complete_registration(
    db: Session,
    user_id: int,
    display_name: str,
    role: str | None = None,
    email: str | None = None,
    phone: str | None = None,
) -> User:
    """Complete first-time onboarding atomically: required name, optional email
    (on phone login) or mandatory phone (on email login).

    Every newly registered user automatically receives both BUYER and OWNER
    roles with BUYER as the default active role, plus independently activated
    Free Plans for both roles (never overriding an existing paid plan or
    creating duplicate active subscriptions). Role selection is no longer
    required; explicit DEALER/BROKER values remain rejected while Dealer is
    disabled. Never permitted twice after profile completion.
    """
    user = db.query(User).filter(User.id == user_id).with_for_update().first()
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    if is_profile_completed(user, db):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Registration is already completed",
        )
    identities = db.query(AuthIdentity).filter(AuthIdentity.user_id == user_id).all()
    has_phone = any(i.provider == "phone" for i in identities)
    email_ident = next((i for i in identities if i.provider == "email"), None)

    cleaned_phone = phone.strip().replace(" ", "") if phone else ""
    if email_ident is not None and not has_phone:
        if not cleaned_phone:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Phone number is required",
            )
        existing_phone = (
            db.query(AuthIdentity)
            .filter(AuthIdentity.provider == "phone", AuthIdentity.provider_identifier == cleaned_phone)
            .first()
        )
        if existing_phone is not None and existing_phone.user_id != user_id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": PHONE_ALREADY_REGISTERED_CODE,
                    "message": PHONE_ALREADY_REGISTERED_MESSAGE,
                },
            )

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
    if role is not None:
        normalize_registration_role(role)
    user.display_name = cleaned_name
    if email_ident is not None:
        user.email = email_ident.provider_identifier
    elif email is not None:
        cleaned_email = email.strip()
        user.email = cleaned_email if cleaned_email else None

    if not has_phone and cleaned_phone:
        try:
            link_identity(db, user.id, "phone", cleaned_phone, verified_by="onboarding")
        except HTTPException as exc:
            if exc.status_code == status.HTTP_409_CONFLICT:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "code": PHONE_ALREADY_REGISTERED_CODE,
                        "message": PHONE_ALREADY_REGISTERED_MESSAGE,
                    },
                )
            raise

    # Every new registration automatically receives both BUYER and OWNER roles
    # independently, with BUYER as the default active role.
    grant_role(db, user_id, "BUYER", source="REGISTRATION_DEFAULT")
    grant_role(db, user_id, "OWNER", source="REGISTRATION_DEFAULT")
    if user.poster_type is None:
        user.poster_type = "OWNER"
    current = db.get(UserCurrentRole, user_id)
    if current is None:
        db.add(UserCurrentRole(user_id=user_id, role="BUYER"))
    else:
        current.role = "BUYER"
    db.add(RoleHistory(user_id=user_id, role="BUYER"))
    db.flush()

    from . import subscriptions as sub_svc

    sub_svc.activate_default_free_plans(db, user_id)
    db.flush()
    if user.email:
        from . import email as email_svc

        if email_svc.delivery_available():
            try:
                with db.begin_nested():
                    existing_email = email_svc._row(db, int(user.id))
                    if existing_email is None:
                        email_svc.set_email(db, int(user.id), user.email)
                    elif existing_email.verified_at is not None and existing_email.email == email_svc.normalize_email(user.email):
                        email_svc.enqueue_welcome_email(db, int(user.id))
            except Exception as exc:
                log.warning(
                    "welcome_email_enqueue_failed user_id=%s error_type=%s",
                    user_id,
                    exc.__class__.__name__,
                )
    return user


def reconcile_user_dual_roles(db: Session, user_id: int) -> dict:
    """Safe, idempotent login-time reconciliation for existing active accounts.

    Rules:
    - Skips inactive, admin, BROKER (Dealer), and orphaned (no AuthIdentity) users.
    - Grants BUYER and OWNER via grant_role() (upgrades legacy source="REGISTRATION"
      rows in place without creating duplicates).
    - Sets poster_type='OWNER' only when unset.
    - Preserves any existing valid active role; defaults to BUYER only if missing/invalid.
    - Activates missing default free plans independently via savepoints; never
      overwrites paid subscriptions, never resets consumed allowances, and never
      raises to break an otherwise successful login.
    - Emits structured, PII-free logs only.
    """
    outcome = {
        "reconciled": False,
        "skipped_reason": None,
        "granted_roles": [],
        "free_plans": {"BUYER": None, "OWNER": None},
    }
    user = db.query(User).filter(User.id == user_id).with_for_update().first()
    if user is None:
        outcome["skipped_reason"] = "user_not_found"
        return outcome
    if user.status != "active":
        outcome["skipped_reason"] = "user_not_active"
        return outcome
    if is_admin(db, user_id):
        outcome["skipped_reason"] = "admin_account"
        return outcome
    has_identity = (
        db.query(AuthIdentity.id).filter(AuthIdentity.user_id == user_id).first() is not None
    )
    if not has_identity:
        outcome["skipped_reason"] = "orphaned_no_auth_identities"
        return outcome
    if user.poster_type == "BROKER":
        outcome["skipped_reason"] = "broker_poster_type"
        return outcome

    before_avail = set(get_available_roles(db, user_id))
    grant_role(db, user_id, "BUYER", source="LOGIN_RECONCILE")
    grant_role(db, user_id, "OWNER", source="LOGIN_RECONCILE")
    after_avail = set(get_available_roles(db, user_id))
    outcome["granted_roles"] = sorted(after_avail - before_avail)

    if user.poster_type is None:
        user.poster_type = "OWNER"
        db.flush()

    cur_row = db.get(UserCurrentRole, user_id)
    if cur_row is None or cur_row.role not in USER_ROLES or cur_row.role not in after_avail:
        target = "OWNER" if (cur_row is not None and cur_row.role == "OWNER" and "OWNER" in after_avail) else "BUYER"
        if cur_row is None:
            db.add(UserCurrentRole(user_id=user_id, role=target))
        else:
            cur_row.role = target
        db.add(RoleHistory(user_id=user_id, role=target))
        db.flush()

    from . import subscriptions as sub_svc

    sp = db.begin_nested()
    try:
        outcome["free_plans"] = sub_svc.activate_default_free_plans(db, user_id)
        sp.commit()
    except Exception as exc:
        sp.rollback()
        log.error(
            "login_reconcile_free_plans_failed user_id=%s error_type=%s",
            user_id,
            exc.__class__.__name__,
        )

    outcome["reconciled"] = True
    if outcome["granted_roles"]:
        log.info(
            "login_reconcile_roles_granted user_id=%s granted=%s",
            user_id,
            ",".join(outcome["granted_roles"]),
        )
    return outcome


def create_user(
    db: Session, display_name: str, avatar_url: str | None = None, poster_type: str | None = None
) -> User:
    """Create the ONE canonical account without granting any unpaid role.

    Optional `poster_type` (OWNER/BROKER) is stored only as a pending role
    hint in `role_history` — never in `poster_type`, `user_roles`, or
    `user_current_role` until payment or admin activation grants it."""
    if poster_type not in (None, "OWNER", "BROKER"):
        raise ValueError("invalid poster_type")
    user = User(display_name=display_name, avatar_url=avatar_url, status="active", poster_type=None)
    db.add(user)
    db.flush()  # assign id without committing (caller owns the transaction)
    if poster_type in ("OWNER", "BROKER"):
        db.add(RoleHistory(user_id=user.id, role=poster_type))
    return user


def get_user(db: Session, user_id: int) -> User:
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    return user


def update_user_display_name(db: Session, user_id: int, display_name: str) -> User:
    cleaned = display_name.strip()
    if not cleaned:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="display_name cannot be empty or whitespace-only",
        )
    if len(cleaned) > 255:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="display_name cannot exceed 255 characters",
        )
    user = get_user(db, user_id)
    user.display_name = cleaned
    db.flush()
    return user


def build_me_out(db: Session, user: User):
    """Build the canonical MeOut response for GET /auth/me, /auth/complete-registration, and PATCH /users/me."""
    from .. import schemas
    from . import capabilities, email as email_svc, user_locations as user_locations_svc

    identities = db.query(AuthIdentity).filter(AuthIdentity.user_id == user.id).all()
    providers = [r.provider for r in identities]
    phone = next((r.provider_identifier for r in identities if r.provider == "phone"), None)
    email_state = email_svc.get_status(db, int(user.id))
    resolved_email = email_state["email"] if email_state["email"] is not None else user.email
    avail = get_available_roles(db, user.id)
    effective_role = resolve_effective_active_role(db, user, avail)
    pending_role = get_pending_role(db, user.id)
    saved_location = user_locations_svc.get_user_location(db, int(user.id))
    return schemas.MeOut(
        id=user.id,
        display_name=user.display_name,
        phone=phone,
        email=resolved_email,
        email_verified=bool(email_state["verified"]),
        role=effective_role,
        providers=providers,
        is_admin=is_admin(db, user.id),
        profile_completed=is_profile_completed(user, db),
        available_roles=avail,
        capabilities=capabilities.capabilities(db, user.id),
        pending_role=pending_role,
        owner_payment_prompt_seen_at=user.owner_payment_prompt_seen_at,
        dealer_payment_prompt_seen_at=user.dealer_payment_prompt_seen_at,
        saved_location=saved_location,
    )


def mark_first_login_complete(db: Session, user_id: int, role: str) -> User:
    """Record persistent one-way first-time payment-page visibility for OWNER or BROKER.

    Idempotent: sets the timestamp only when NULL; never resets an existing
    timestamp and never alters the other role's marker, RoleHistory, or payments.
    Verifies the user holds authorization for `role` in `get_available_roles`.
    """
    if role not in ("OWNER", "BROKER"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="role must be OWNER or BROKER",
        )
    user = db.query(User).filter(User.id == user_id).with_for_update().first()
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    avail = get_available_roles(db, user_id)
    pending = get_pending_role(db, user_id)
    if role not in avail and role != pending:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Not authorized for {role} role",
        )
    now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
    if role == "OWNER":
        if user.owner_payment_prompt_seen_at is None:
            user.owner_payment_prompt_seen_at = now
    elif user.dealer_payment_prompt_seen_at is None:
        user.dealer_payment_prompt_seen_at = now
    db.flush()
    return user


def get_current_role(db: Session, user_id: int) -> str | None:
    row = db.get(UserCurrentRole, user_id)
    return row.role if row else None


def list_role_history(db: Session, user_id: int) -> list[RoleHistory]:
    get_user(db, user_id)  # 404 if unknown
    return (
        db.query(RoleHistory)
        .filter(RoleHistory.user_id == user_id)
        .order_by(RoleHistory.id)
        .all()
    )


from sqlalchemy.dialects.mysql import insert as mysql_insert


def set_current_role(db: Session, user_id: int, role: str) -> str:
    """Switch active role only among roles the account is entitled to hold.

    Idempotent and concurrency-safe: uses MySQL INSERT ... ON DUPLICATE KEY UPDATE
    so repeated or parallel calls within the same or concurrent transactions
    never raise Duplicate entry for key user_current_role.PRIMARY.
    """
    if role not in USER_ROLES:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Unknown role")
    get_user(db, user_id)
    avail = get_available_roles(db, user_id)
    if role not in avail:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"{role} role requires an active plan or purchase first",
        )
    current = db.get(UserCurrentRole, user_id)
    if current is None:
        db.flush()
        db.execute(
            mysql_insert(UserCurrentRole)
            .values(user_id=user_id, role=role)
            .on_duplicate_key_update(role=role)
        )
        db.flush()
        refreshed = (
            db.query(UserCurrentRole)
            .filter(UserCurrentRole.user_id == user_id)
            .populate_existing()
            .first()
        )
        if refreshed is not None:
            refreshed.role = role
    else:
        current.role = role
        db.flush()
    db.add(RoleHistory(user_id=user_id, role=role))
    return role


def is_admin(db: Session, user_id: int) -> bool:
    return db.get(AdminAccount, user_id) is not None


def get_admin_role(db: Session, user_id: int) -> str | None:
    """The caller's admin_role, or None when the user is not an admin."""
    link = db.get(AdminAccount, user_id)
    return link.admin_role if link is not None else None


def grant_admin(db: Session, user_id: int, admin_role: str = "ADMIN") -> None:
    """Create the admin link. No public flow calls this — only the admin-only endpoint.

    A concurrent duplicate grant fails the flush with a duplicate-key
    IntegrityError. Handle it with a savepoint, never a whole-transaction
    ``db.rollback()``: only the one conflicting insert is reverted, so the
    caller's transaction — and any earlier uncommitted work in it — survives.
    """
    get_user(db, user_id)
    if db.get(AdminAccount, user_id) is None:
        # Materialize caller work first: Session.begin_nested() itself
        # performs an autoflush, and pending state must be flushed before
        # savepoint entry so that the savepoint's rollback scope is exactly
        # the one insert below.
        db.flush()
        link = AdminAccount(user_id=user_id, admin_role=admin_role)
        sp = db.begin_nested()
        db.add(link)
        try:
            db.flush()
        except IntegrityError:
            sp.rollback()
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Already admin")
        sp.commit()


def find_user_by_identity(db: Session, provider: str, identifier: str) -> User | None:
    row = (
        db.query(AuthIdentity)
        .filter(AuthIdentity.provider == provider, AuthIdentity.provider_identifier == identifier)
        .first()
    )
    return db.get(User, row.user_id) if row else None


def link_identity(
    db: Session,
    user_id: int,
    provider: str,
    identifier: str,
    verified_by: str | None = None,
) -> AuthIdentity:
    """Attach a provider identity; UNIQUE(user_id, provider) keeps one identity per provider."""
    get_user(db, user_id)
    existing = (
        db.query(AuthIdentity)
        .filter(AuthIdentity.provider == provider, AuthIdentity.provider_identifier == identifier)
        .first()
    )
    if existing is not None:
        if existing.user_id != user_id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail="Identity belongs to another user"
            )
        return existing
    # Savepoint BEFORE adding the row: Session.begin_nested() autoflushes
    # whatever is pending, so it must open on a clean pending-set (the
    # queries above already materialized the caller's work); the new row is
    # then added and flushed strictly inside the savepoint.
    sp = db.begin_nested()
    row = AuthIdentity(
        user_id=user_id,
        provider=provider,
        provider_identifier=identifier,
        verified_by=verified_by,
    )
    db.add(row)
    try:
        db.flush()
    except IntegrityError:
        # Savepoint rollback only (never db.rollback()): the conflicting
        # identity insert is reverted while the caller's transaction — and
        # any earlier uncommitted work in it — is preserved. SQLAlchemy
        # removes the row (added within the savepoint) from the session as
        # part of the rollback, so later autoflushes never retry it.
        sp.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="Identity already linked"
        )
    sp.commit()
    return row
