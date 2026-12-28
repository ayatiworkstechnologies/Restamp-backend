"""RESTAMP account capabilities (backend-authoritative).

Model (Phase 1):
- Buyer capability: every active account, in every app mode. Buyer endpoints
  never depend on the current mode.
- Poster capability: users.poster_type = OWNER or BROKER (Dealer), mutually
  exclusive, NULL = Buyer only. It is set ONLY by:
    * registration (the declared account type of a brand-new account), or
    * the first Owner/Dealer plan activation (claim_poster_type, called from
      every activation path: payment, admin assignment, bypass, simulated,
      agent trial).
  It is NEVER set or changed by a mode switch or by any client-supplied
  field on an existing account. Changing an existing poster type is refused
  (409 POSTER_TYPE_CONFLICT); the Owner<->Dealer conversion process is a
  pending business decision and is not implemented.
- Poster plan state: derived at read time from the subscriptions table
  (ACTIVE, not suspended, not past end_date) for the poster type's role.
  The poster type alone grants no posting right.
- Posting (Phase 2, ensure_can_post): restricted listing operations need the
  poster type of the current mode AND a current, NON-TRIAL plan of that type
  (a Dealer free trial is never a posting plan). Otherwise 402
  POSTER_PLAN_REQUIRED. Reading listings, leads, visits and history never
  needs a plan. Expiry never unpublishes or deletes anything.
- Conversion (Phase 2, convert_poster_type): admin-only, audited, refused
  while a subscription of the current poster type is still active; it never
  cancels, refunds or transfers subscriptions and never touches listings.
  Dealer -> Owner disables the live locality grants (history kept).
- user_current_role stays as the app MODE (UI/API compatibility). Switching
  to BUYER is always allowed; switching to the other poster type's mode is
  refused. A NULL poster type may enter OWNER/BROKER mode (to browse plans
  and buy one); the mode grants nothing by itself.

Nothing here deletes or rewrites listings, subscriptions, payments or history.
"""
from __future__ import annotations

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from datetime import datetime, timezone

from ..config import free_owner_posting_limit
from ..models import (
    AuditLog,
    BrokerPostcodeAccessCurrent,
    BrokerPostcodeAccessHistory,
    Payment,
    Plan,
    RoleHistory,
    Subscription,
    User,
    UserCurrentRole,
)
from . import free_allowances, users_roles

POSTER_TYPES = ("OWNER", "BROKER")
POSTER_TYPE_CONFLICT = "POSTER_TYPE_CONFLICT"
POSTER_PLAN_REQUIRED = "POSTER_PLAN_REQUIRED"
_LABEL = {"OWNER": "Owner", "BROKER": "Dealer"}
# A Dealer free trial is never a posting plan (approved Phase 2 decision).
TRIAL_PLAN_CODES = ("RESTAMP_AGENT_TRIAL",)
TRIAL_PROVIDERS = ("FREE_TRIAL",)


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def is_trial(db: Session, sub: Subscription, plan: Plan) -> bool:
    if plan.code in TRIAL_PLAN_CODES or sub.source == "TRIAL":
        return True
    payment = db.get(Payment, sub.payment_id) if sub.payment_id else None
    return payment is not None and payment.provider in TRIAL_PROVIDERS


def normalize_account_type(value: str | None) -> str | None:
    """Registration account type -> poster type. DEALER is an alias of BROKER."""
    if value is None:
        return None
    v = value.upper()
    if v == "DEALER":
        v = "BROKER"
    return v if v in POSTER_TYPES else None


def _conflict(current: str, requested: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={
            "code": POSTER_TYPE_CONFLICT,
            "message": (
                f"This account is registered as {_LABEL[current]}. "
                f"{_LABEL[requested]} features are not available on it."
            ),
            "poster_type": current,
        },
    )


def get_poster_type(db: Session, user_id: int) -> str | None:
    user = db.get(User, user_id)
    return user.poster_type if user is not None else None


def ensure_compatible(db: Session, user_id: int, role: str) -> None:
    """Owner and Dealer capabilities may coexist on the same account."""
    return None


def claim_poster_type(db: Session, user_id: int, role: str) -> None:
    """Record poster_type when unset (OWNER or BROKER) and grant the role in
    user_roles. Does not block acquiring the other poster role via its own
    subscription."""
    if role not in POSTER_TYPES:
        return
    user = db.query(User).filter(User.id == user_id).with_for_update().first()
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    if user.poster_type is None:
        user.poster_type = role
        db.flush()
    users_roles.grant_role(db, user_id, role, source="SUBSCRIPTION")


def try_claim(db: Session, user_id: int, role: str) -> bool:
    """Ensure poster_type is recorded if unset; Owner and Dealer coexist cleanly."""
    claim_poster_type(db, user_id, role)
    return True


def _posting_plan(db: Session, user_id: int, poster_type: str):
    """(sub, plan, trial) of the current plan of `poster_type`, or None."""
    from . import subscriptions as sub_svc

    cur = sub_svc.current(db, user_id, poster_type)
    if cur is None:
        return None
    sub, plan = cur
    return sub, plan, is_trial(db, sub, plan)


