"""Admin-managed global free-plan allowances for Owner, Buyer, and Dealer.

Source of truth: `free_plan_allowances` table (seeded by migration t6u7v8w9x0y1):
  - OWNER:  3 free property posts  (existing & new Owners without an active paid plan)
  - BUYER:  3 free contact credits (lifetime free unlocks in contact_credit_accounts)
  - BROKER: 1 free PIN-group slot  (free PIN selections via dealer_free_pin_grants)

Invariants:
- Changes apply dynamically to both existing and new users without overwriting
  purchased credit balances, active paid plans, or previously consumed usage.
- Decreasing an allowance below a user's existing usage prevents additional free
  claims/unlocks/posts (`remaining = max(limit - used, 0)`) without deleting
  listings, revoking paid PINs, or creating negative balances.
- Concurrent admin updates lock allowance rows FOR UPDATE in deterministic order
  and write AuditLog entries (`FREE_ALLOWANCE_UPDATED`).
"""
from __future__ import annotations

from datetime import datetime, timezone

from fastapi import HTTPException, status
from sqlalchemy import func, or_
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.orm import Session

from ..models import (
    AuditLog,
    ContactCreditAccount,
    DealerFreePinGrant,
    FreePlanAllowance,
    Plan,
    PropertyListing,
    Subscription,
)

DEFAULTS: dict[str, int] = {"BUYER": 3, "OWNER": 3, "BROKER": 1}
ROLES_ORDER = ("BUYER", "OWNER", "BROKER")
MAX_FREE_LIMIT = 1000

_UNITS = {
    "BUYER": "contact_credits",
    "OWNER": "property_posts",
    "BROKER": "pin_groups",
}
_LABELS = {
    "BUYER": "Buyer Free Contact Credits",
    "OWNER": "Owner Free Property Posts",
    "BROKER": "Dealer Free PIN-Group Slots",
}


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def normalize_role(role: str) -> str:
    r = (role or "").strip().upper()
    if r == "DEALER":
        r = "BROKER"
    if r not in DEFAULTS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="role must be OWNER, BUYER or BROKER (DEALER)",
        )
    return r


def ensure_defaults(db: Session) -> None:
    """Seed missing allowance rows safely (never overwrites admin edits)."""
    existing = {r for (r,) in db.query(FreePlanAllowance.role).all()}
    missing = [r for r in ROLES_ORDER if r not in existing]
    if not missing:
        return
    now = _now()
    for role in missing:
        stmt = mysql_insert(FreePlanAllowance).values(
            role=role,
            allowance_limit=DEFAULTS[role],
            version=1,
            created_at=now,
            updated_at=now,
        )
        db.execute(stmt.prefix_with("IGNORE"))
    db.flush()


def get_allowance(db: Session, role: str) -> int:
    norm = normalize_role(role)
    row = db.get(FreePlanAllowance, norm)
    if row is None:
        ensure_defaults(db)
        row = db.get(FreePlanAllowance, norm)
    return max(0, int(row.allowance_limit)) if row is not None else DEFAULTS[norm]


def dealer_free_used(db: Session, user_id: int) -> int:
    """Distinct free PIN-group slots already claimed by this dealer."""
    grants = (
        db.query(func.count(DealerFreePinGrant.id))
        .filter(
            DealerFreePinGrant.user_id == user_id,
            DealerFreePinGrant.revoked_at.is_(None),
        )
        .scalar()
        or 0
    )
    if grants > 0:
        return int(grants)
    legacy_trial = (
        db.query(Subscription.id)
        .join(Plan, Plan.id == Subscription.plan_id)
        .filter(Subscription.user_id == user_id, Plan.code == "RESTAMP_AGENT_TRIAL")
        .first()
    )
    return 1 if legacy_trial is not None else 0