def _has_owner_subscription_history(db: Session, user_id: int) -> bool:
    """True when the account has ever held an OWNER subscription (active or ended)."""
    return (
        db.query(Subscription.id)
        .join(Plan, Plan.id == Subscription.plan_id)
        .filter(
            Subscription.user_id == user_id,
            Plan.role == "OWNER",
        )
        .first()
        is not None
    )


def free_owner_allowance(db: Session, user_id: int) -> int:
    """Admin-configured free posting limit for an eligible OWNER account, else 0.

    Applies to existing and new accounts with poster_type='OWNER' that do NOT
    currently hold an active non-trial paid OWNER subscription. Owners with
    expired/cancelled subscriptions regain eligibility up to the configured
    allowance minus their previously consumed free posts.

    Precedence:
    1. Admin-configured `RESTAMP_OWNER_FREE` row in `plans` (authoritative once
       present; if paused/hidden/archived or listing_limit=0, returns 0).
    2. Existing Admin-configured `free_plan_allowances` row for `OWNER`.
    3. `RESTAMP_FREE_OWNER_POSTING_LIMIT` env var fallback ONLY when neither DB row exists.
    4. Default `free_plan_allowances` seed (3).
    """
    if get_poster_type(db, user_id) != "OWNER" and "OWNER" not in users_roles.get_available_roles(db, user_id):
        return 0
    found = _posting_plan(db, user_id, "OWNER")
    if found is not None and not found[2] and found[1].code != "RESTAMP_OWNER_FREE":
        return 0
    free_plan = db.query(Plan).filter(Plan.code == "RESTAMP_OWNER_FREE").first()
    if free_plan is not None:
        if free_plan.archived_at is not None or free_plan.status != "ACTIVE" or not free_plan.visible:
            return 0
        if free_plan.listing_limit is None or free_plan.listing_limit < 0:
            return 0
        return max(0, int(free_plan.listing_limit))
    from ..models import FreePlanAllowance
    fa_row = db.get(FreePlanAllowance, "OWNER")
    if fa_row is not None:
        return max(0, int(fa_row.allowance_limit))
    env_limit = free_owner_posting_limit()
    if env_limit > 0:
        return env_limit
    return free_allowances.get_allowance(db, "OWNER")


def ensure_can_post(db: Session, user_id: int) -> None:
    """402 POSTER_PLAN_REQUIRED unless the caller is in OWNER mode with an
    active, non-trial OWNER plan (or within the temporary free-Owner testing
    allowance). Only Owners can create/manage posted properties; Dealers and
    Buyers must hold active Owner access."""
    mode = users_roles.get_current_role(db, user_id)
    poster_type = get_poster_type(db, user_id)
    found = _posting_plan(db, user_id, "OWNER")
    if mode == "OWNER" and found is not None and not found[2]:
        return
    if mode == "OWNER" and free_owner_allowance(db, user_id) > 0:
        return
    has_owner = "OWNER" in users_roles.get_available_roles(db, user_id)
    if found is None:
        status_ = "INACTIVE" if (poster_type == "OWNER" or has_owner) else "NONE"
    elif found[2]:
        status_ = "TRIAL"
    else:
        status_ = "INACTIVE"
    raise HTTPException(
        status_code=status.HTTP_402_PAYMENT_REQUIRED,
        detail={
            "code": POSTER_PLAN_REQUIRED,
            "message": (
                "An active paid Owner plan is required to post or change properties. "
                "Your existing properties, leads and visits stay available."
            ),
            "poster_type": poster_type,
            "poster_plan_status": status_,
        },
    )


def _has_active_poster_subscription(db: Session, user_id: int, poster_type: str) -> bool:
    """Any ACTIVE (incl. suspended or trial) unexpired subscription of the type."""
    now = _now()
    return (
        db.query(Subscription.id)
        .join(Plan, Plan.id == Subscription.plan_id)
        .filter(
            Subscription.user_id == user_id,
            Subscription.status == "ACTIVE",
            Plan.role == poster_type,
            (Subscription.end_date.is_(None)) | (Subscription.end_date > now),
        )
        .first()
        is not None
    )