def _stats_for_role(db: Session, role: str, limit: int) -> dict:
    if role == "BUYER":
        accounts = int(
            db.query(func.count(ContactCreditAccount.user_id))
            .filter(ContactCreditAccount.free_unlocks_used > 0)
            .scalar()
            or 0
        )
        consumed = int(
            db.query(func.coalesce(func.sum(ContactCreditAccount.free_unlocks_used), 0)).scalar()
            or 0
        )
        at_or_over = int(
            db.query(func.count(ContactCreditAccount.user_id))
            .filter(ContactCreditAccount.free_unlocks_used >= limit)
            .scalar()
            or 0
        )
        over_limit = int(
            db.query(func.count(ContactCreditAccount.user_id))
            .filter(ContactCreditAccount.free_unlocks_used > limit)
            .scalar()
            or 0
        )
    elif role == "OWNER":
        free_owner_sub_ids = (
            db.query(Subscription.id)
            .join(Plan, Plan.id == Subscription.plan_id)
            .filter(
                Plan.role == "OWNER",
                or_(Plan.code == "RESTAMP_OWNER_FREE", Subscription.source == "FREE_PLAN"),
            )
            .scalar_subquery()
        )
        subq = (
            db.query(
                PropertyListing.user_id.label("uid"),
                func.count(PropertyListing.id).label("cnt"),
            )
            .filter(
                or_(
                    PropertyListing.subscription_id.is_(None),
                    PropertyListing.subscription_id.in_(free_owner_sub_ids),
                )
            )
            .group_by(PropertyListing.user_id)
            .subquery()
        )
        accounts = int(db.query(func.count()).select_from(subq).scalar() or 0)
        consumed = int(db.query(func.coalesce(func.sum(subq.c.cnt), 0)).scalar() or 0)
        at_or_over = int(
            db.query(func.count()).select_from(subq).filter(subq.c.cnt >= limit).scalar() or 0
        )
        over_limit = int(
            db.query(func.count()).select_from(subq).filter(subq.c.cnt > limit).scalar() or 0
        )
    else:
        subq = (
            db.query(
                DealerFreePinGrant.user_id.label("uid"),
                func.count(DealerFreePinGrant.id).label("cnt"),
            )
            .filter(DealerFreePinGrant.revoked_at.is_(None))
            .group_by(DealerFreePinGrant.user_id)
            .subquery()
        )
        accounts = int(db.query(func.count()).select_from(subq).scalar() or 0)
        consumed = int(db.query(func.coalesce(func.sum(subq.c.cnt), 0)).scalar() or 0)
        at_or_over = int(
            db.query(func.count()).select_from(subq).filter(subq.c.cnt >= limit).scalar() or 0
        )
        over_limit = int(
            db.query(func.count()).select_from(subq).filter(subq.c.cnt > limit).scalar() or 0
        )
    return {
        "accounts_with_usage": accounts,
        "total_free_consumed": consumed,
        "accounts_at_or_above_limit": at_or_over,
        "accounts_exceeding_limit": over_limit,
    }


def _row_to_dict(db: Session, row: FreePlanAllowance) -> dict:
    limit = int(row.allowance_limit)
    return {
        "role": row.role,
        "display_role": "Dealer" if row.role == "BROKER" else row.role.title(),
        "label": _LABELS[row.role],
        "unit": _UNITS[row.role],
        "allowance_limit": limit,
        "version": int(row.version),
        "updated_by_user_id": int(row.updated_by_user_id) if row.updated_by_user_id is not None else None,
        "updated_at": row.updated_at,
        **_stats_for_role(db, row.role, limit),
    }


def list_allowances(db: Session) -> dict:
    ensure_defaults(db)
    rows = (
        db.query(FreePlanAllowance)
        .filter(FreePlanAllowance.role.in_(ROLES_ORDER))
        .all()
    )
    by_role = {r.role: r for r in rows}
    return {"items": [_row_to_dict(db, by_role[r]) for r in ROLES_ORDER if r in by_role]}


def update_allowances(
    db: Session,
    admin_id: int,
    updates: dict[str, int],
    *,
    reason: str | None = None,
) -> dict:
    """Atomically update one or more role free allowances and reconcile usage."""
    if not updates:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Provide at least one role allowance to update.",
        )
    normalized: dict[str, int] = {}
    for raw_role, val in updates.items():
        role = normalize_role(raw_role)
        if isinstance(val, bool) or not isinstance(val, int) or not 0 <= val <= MAX_FREE_LIMIT:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"{role} allowance_limit must be an integer between 0 and {MAX_FREE_LIMIT}.",
            )
        normalized[role] = int(val)

    ensure_defaults(db)
    # Lock rows in canonical order to prevent concurrent update deadlocks.
    locked_rows = (
        db.query(FreePlanAllowance)
        .filter(FreePlanAllowance.role.in_(sorted(normalized.keys())))
        .order_by(FreePlanAllowance.role.asc())
        .with_for_update()
        .all()
    )
    by_role = {r.role: r for r in locked_rows}
    now = _now()
    clean_reason = (reason or "").strip()[:500] or None

    for role in sorted(normalized.keys()):
        row = by_role[role]
        new_val = normalized[role]
        old_val = int(row.allowance_limit)
        if old_val == new_val:
            continue
        before = {"allowance_limit": old_val, "version": int(row.version)}
        row.allowance_limit = new_val
        row.version = int(row.version) + 1
        row.updated_by_user_id = admin_id
        row.updated_at = now
        if role == "BUYER":
            free_buyer_plan = db.query(Plan).filter(Plan.code == "RESTAMP_BUYER_FREE").first()
            if free_buyer_plan is not None:
                free_buyer_plan.lead_limit = new_val
                free_buyer_plan.updated_at = now
                free_buyer_plan.updated_by_user_id = admin_id
        elif role == "OWNER":
            free_owner_plan = db.query(Plan).filter(Plan.code == "RESTAMP_OWNER_FREE").first()
            if free_owner_plan is not None:
                free_owner_plan.listing_limit = new_val
                free_owner_plan.updated_at = now
                free_owner_plan.updated_by_user_id = admin_id
        stats = _stats_for_role(db, role, new_val)
        db.add(
            AuditLog(
                user_id=admin_id,
                action="FREE_ALLOWANCE_UPDATED",
                entity=f"free_allowance:{role}",
                before_json=before,
                after_json={
                    "allowance_limit": new_val,
                    "delta": new_val - old_val,
                    "version": int(row.version),
                    "reason": clean_reason,
                    "reconciled": stats,
                },
                created_at=now,
            )
        )
    db.flush()
    return list_allowances(db)