def convert_poster_type(db: Session, admin_id: int, user_id: int, new_type: str, reason: str) -> dict:
    """Admin-only Owner <-> Dealer conversion (approved Phase 2 process).

    - 422 without a reason or for an unknown type; 404 unknown user.
    - 409 when the account already has that type, has no poster type, or
      still has an ACTIVE (unexpired, incl. trial/suspended) subscription of
      its current poster type. Nothing is cancelled, refunded or transferred.
    - Only users.poster_type changes; listings, media, verifications, leads,
      messages, visits, payments and subscription history are untouched.
    - Dealer -> Owner: live locality grants are removed from the current
      table and their history rows marked REVOKED (records kept, no credit).
    - A mode equal to the old type is reset to BUYER (role_history appended).
    - One audit_logs row: admin id, user id, old/new type, reason, time.
    """
    reason = (reason or "").strip()
    if not reason:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="A reason is required")
    if new_type not in POSTER_TYPES:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Unknown poster type")
    user = db.query(User).filter(User.id == user_id).with_for_update().first()
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    old = user.poster_type
    if old is None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail="This account has no poster type to convert")
    if old == new_type:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail=f"This account is already a {_LABEL[new_type]}")
    if _has_active_poster_subscription(db, user_id, old):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"The current {_LABEL[old]} subscription is still active. It must end before conversion.",
        )
    now = _now()
    revoked: list[int] = []
    if old == "BROKER":
        revoked = sorted(int(r[0]) for r in db.query(BrokerPostcodeAccessCurrent.postcode_id)
                         .filter(BrokerPostcodeAccessCurrent.broker_user_id == user_id).with_for_update().all())
        if revoked:
            db.query(BrokerPostcodeAccessCurrent).filter(
                BrokerPostcodeAccessCurrent.broker_user_id == user_id
            ).delete(synchronize_session=False)
        db.query(BrokerPostcodeAccessHistory).filter(
            BrokerPostcodeAccessHistory.broker_user_id == user_id,
            BrokerPostcodeAccessHistory.status == "ACTIVE",
        ).update({BrokerPostcodeAccessHistory.status: "REVOKED",
                  BrokerPostcodeAccessHistory.revoked_at: now,
                  BrokerPostcodeAccessHistory.revoked_by: admin_id}, synchronize_session=False)
    user.poster_type = new_type
    users_roles.grant_role(db, user_id, new_type, source="ADMIN")
    mode_row = db.get(UserCurrentRole, user_id)
    mode_reset = mode_row is not None and mode_row.role == old
    if mode_reset:
        mode_row.role = "BUYER"
        db.add(RoleHistory(user_id=user_id, role="BUYER"))
    db.add(AuditLog(
        user_id=admin_id, action="POSTER_TYPE_CONVERTED", entity=f"user:{user_id}",
        before_json={"user_id": user_id, "poster_type": old},
        after_json={"user_id": user_id, "poster_type": new_type, "reason": reason[:500],
                    "converted_at": now.isoformat(), "revoked_postcode_ids": revoked,
                    "mode_reset_to_buyer": mode_reset},
        created_at=now,
    ))
    db.flush()
    return {"user_id": user_id, "old_poster_type": old, "new_poster_type": new_type,
            "reason": reason[:500], "converted_at": now, "converted_by": admin_id,
            "revoked_locality_grants": len(revoked)}


def switch_mode(db: Session, user_id: int, mode: str) -> str:
    """Change the app mode (user_current_role) without granting anything."""
    return users_roles.set_current_role(db, user_id, mode)


def capabilities(db: Session, user_id: int) -> dict:
    """The account's capabilities as the backend enforces them."""
    user = db.get(User, user_id)
    poster_type = user.poster_type if user is not None else None
    avail = users_roles.get_available_roles(db, user_id)
    pending_role = users_roles.get_pending_role(db, user_id)
    active_mode = users_roles.resolve_effective_active_role(db, user, avail) if user is not None else None
    owner_plan = _posting_plan(db, user_id, "OWNER")
    dealer_plan = _posting_plan(db, user_id, "BROKER")
    has_buyer = "BUYER" in avail
    has_owner = "OWNER" in avail or owner_plan is not None
    has_dealer = "BROKER" in avail or dealer_plan is not None

    if active_mode == "OWNER":
        chosen = owner_plan
    elif active_mode == "BROKER":
        chosen = dealer_plan
    elif poster_type == "BROKER":
        chosen = dealer_plan or owner_plan
    else:
        chosen = owner_plan or dealer_plan

    plan = None
    trial = False
    if chosen is not None:
        sub, p, trial = chosen
        plan = {
            "subscription_id": sub.id,
            "plan_code": p.code,
            "plan_name": p.name,
            "source": sub.source,
            "end_date": sub.end_date,
            "is_trial": trial,
        }

    relevant_has_poster = (
        has_owner if active_mode == "OWNER"
        else has_dealer if active_mode == "BROKER"
        else (has_owner or has_dealer or poster_type is not None)
    )
    if plan is not None:
        poster_status = "TRIAL" if trial else "ACTIVE"
    elif relevant_has_poster:
        poster_status = "INACTIVE"
    else:
        poster_status = "NONE"

    eff_poster_type = poster_type or (
        "OWNER" if has_owner else ("BROKER" if has_dealer else None)
    )
    free_limit = free_owner_allowance(db, user_id)
    switchable = []
    if has_buyer:
        switchable.append("BUYER")
    if has_owner:
        switchable.append("OWNER")
    if has_dealer:
        switchable.append("BROKER")
    return {
        "buyer": has_buyer,
        "poster_type": eff_poster_type,
        "owner": has_owner,
        "dealer": has_dealer,
        "poster_plan_status": poster_status,
        "poster_plan": plan,
        # Only Owners with an active paid OWNER subscription (or temporary free
        # Owner testing allowance) may post properties.
        "can_post": (owner_plan is not None and not owner_plan[2]) or free_limit > 0,
        "active_mode": active_mode,
        "allowed_modes": switchable,
        "available_roles": avail,
        "switchable_roles": switchable,
        "pending_role": pending_role,
    }
