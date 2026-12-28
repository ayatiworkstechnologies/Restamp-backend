"""RESTAMP subscription management (admin plans, admin subscription changes,
the temporary payment bypass, and every user's current plan/limits).

Source of truth: the `plans` and `subscriptions` tables. Entitlements are read
from the plan row of the user's current subscription:
  BUYER  -> plans.lead_limit      (owner-number reveals; enforced in buyer_plans)
  OWNER  -> plans.listing_limit   (properties posted; enforced on POST /owner/listings)
  BROKER -> plans.location_limit  (localities; enforced in agent_plans)
NULL or -1 limit = unlimited.

Invariants:
- At most one ACTIVE subscription per user per plan role: activating a new one
  ends the previous one (status EXPIRED, end_date = now, ended_reason) so the
  history is preserved and nothing is deleted.
- "Current" = ACTIVE, not suspended, and not past end_date.
- Payments: nothing here moves money. Admin assignment records provider
  "ADMIN" and the temporary bypass records provider "BYPASS", both with status
  INITIATED (never SUCCESS) and paid_at NULL, so neither can be counted as
  verified revenue. Real gateway activation is unaffected (services/payments.py).
- Every admin write is audited (services/admin.record_audit).
- Plan edits bump plans.version and store an immutable plan_versions snapshot.
  Limits apply live to current subscribers of that plan (there is no
  per-subscription snapshot of limits).
"""
from __future__ import annotations

import hashlib
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException, status
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from ..config import (
    dealer_enabled,
    demo_payment_enabled,
    free_owner_posting_limit,
    parse_demo_phones,
    parse_demo_user_ids,
    payment_bypass_enabled,
    settings,
)
from ..models import (
    AuditLog,
    AuthIdentity,
    Payment,
    Plan,
    PlanVersion,
    PropertyListing,
    Subscription,
    User,
)
from . import capabilities, users_roles

ROLES = ("BUYER", "OWNER", "BROKER")
log = logging.getLogger("restamp.subscriptions")
BILLING_CYCLES = ("one_time", "monthly", "quarterly", "yearly")
BYPASS_PROVIDER = "BYPASS"
DEMO_PROVIDER = "DEMO"
ADMIN_PROVIDER = "ADMIN"
FREE_PROVIDER = "FREE_PLAN"
UNPAID_PROVIDERS = ("SIMULATED", BYPASS_PROVIDER, DEMO_PROVIDER, ADMIN_PROVIDER, "FREE_TRIAL", FREE_PROVIDER)
_CODE_RE = re.compile(r"^[A-Z0-9_]{3,50}$")
# Buyer and Owner free plan codes.
BUYER_FREE_CODE = "RESTAMP_BUYER_FREE"
OWNER_FREE_CODE = "RESTAMP_OWNER_FREE"


def owner_free_limit(db: Session) -> int:
    """Authoritative free Owner posting limit.

    Precedence:
    1. Admin-configured `RESTAMP_OWNER_FREE` row in `plans` (authoritative once
       it exists; if paused/hidden/archived or listing_limit=0, returns 0).
    2. Existing Admin-configured `free_plan_allowances` row for `OWNER`.
    3. `RESTAMP_FREE_OWNER_POSTING_LIMIT` env var ONLY when neither DB row exists.
    4. Default `free_plan_allowances` seed (3).
    """
    from ..models import FreePlanAllowance
    from . import free_allowances

    row = db.query(Plan).filter(Plan.code == OWNER_FREE_CODE).first()
    if row is not None:
        if row.archived_at is not None or row.status != "ACTIVE" or not row.visible:
            return 0
        if row.listing_limit is None or row.listing_limit < 0:
            return 0
        return max(0, int(row.listing_limit))
    fa_row = db.get(FreePlanAllowance, "OWNER")
    if fa_row is not None:
        return max(0, int(fa_row.allowance_limit))
    env_limit = free_owner_posting_limit()
    if env_limit > 0:
        return env_limit
    return free_allowances.get_allowance(db, "OWNER")


def ensure_owner_free_plan_row(db: Session) -> Plan | None:
    """Ensure the RESTAMP_OWNER_FREE plan row exists when free limit > 0.
    Never modifies paid Owner plans and never creates duplicate rows."""
    limit = owner_free_limit(db)
    row = db.query(Plan).filter(Plan.code == OWNER_FREE_CODE).first()
    if row is not None:
        return row
    if limit <= 0:
        return None
    desc = f"{limit} free property post{'s' if limit != 1 else ''}"
    row = Plan(
        code=OWNER_FREE_CODE,
        role="OWNER",
        name="Free Plan",
        description=desc,
        price_paise=0,
        mrp_paise=None,
        duration_days=None,
        billing_cycle="one_time",
        listing_limit=limit,
        lead_limit=None,
        location_limit=None,
        features=[desc, "Unlimited Leads", "No payment required"],
        status="ACTIVE",
        visible=True,
        recommended=False,
        sort_order=-1,
        version=1,
        published_at=now(),
        updated_at=now(),
    )
    db.add(row)
    db.flush()
    db.add(PlanVersion(plan_id=row.id, version=1, snapshot=_snapshot(row), change_note="System Free Plan"))
    return row


def now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def _bad(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=detail)


def _not_found() -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")


def _audit(db: Session, admin_id: int, action: str, entity: str, before: dict | None, after: dict | None) -> None:
    from .admin import record_audit  # local import: admin imports this module's readers
    record_audit(db, admin_id, action, entity, before, after)


# --- plans ---------------------------------------------------------------------------

def plan_status(plan: Plan) -> str:
    if plan.archived_at is not None:
        return "ARCHIVED"
    if plan.status == "DRAFT":
        return "DRAFT"
    return "ACTIVE" if plan.status == "ACTIVE" else "PAUSED"


def _snapshot(plan: Plan) -> dict:
    return {
        "code": plan.code, "name": plan.name, "description": plan.description, "role": plan.role,
        "price_paise": plan.price_paise, "mrp_paise": plan.mrp_paise, "badge": plan.badge,
        "duration_days": plan.duration_days, "billing_cycle": plan.billing_cycle,
        "listing_limit": plan.listing_limit, "lead_limit": plan.lead_limit, "location_limit": plan.location_limit,
        "features": plan.features or [], "visible": bool(plan.visible), "recommended": bool(plan.recommended),
        "sort_order": int(plan.sort_order or 0),
        "status": plan_status(plan), "version": plan.version,
    }


def _active_counts(db: Session) -> dict[int, int]:
    t = now()
    rows = (
        db.query(Subscription.plan_id, func.count(Subscription.id))
        .filter(Subscription.status == "ACTIVE", Subscription.suspended_at.is_(None),
                (Subscription.end_date.is_(None)) | (Subscription.end_date > t))
        .group_by(Subscription.plan_id)
        .all()
    )
    return {pid: int(n) for pid, n in rows}


def plan_to_dict(plan: Plan, active_subscribers: int = 0) -> dict:
    d = _snapshot(plan)
    if plan.code in (BUYER_FREE_CODE, OWNER_FREE_CODE):
        # Lifetime free plans never carry an expiry duration, even if a legacy DB row is stale.
        d["duration_days"] = None
    d.update({
        "id": plan.id,
        "is_free": plan.price_paise == 0,
        "has_draft": bool(getattr(plan, "has_draft", False)),
        "draft_payload": getattr(plan, "draft_payload", None),
        "published_at": getattr(plan, "published_at", None),
        "active_subscribers": active_subscribers,
        "created_at": plan.created_at,
        "updated_at": plan.updated_at,
        "updated_by_user_id": plan.updated_by_user_id,
    })
    return d


def list_plans(db: Session, role: str | None = None, include_archived: bool = False, public: bool = False) -> list[dict]:
    if public and role in (None, "OWNER"):
        # Only seed RESTAMP_OWNER_FREE when NO row with that code exists yet.
        # If Admin hid, paused, or archived it, never recreate or re-expose it.
        has_owner_free = db.query(Plan.id).filter(Plan.code == OWNER_FREE_CODE).first() is not None
        if not has_owner_free and owner_free_limit(db) > 0:
            ensure_owner_free_plan_row(db)
    q = db.query(Plan).filter(Plan.role.isnot(None))
    if role:
        q = q.filter(Plan.role == role)
    if public:
        q = q.filter(Plan.status == "ACTIVE", Plan.archived_at.is_(None), Plan.visible.is_(True))
        if not dealer_enabled():
            q = q.filter(Plan.role != "BROKER")
    elif not include_archived:
        q = q.filter(Plan.archived_at.is_(None))
    counts = {} if public else _active_counts(db)
    plans = q.order_by(Plan.role, Plan.sort_order, Plan.price_paise, Plan.id).all()
    return [plan_to_dict(p, counts.get(p.id, 0)) for p in plans]


def _validate_fields(data: dict, partial: bool) -> dict:
    out: dict = {}
    if "name" in data or not partial:
        name = str(data.get("name") or "").strip()
        if not name or len(name) > 255:
            raise _bad("Plan name is required (max 255 characters)")
        out["name"] = name
    if "description" in data:
        out["description"] = (str(data["description"]).strip() or None) if data["description"] is not None else None
    if "price_paise" in data or not partial:
        price = data.get("price_paise")
        if not isinstance(price, int) or isinstance(price, bool) or price < 0 or price > 1_000_000_000:
            raise _bad("price_paise must be a whole number between 0 and 1,00,00,000 rupees")
        out["price_paise"] = price
    if "mrp_paise" in data:
        mrp = data.get("mrp_paise")
        if mrp is not None and (not isinstance(mrp, int) or isinstance(mrp, bool) or mrp < 0 or mrp > 1_000_000_000):
            raise _bad("mrp_paise must be a whole number between 0 and 1,00,00,000 rupees, or null")
        out["mrp_paise"] = mrp
    if "badge" in data:
        badge_raw = data.get("badge")
        badge = (str(badge_raw).strip()[:60] or None) if badge_raw is not None else None
        out["badge"] = badge
    if "duration_days" in data or not partial:
        days = data.get("duration_days")
        if days is not None and (not isinstance(days, int) or isinstance(days, bool) or not 1 <= days <= 3650):
            raise _bad("duration_days must be between 1 and 3650, or null for no expiry")
        out["duration_days"] = days
    if "billing_cycle" in data or not partial:
        cycle = data.get("billing_cycle") or "one_time"
        if cycle not in BILLING_CYCLES:
            raise _bad(f"billing_cycle must be one of {list(BILLING_CYCLES)}")
        out["billing_cycle"] = cycle
    for key in ("listing_limit", "lead_limit", "location_limit"):
        if key in data:
            v = data[key]
            if v is not None and (not isinstance(v, int) or isinstance(v, bool) or v < -1 or v > 100000):
                raise _bad(f"{key} must be -1 (unlimited), a positive number, or null")
            out[key] = None if v == -1 else v
    if "features" in data:
        feats = data["features"] or []
        if not isinstance(feats, list) or len(feats) > 30 or any(not isinstance(f, str) or len(f) > 200 for f in feats):
            raise _bad("features must be a list of up to 30 short texts")
        out["features"] = [f.strip() for f in feats if f.strip()]
    for key in ("visible", "recommended"):
        if key in data:
            out[key] = bool(data[key])
    if "sort_order" in data:
        out["sort_order"] = int(data["sort_order"] or 0)
    return out


def create_plan(db: Session, admin_id: int, data: dict) -> dict:
    code = str(data.get("code") or "").strip().upper()
    if not _CODE_RE.match(code):
        raise _bad("code must be 3-50 characters: A-Z, 0-9 and _")
    role = data.get("role")
    if role not in ROLES:
        raise _bad(f"role must be one of {list(ROLES)}")
    if db.query(Plan.id).filter(Plan.code == code).first():
        raise _bad("A plan with this code already exists")
    fields = _validate_fields(data, partial=False)
    initial = data.get("status", "ACTIVE")
    if initial not in ("DRAFT", "ACTIVE", "PAUSED"):
        raise _bad("status must be DRAFT, ACTIVE or PAUSED")
    db_status = "DRAFT" if initial == "DRAFT" else ("ACTIVE" if initial == "ACTIVE" else "INACTIVE")
    t = now()
    plan = Plan(
        code=code,
        role=role,
        status=db_status,
        version=1,
        published_at=t if db_status == "ACTIVE" else None,
        updated_at=t,
        updated_by_user_id=admin_id,
        **fields,
    )
    db.add(plan)
    db.flush()
    note = "Created as draft" if db_status == "DRAFT" else "Created"
    db.add(PlanVersion(plan_id=plan.id, version=1, snapshot=_snapshot(plan), change_note=note, changed_by_user_id=admin_id))
    _audit(db, admin_id, "PLAN_CREATED", f"plan:{plan.id}", None, _snapshot(plan))
    return plan_to_dict(plan)


def _plan_for_update(db: Session, plan_id: int) -> Plan:
    plan = db.query(Plan).filter(Plan.id == plan_id, Plan.role.isnot(None)).with_for_update().first()
    if plan is None:
        raise _not_found()
    return plan


def _editable_fields_snapshot(plan: Plan) -> dict:
    return {
        "name": plan.name,
        "description": plan.description,
        "price_paise": plan.price_paise,
        "mrp_paise": plan.mrp_paise,
        "badge": plan.badge,
        "duration_days": plan.duration_days,
        "billing_cycle": plan.billing_cycle,
        "listing_limit": plan.listing_limit,
        "lead_limit": plan.lead_limit,
        "location_limit": plan.location_limit,
        "features": list(plan.features or []),
        "visible": bool(plan.visible),
        "recommended": bool(plan.recommended),
        "sort_order": int(plan.sort_order or 0),
    }


def _sync_free_allowance_from_plan(db: Session, admin_id: int, plan: Plan, t: datetime) -> None:
    """Keep free_plan_allowances in lockstep when Admin updates/publishes the
    canonical Buyer or Owner Free Plan row."""
    from . import free_allowances as free_allow_svc
    from ..models import FreePlanAllowance

    role_key: str | None = None
    limit_val: int | None = None
    if plan.code == BUYER_FREE_CODE and plan.status == "ACTIVE" and plan.lead_limit is not None and plan.lead_limit >= 0:
        role_key, limit_val = "BUYER", int(plan.lead_limit)
    elif plan.code == OWNER_FREE_CODE and plan.status == "ACTIVE" and plan.listing_limit is not None and plan.listing_limit >= 0:
        role_key, limit_val = "OWNER", int(plan.listing_limit)
    if role_key is None or limit_val is None:
        return
    fa = db.get(FreePlanAllowance, role_key)
    if fa is not None and int(fa.allowance_limit) != limit_val:
        fa.allowance_limit = limit_val
        fa.version = int(fa.version) + 1
        fa.updated_by_user_id = admin_id
        fa.updated_at = t
    elif fa is None:
        free_allow_svc.ensure_defaults(db)


def update_plan(
    db: Session,
    admin_id: int,
    plan_id: int,
    data: dict,
    note: str | None,
    *,
    publish: bool | None = None,
) -> dict:
    plan = _plan_for_update(db, plan_id)
    if plan.archived_at is not None:
        raise _bad("Archived plans cannot be edited")
    fields = _validate_fields(data, partial=True)
    if plan.code in (BUYER_FREE_CODE, OWNER_FREE_CODE) and "duration_days" in fields and fields["duration_days"] is not None:
        raise _bad("Free plans have lifetime validity and cannot have an expiry duration.")
    before = _snapshot(plan)
    t = now()
    clean_note = (note or "").strip()[:500] or None

    # Saving staged draft edits on an already-published plan leaves live pricing untouched.
    if publish is False and plan.status in ("ACTIVE", "INACTIVE"):
        base = dict(plan.draft_payload) if isinstance(plan.draft_payload, dict) else _editable_fields_snapshot(plan)
        candidate = {**base, **fields}
        merged_valid = _validate_fields(candidate, partial=False)
        plan.draft_payload = merged_valid
        plan.has_draft = True
        plan.updated_at, plan.updated_by_user_id = t, admin_id
        db.flush()
        if plan.code in ("RESTAMP_AGENT_PIN_30", "RESTAMP_AGENT_PIN_60") and "price_paise" in merged_valid:
            from . import agent_pricing as agent_pricing_svc

            agent_pricing_svc.save_draft(
                db, admin_id, 30 if plan.code.endswith("_30") else 60, int(merged_valid["price_paise"]), note=clean_note
            )
        _audit(db, admin_id, "PLAN_DRAFT_SAVED", f"plan:{plan.id}", before, {"draft_payload": merged_valid, "change_note": clean_note})
        return plan_to_dict(plan, _active_counts(db).get(plan.id, 0))

    changed = {k: v for k, v in fields.items() if getattr(plan, k) != v}
    promote_draft = plan.status == "DRAFT" and publish is True
    clearing_staged = bool(plan.has_draft or plan.draft_payload is not None)
    if not changed and not promote_draft and not clearing_staged:
        return plan_to_dict(plan, _active_counts(db).get(plan.id, 0))

    for k, v in changed.items():
        setattr(plan, k, v)
    if promote_draft:
        plan.status = "ACTIVE"
        plan.published_at = plan.published_at or t
    if plan.status != "DRAFT" or promote_draft:
        plan.has_draft = False
        plan.draft_payload = None
    plan.version = (plan.version or 1) + 1
    plan.updated_at, plan.updated_by_user_id = t, admin_id
    db.flush()
    _sync_free_allowance_from_plan(db, admin_id, plan, t)
    if plan.code in ("RESTAMP_AGENT_PIN_30", "RESTAMP_AGENT_PIN_60") and plan.status == "ACTIVE":
        from . import agent_pricing as agent_pricing_svc

        agent_pricing_svc.update_price(
            db, admin_id, 30 if plan.code.endswith("_30") else 60, int(plan.price_paise),
            note=clean_note, publish=True, sync_plan=False,
        )
    db.add(PlanVersion(plan_id=plan.id, version=plan.version, snapshot=_snapshot(plan),
                       change_note=clean_note or ("Published" if promote_draft else None), changed_by_user_id=admin_id))
    action = "PLAN_PUBLISHED" if promote_draft else ("PLAN_DRAFT_SAVED" if plan.status == "DRAFT" else "PLAN_UPDATED")
    _audit(db, admin_id, action, f"plan:{plan.id}", before, _snapshot(plan))
    return plan_to_dict(plan, _active_counts(db).get(plan.id, 0))


def publish_plan(db: Session, admin_id: int, plan_id: int, note: str | None = None) -> dict:
    """Publish a DRAFT plan or promote staged draft_payload changes to live ACTIVE terms."""
    plan = _plan_for_update(db, plan_id)
    if plan.archived_at is not None:
        raise _bad("Archived plans cannot be published")
    before = _snapshot(plan)
    t = now()
    clean_note = (note or "").strip()[:500] or "Published"
    dirty = False
    if plan.has_draft and isinstance(plan.draft_payload, dict):
        validated = _validate_fields(plan.draft_payload, partial=False)
        if plan.code in (BUYER_FREE_CODE, OWNER_FREE_CODE) and validated.get("duration_days") is not None:
            raise _bad("Free plans have lifetime validity and cannot have an expiry duration.")
        for k, v in validated.items():
            if getattr(plan, k) != v:
                setattr(plan, k, v)
                dirty = True
        plan.has_draft = False
        plan.draft_payload = None
        dirty = True
    if plan.status != "ACTIVE":
        plan.status = "ACTIVE"
        plan.published_at = plan.published_at or t
        dirty = True
    if not dirty:
        return plan_to_dict(plan, _active_counts(db).get(plan.id, 0))
    plan.version = (plan.version or 1) + 1
    plan.updated_at, plan.updated_by_user_id = t, admin_id
    db.flush()
    _sync_free_allowance_from_plan(db, admin_id, plan, t)
    if plan.code in ("RESTAMP_AGENT_PIN_30", "RESTAMP_AGENT_PIN_60") and plan.status == "ACTIVE":
        from . import agent_pricing as agent_pricing_svc

        agent_pricing_svc.update_price(
            db, admin_id, 30 if plan.code.endswith("_30") else 60, int(plan.price_paise),
            note=clean_note, publish=True, sync_plan=False,
        )
    db.add(PlanVersion(plan_id=plan.id, version=plan.version, snapshot=_snapshot(plan),
                       change_note=clean_note, changed_by_user_id=admin_id))
    _audit(db, admin_id, "PLAN_PUBLISHED", f"plan:{plan.id}", before, _snapshot(plan))
    return plan_to_dict(plan, _active_counts(db).get(plan.id, 0))


def discard_plan_draft(db: Session, admin_id: int, plan_id: int) -> dict:
    """Discard unpublished draft changes staged on a published plan."""
    plan = _plan_for_update(db, plan_id)
    if not plan.has_draft and plan.draft_payload is None:
        return plan_to_dict(plan, _active_counts(db).get(plan.id, 0))
    before = {"draft_payload": plan.draft_payload}
    plan.has_draft = False
    plan.draft_payload = None
    plan.updated_at, plan.updated_by_user_id = now(), admin_id
    db.flush()
    _audit(db, admin_id, "PLAN_DRAFT_DISCARDED", f"plan:{plan.id}", before, {"has_draft": False})
    return plan_to_dict(plan, _active_counts(db).get(plan.id, 0))


def set_plan_status(db: Session, admin_id: int, plan_id: int, new_status: str) -> dict:
    if new_status not in ("DRAFT", "ACTIVE", "PAUSED", "ARCHIVED"):
        raise _bad("status must be DRAFT, ACTIVE, PAUSED or ARCHIVED")
    plan = _plan_for_update(db, plan_id)
    before = plan_status(plan)
    if before == new_status:
        return plan_to_dict(plan, _active_counts(db).get(plan.id, 0))
    if before == "ARCHIVED":
        raise _bad("Archived plans cannot be reactivated")
    if new_status == "DRAFT":
        has_sub = db.query(Subscription.id).filter(Subscription.plan_id == plan.id).first() is not None
        has_pay = db.query(Payment.id).filter(Payment.plan_id == plan.id).first() is not None
        if has_sub or has_pay:
            raise _bad("Plans with subscribers or payments cannot be moved back to draft")
        plan.status = "DRAFT"
    elif new_status == "ARCHIVED":
        plan.archived_at = now()
        plan.status = "INACTIVE"
        plan.has_draft = False
        plan.draft_payload = None
    elif new_status == "ACTIVE":
        # If staged draft changes exist when publishing via status=ACTIVE, apply them atomically.
        if plan.has_draft and isinstance(plan.draft_payload, dict):
            return publish_plan(db, admin_id, plan_id, note="Published")
        plan.status = "ACTIVE"
        plan.published_at = plan.published_at or now()
    else:
        plan.status = "INACTIVE"
    plan.updated_at, plan.updated_by_user_id = now(), admin_id
    db.flush()
    _audit(db, admin_id, "PLAN_STATUS_CHANGED", f"plan:{plan.id}", {"status": before}, {"status": new_status})
    return plan_to_dict(plan, _active_counts(db).get(plan.id, 0))


def plan_history(db: Session, plan_id: int | None = None, page: int = 1, page_size: int = 50) -> tuple[list[dict], int]:
    q = db.query(PlanVersion, Plan.code).join(Plan, Plan.id == PlanVersion.plan_id)
    if plan_id is not None:
        q = q.filter(PlanVersion.plan_id == plan_id)
    total = q.with_entities(func.count(PlanVersion.id)).scalar() or 0
    rows = q.order_by(PlanVersion.id.desc()).offset((page - 1) * page_size).limit(page_size).all()
    return [
        {"id": v.id, "plan_id": v.plan_id, "plan_code": code, "version": v.version, "snapshot": v.snapshot,
         "change_note": v.change_note, "changed_by_user_id": v.changed_by_user_id, "created_at": v.created_at}
        for v, code in rows
    ], total


# --- current subscription and limits ----------------------------------------------------

def _current_q(db: Session, user_id: int, role: str):
    t = now()
    return (
        db.query(Subscription, Plan)
        .join(Plan, Plan.id == Subscription.plan_id)
        .filter(Subscription.user_id == user_id, Subscription.status == "ACTIVE", Plan.role == role,
                Plan.code != BUYER_FREE_CODE, Subscription.suspended_at.is_(None),
                (Subscription.end_date.is_(None)) | (Subscription.end_date > t))
        .order_by(Subscription.start_date.desc(), Subscription.id.desc())
    )


def current(db: Session, user_id: int, role: str):
    """(Subscription, Plan) of the user's current plan for `role`, or None."""
    return _current_q(db, user_id, role).first()


OWNER_PLAN_ACTIVE_WITH_CREDITS = "OWNER_PLAN_ACTIVE_WITH_CREDITS"
OWNER_CYCLE_ACTION = "OWNER_PLAN_CYCLE_STARTED"


def _record_owner_cycle_baseline(db: Session, owner_id: int, sub: Subscription) -> None:
    """Record the owner's highest PropertyListing.id when this OWNER
    subscription begins so the new plan gets its own fresh posting allowance
    while historical usage on prior plans stays untouched."""
    max_lid = (
        db.query(func.max(PropertyListing.id))
        .filter(PropertyListing.user_id == owner_id)
        .scalar()
    ) or 0
    _audit(
        db,
        owner_id,
        OWNER_CYCLE_ACTION,
        f"subscription:{sub.id}",
        None,
        {"subscription_id": sub.id, "baseline_max_listing_id": int(max_lid)},
    )


def owner_listing_count(db: Session, owner_id: int) -> int:
    return db.query(func.count(PropertyListing.id)).filter(
        PropertyListing.user_id == owner_id, PropertyListing.deleted_at.is_(None)).scalar() or 0


def _owner_free_sub_ids_q(db: Session, owner_id: int | None = None):
    """Subscription IDs corresponding to the lifetime free Owner plan (never paid)."""
    q = (
        db.query(Subscription.id)
        .join(Plan, Plan.id == Subscription.plan_id)
        .filter(
            Plan.role == "OWNER",
            or_(Plan.code == OWNER_FREE_CODE, Subscription.source == FREE_PROVIDER),
        )
    )
    if owner_id is not None:
        q = q.filter(Subscription.user_id == owner_id)
    return q


def free_owner_listing_count(db: Session, owner_id: int) -> int:
    """Count all free-allowance listings ever created by this Owner (including
    soft-deleted rows so deleting a listing cannot reset free usage). Counts
    both unlinked rows (subscription_id IS NULL) and legacy rows linked to a
    RESTAMP_OWNER_FREE / FREE_PLAN subscription; excludes paid subscriptions."""
    free_sub_ids = _owner_free_sub_ids_q(db, owner_id).scalar_subquery()
    return (
        db.query(func.count(PropertyListing.id))
        .filter(
            PropertyListing.user_id == owner_id,
            or_(
                PropertyListing.subscription_id.is_(None),
                PropertyListing.subscription_id.in_(free_sub_ids),
            ),
        )
        .scalar()
        or 0
    )


def owner_listing_count_for_subscription(db: Session, owner_id: int, sub: Subscription | None) -> int:
    """Count non-deleted listings created under `sub`. Uses the cycle baseline
    recorded at activation when present; falls back to lifetime non-deleted
    count for legacy/SQL-seeded subscriptions without a baseline row."""
    if sub is None:
        return owner_listing_count(db, owner_id)
    row = (
        db.query(AuditLog.after_json)
        .filter(
            AuditLog.user_id == owner_id,
            AuditLog.action == OWNER_CYCLE_ACTION,
            AuditLog.entity == f"subscription:{sub.id}",
        )
        .order_by(AuditLog.id.desc())
        .first()
    )
    q = db.query(func.count(PropertyListing.id)).filter(
        PropertyListing.user_id == owner_id,
        PropertyListing.deleted_at.is_(None),
    )
    if row is not None and isinstance(row[0], dict) and "baseline_max_listing_id" in row[0]:
        baseline = int(row[0]["baseline_max_listing_id"] or 0)
        q = q.filter(PropertyListing.id > baseline)
    return q.scalar() or 0


def capture_subscription_snapshot(
    sub: Subscription,
    plan: Plan,
    *,
    total_price_paise: int | None = None,
    duration_days: int | None = None,
) -> None:
    """Freeze the plan's terms onto the Subscription row at creation time so future
    plan edits never alter existing subscribers' entitlements or agreements."""
    sub.plan_version = int(plan.version or 1)
    sub.snapshot_plan_name = plan.name
    sub.snapshot_price_paise = (
        int(total_price_paise)
        if total_price_paise is not None
        else (int(sub.total_price_paise) if sub.total_price_paise is not None else int(plan.price_paise))
    )
    sub.snapshot_duration_days = (
        duration_days
        if duration_days is not None
        else (sub.duration_days if sub.duration_days is not None else plan.duration_days)
    )
    sub.snapshot_billing_cycle = plan.billing_cycle or "one_time"
    sub.snapshot_listing_limit = plan.listing_limit
    sub.snapshot_lead_limit = plan.lead_limit
    sub.snapshot_location_limit = plan.location_limit
    sub.snapshot_features = list(plan.features or [])
    sub.snapshot_captured = True


def sub_terms(sub: Subscription, plan: Plan) -> dict:
    """Return the subscriber's authoritative terms (frozen snapshot if captured,
    falling back to the live plan row for un-snapshotted legacy rows)."""
    if getattr(sub, "snapshot_captured", False):
        return {
            "plan_version": sub.plan_version or plan.version,
            "name": sub.snapshot_plan_name or plan.name,
            "price_paise": int(sub.snapshot_price_paise) if sub.snapshot_price_paise is not None else int(plan.price_paise),
            "duration_days": sub.snapshot_duration_days,
            "billing_cycle": sub.snapshot_billing_cycle or plan.billing_cycle,
            "listing_limit": sub.snapshot_listing_limit,
            "lead_limit": sub.snapshot_lead_limit,
            "location_limit": sub.snapshot_location_limit,
            "features": list(sub.snapshot_features if sub.snapshot_features is not None else (plan.features or [])),
        }
    return {
        "plan_version": plan.version,
        "name": plan.name,
        "price_paise": int(sub.total_price_paise) if sub.total_price_paise is not None else int(plan.price_paise),
        "duration_days": sub.duration_days if sub.duration_days is not None else plan.duration_days,
        "billing_cycle": plan.billing_cycle,
        "listing_limit": plan.listing_limit,
        "lead_limit": plan.lead_limit,
        "location_limit": plan.location_limit,
        "features": list(plan.features or []),
    }


def _limit(v: int | None) -> int | None:
    return None if v is None or v < 0 else v


def ensure_owner_plan_purchase_allowed(db: Session, user_id: int) -> None:
    """409 OWNER_PLAN_ACTIVE_WITH_CREDITS when the user already holds an active
    (unexpired, unsuspended) OWNER subscription with remaining posting credits.
    Allowed when no active OWNER plan exists, when the plan is expired, or when
    all posting credits on the current OWNER plan have been exhausted.
    Never blocks BUYER or BROKER plan purchases."""
    cur = current(db, user_id, "OWNER")
    if cur is None:
        return
    sub, plan = cur
    # Owners on the Free Plan may always upgrade to a paid Owner plan.
    if plan.code == OWNER_FREE_CODE:
        return
    terms = sub_terms(sub, plan)
    limit = _limit(terms["listing_limit"])
    used = owner_listing_count_for_subscription(db, user_id, sub)
    if limit is not None and used >= limit:
        return
    remaining = None if limit is None else max(limit - used, 0)
    plan_name = terms["name"]
    if limit is None:
        msg = f"Your {plan_name} is still active with unlimited posting credits remaining."
    else:
        msg = (
            f"Your {plan_name} is still active with {remaining} posting "
            f"credit{'s' if remaining != 1 else ''} remaining. You can purchase "
            "another Owner plan after your current posting allowance is exhausted."
        )
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={
            "code": OWNER_PLAN_ACTIVE_WITH_CREDITS,
            "message": msg,
            "plan_code": plan.code,
            "plan_name": plan_name,
            "listing_limit": limit,
            "listings_used": used,
            "listings_remaining": remaining,
            "end_date": sub.end_date.isoformat() if sub.end_date else None,
        },
    )


def ensure_owner_can_create(db: Session, owner_id: int) -> None:
    """402 when an Owner on a plan (or temporary free-Owner testing allowance)
    has used its listing limit (NULL/-1 = unlimited). Whether posting is allowed
    at all is decided first by capabilities.ensure_can_post (POST /owner/listings)."""
    cur = current(db, owner_id, "OWNER")
    if cur is None:
        limit = capabilities.free_owner_allowance(db, owner_id)
        if limit <= 0:
            return
        used = free_owner_listing_count(db, owner_id)
        plan_code, label = None, "free Owner allowance"
    else:
        sub, plan = cur
        if plan.code == OWNER_FREE_CODE:
            limit = owner_free_limit(db)
            if limit <= 0:
                return
            used = free_owner_listing_count(db, owner_id)
            plan_code, label = plan.code, "Free Plan"
        else:
            terms = sub_terms(sub, plan)
            limit = _limit(terms["listing_limit"])
            if limit is None:
                return
            used = owner_listing_count_for_subscription(db, owner_id, sub)
            plan_code, label = plan.code, terms["name"]
    if used >= limit:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail={
                "code": "OWNER_PLAN_LIMIT",
                "message": (
                    f"Your {label} allows {limit} propert{'y' if limit == 1 else 'ies'}. "
                    "Upgrade your plan to post more."
                ),
                "plan_code": plan_code,
                "listing_limit": limit,
                "listings_used": used,
            },
        )


def _sub_dict(sub: Subscription, plan: Plan, payment: Payment | None = None) -> dict:
    is_lifetime_free = plan.code in (BUYER_FREE_CODE, OWNER_FREE_CODE)
    terms = sub_terms(sub, plan)
    if is_lifetime_free:
        # Stale duration_days/end_date on legacy free rows must never expose expiry.
        terms = {**terms, "duration_days": None}
    effective_end = None if is_lifetime_free else sub.end_date
    if is_lifetime_free:
        if sub.status == "CANCELLED":
            effective_status = "CANCELLED"
        elif sub.suspended_at is not None:
            effective_status = "SUSPENDED"
        elif sub.status == "ACTIVE":
            effective_status = "ACTIVE"
        else:
            effective_status = sub_status(sub)
    else:
        effective_status = sub_status(sub)
    plan_dict = plan_to_dict(plan)
    plan_dict.update({
        "name": terms["name"],
        "price_paise": terms["price_paise"],
        "duration_days": terms["duration_days"],
        "billing_cycle": terms["billing_cycle"],
        "listing_limit": terms["listing_limit"],
        "lead_limit": terms["lead_limit"],
        "location_limit": terms["location_limit"],
        "features": terms["features"],
        "version": terms["plan_version"],
        "is_free": terms["price_paise"] == 0,
    })
    return {
        "id": sub.id, "user_id": sub.user_id, "plan": plan_dict, "plan_version": terms["plan_version"],
        "status": effective_status,
        "start_date": sub.start_date, "end_date": effective_end, "source": sub.source,
        "assigned_by_user_id": sub.assigned_by_user_id, "ended_reason": sub.ended_reason,
        "pin_count": sub.pin_count,
        "duration_days": terms["duration_days"],
        "unit_price_paise": sub.unit_price_paise,
        "total_price_paise": sub.total_price_paise,
        "payment_provider": payment.provider if payment else None,
        "payment_status": payment.status if payment else None,
        "payment_verified": bool(payment and payment.status == "SUCCESS" and payment.provider not in UNPAID_PROVIDERS),
    }


def sub_status(sub: Subscription) -> str:
    if sub.status == "CANCELLED":
        return "CANCELLED"
    if sub.status == "EXPIRED" or (sub.end_date is not None and sub.end_date <= now()):
        return "EXPIRED"
    if sub.suspended_at is not None:
        return "SUSPENDED"
    return "ACTIVE"


def _historical_role_state(db: Session, user_id: int, role: str) -> str:
    """Classify the role's subscription state when no active current row exists."""
    latest = (
        db.query(Subscription)
        .join(Plan, Plan.id == Subscription.plan_id)
        .filter(Subscription.user_id == user_id, Plan.role == role)
        .order_by(Subscription.id.desc())
        .first()
    )
    if latest is None:
        return "NEVER_ACTIVATED"
    if latest.status == "CANCELLED":
        return "CANCELLED"
    if latest.status == "ACTIVE" and latest.suspended_at is not None:
        return "SUSPENDED"
    return "EXPIRED"


def _active_state_flags(sub: Subscription, plan: Plan, pay: Payment | None) -> tuple[str, bool]:
    """Return (subscription_state, is_paid) for an active DB subscription row."""
    price = sub_terms(sub, plan)["price_paise"]
    is_free_row = price == 0 or (pay is not None and pay.provider == FREE_PROVIDER)
    if is_free_row:
        return "ACTIVE_FREE", False
    is_paid_row = bool(pay is not None and pay.status == "SUCCESS" and pay.provider not in UNPAID_PROVIDERS)
    if is_paid_row:
        return "ACTIVE_PAID", True
    return "ACTIVE_UNPAID", False


def my_subscriptions(db: Session, user_id: int) -> dict:
    """The caller's current plan per role with limits and usage (user-facing)."""
    from . import agent_plans, buyer_plans
    out: dict = {"current_role": users_roles.get_current_role(db, user_id), "subscriptions": {}}
    for role in ROLES:
        cur = current(db, user_id, role)
        if cur is None and role == "BUYER":
            # Lifetime free Buyer plan never expires even if legacy end_date is in the past.
            cur = (
                db.query(Subscription, Plan)
                .join(Plan, Plan.id == Subscription.plan_id)
                .filter(
                    Subscription.user_id == user_id,
                    Subscription.status == "ACTIVE",
                    Plan.code == BUYER_FREE_CODE,
                    Subscription.suspended_at.is_(None),
                )
                .order_by(Subscription.start_date.desc(), Subscription.id.desc())
                .first()
            )
        has_active = cur is not None
        is_paid_sub = False
        using_fallback = False
        if cur is not None:
            sub, plan = cur
            pay = db.get(Payment, sub.payment_id)
            sub_dict = _sub_dict(sub, plan, pay)
            state, is_paid_sub = _active_state_flags(sub, plan, pay)
        else:
            sub_dict = None
            state = _historical_role_state(db, user_id, role)
        entry: dict = {
            "subscription": sub_dict,
            "usage": {},
            "has_active_subscription": has_active,
            "subscription_state": state,
            "using_fallback_allowance": False,
            "is_paid": is_paid_sub,
        }
        if role == "OWNER":
            if cur is not None:
                if cur[1].code == OWNER_FREE_CODE:
                    limit = owner_free_limit(db)
                    used = free_owner_listing_count(db, user_id)
                else:
                    limit = _limit(sub_terms(cur[0], cur[1])["listing_limit"])
                    used = owner_listing_count_for_subscription(db, user_id, cur[0])
            else:
                free_limit = capabilities.free_owner_allowance(db, user_id)
                limit = free_limit if free_limit > 0 else None
                used = free_owner_listing_count(db, user_id) if free_limit > 0 else 0
                using_fallback = free_limit > 0
            entry["usage"] = {"listings_used": used, "listing_limit": limit,
                              "listings_remaining": None if limit is None else max(limit - used, 0)}
        elif role == "BUYER":
            s = buyer_plans.status_for(db, user_id)
            if cur is None and bool(s.get("is_free")):
                using_fallback = True
            entry["usage"] = {"leads_used": s["leads_used"], "lead_limit": s["lead_limit"], "leads_remaining": s["leads_remaining"],
                              "plan_code": s["plan_code"], "plan_name": s["plan_name"]}
        else:
            try:
                s = agent_plans.status_for(db, user_id)
                if s.get("has_plan"):
                    entry["usage"] = {"locality_limit": s.get("locality_limit"), "localities_used": len(s.get("localities") or []),
                                      "localities_remaining": s.get("localities_remaining")}
            except HTTPException:
                entry["usage"] = {}
        entry["using_fallback_allowance"] = using_fallback
        out["subscriptions"][role] = entry
    return out


# --- activation (admin assignment and temporary payment bypass) ---------------------------

def _end_current(db: Session, user_id: int, role: str, reason: str) -> list[int]:
    """End every ACTIVE subscription of this role (history kept)."""
    t = now()
    rows = (
        db.query(Subscription).join(Plan, Plan.id == Subscription.plan_id)
        .filter(Subscription.user_id == user_id, Subscription.status == "ACTIVE", Plan.role == role)
        .with_for_update().all()
    )
    for s in rows:
        s.status, s.ended_reason, s.updated_at = "EXPIRED", reason[:255], t
        if s.end_date is None or s.end_date > t:
            s.end_date = t
    return [s.id for s in rows]


def _activate(db: Session, user_id: int, plan: Plan, provider: str, source: str, amount_paise: int,
              admin_id: int | None, end_reason: str, validity_days: int | None = None,
              idempotency_key: str | None = None,
              provider_payment_id: str | None = None,
              provider_order_id: str | None = None) -> tuple[Subscription, list[int]]:
    t = now()
    capabilities.claim_poster_type(db, user_id, plan.role)
    if plan.role in users_roles.USER_ROLES:
        users_roles.grant_role(db, user_id, plan.role, source=source)
        if users_roles.get_current_role(db, user_id) is None:
            users_roles.set_current_role(db, user_id, plan.role)
    ended = _end_current(db, user_id, plan.role, end_reason)
    payment = Payment(user_id=user_id, provider=provider, provider_payment_id=provider_payment_id,
                      provider_order_id=provider_order_id, amount_paise=amount_paise,
                      currency="INR", status="INITIATED", plan_id=plan.id,
                      idempotency_key=idempotency_key or uuid.uuid4().hex, paid_at=None)
    db.add(payment)
    db.flush()
    is_lifetime_free = plan.code in (BUYER_FREE_CODE, OWNER_FREE_CODE)
    days = None if is_lifetime_free else (validity_days if validity_days is not None else plan.duration_days)
    sub = Subscription(user_id=user_id, plan_id=plan.id, payment_id=payment.id, start_date=t,
                       end_date=(t + timedelta(days=days)) if days else None, status="ACTIVE",
                       source=source, assigned_by_user_id=admin_id, updated_at=t)
    capture_subscription_snapshot(
        sub,
        plan,
        total_price_paise=plan.price_paise if source == "ADMIN" else amount_paise,
        duration_days=days,
    )
    if is_lifetime_free:
        sub.snapshot_duration_days = None
    db.add(sub)
    db.flush()
    if plan.role == "OWNER":
        _record_owner_cycle_baseline(db, user_id, sub)
    return sub, ended


def _lock_user(db: Session, user_id: int) -> User:
    user = db.query(User).filter(User.id == user_id).with_for_update().first()
    if user is None:
        raise _not_found()
    return user


def admin_assign(db: Session, admin_id: int, user_id: int, plan_code: str, reason: str,
                 validity_days: int | None = None) -> dict:
    reason = (reason or "").strip()
    if not reason:
        raise _bad("A reason is required")
    if validity_days is not None and not 1 <= validity_days <= 3650:
        raise _bad("validity_days must be between 1 and 3650")
    user = _lock_user(db, user_id)
    if user.status != "active":
        raise _bad("Only active accounts can be given a plan")
    plan = db.query(Plan).filter(Plan.code == plan_code, Plan.role.isnot(None)).first()
    if plan is None:
        raise _not_found()
    if plan_status(plan) != "ACTIVE":
        raise _bad("Only active plans can be assigned")
    if plan.code == BUYER_FREE_CODE:
        raise _bad("The free buyer tier applies automatically; end the paid plan instead")
    before = current(db, user_id, plan.role)
    sub, ended = _activate(db, user_id, plan, ADMIN_PROVIDER, "ADMIN", 0, admin_id,
                           f"Replaced by admin assignment of {plan.code}", validity_days)
    _audit(db, admin_id, "SUBSCRIPTION_ASSIGNED", f"user:{user_id}",
           {"plan_code": before[1].code, "subscription_id": before[0].id} if before else None,
           {"plan_code": plan.code, "subscription_id": sub.id, "ended": ended, "reason": reason[:500],
            "end_date": sub.end_date.isoformat() if sub.end_date else None})
    from . import email as email_svc

    email_svc.enqueue_transactional(
        db,
        user_id=user_id,
        template="SUBSCRIPTION_CONFIRMED",
        dedupe_key=f"sub:{sub.id}:confirmed",
        message=f"Your RESTAMP plan ({plan.name}) is now active on your account.",
        target_kind="ACCOUNT",
    )
    return _sub_dict(sub, plan, db.get(Payment, sub.payment_id))


def _scoped_bypass_key(user_id: int, idempotency_key: str | None) -> str | None:
    if not idempotency_key or not str(idempotency_key).strip():
        return None
    raw = f"{user_id}:{str(idempotency_key).strip()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:64]


def is_demo_payment_user_allowed(db: Session, user_id: int) -> bool:
    """Fail-closed allowlist check for server Demo Payment mode."""
    phones = parse_demo_phones(settings.DEMO_PAYMENT_PHONES)
    user_ids = parse_demo_user_ids(settings.DEMO_PAYMENT_USER_IDS)
    if not phones and not user_ids:
        return False
    if user_id in user_ids:
        return True
    if phones:
        ident = (
            db.query(AuthIdentity.provider_identifier)
            .filter(AuthIdentity.user_id == user_id, AuthIdentity.provider == "phone")
            .first()
        )
        if ident is not None and ident[0] in phones:
            return True
    return False


def generate_demo_payment_ref() -> tuple[str, str]:
    """Generate distinct unique DEMO payment & order references (never Razorpay)."""
    token = uuid.uuid4().hex.upper()[:20]
    return f"DEMO-PAY-{token}", f"DEMO-ORD-{token}"


def resolve_demo_or_bypass_mode(db: Session, user_id: int) -> tuple[str, str]:
    """Return (provider, source) for Demo Payment mode or local dev bypass.

    - RESTAMP_DEMO_PAYMENT_ENABLED=1: restricted to approved tester accounts;
      records provider='DEMO', source='DEMO'. Fails closed if allowlist empty.
    - Else local dev bypass (payment_bypass_enabled): records BYPASS/BYPASS.
    - Otherwise raises 403.
    """
    if demo_payment_enabled():
        if not is_demo_payment_user_allowed(db, user_id):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Demo payment is restricted to approved tester accounts.",
            )
        return DEMO_PROVIDER, "DEMO"
    if payment_bypass_enabled():
        return BYPASS_PROVIDER, "BYPASS"
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Payment bypass is disabled")


def bypass_activate(
    db: Session,
    user_id: int,
    plan_code: str,
    *,
    idempotency_key: str | None = None,
) -> dict:
    """Permanently removed: payment bypass is disabled. Pay via CCAvenue checkout."""
    raise HTTPException(
        status_code=status.HTTP_410_GONE,
        detail="Payment bypass has been permanently removed. Pay via CCAvenue checkout.",
    )


def _sub_for_update(db: Session, sub_id: int) -> tuple[Subscription, Plan]:
    row = (db.query(Subscription, Plan).join(Plan, Plan.id == Subscription.plan_id)
           .filter(Subscription.id == sub_id).with_for_update(of=Subscription).first())
    if row is None:
        raise _not_found()
    return row


def admin_extend(db: Session, admin_id: int, sub_id: int, days: int, reason: str) -> dict:
    if not isinstance(days, int) or not 1 <= days <= 3650:
        raise _bad("days must be between 1 and 3650")
    if not (reason or "").strip():
        raise _bad("A reason is required")
    sub, plan = _sub_for_update(db, sub_id)
    if sub.status != "ACTIVE":
        raise _bad("Only active subscriptions can be extended")
    if sub.end_date is None:
        raise _bad("This subscription has no expiry")
    before = sub.end_date
    sub.end_date = max(sub.end_date, now()) + timedelta(days=days)
    sub.updated_at = now()
    _audit(db, admin_id, "SUBSCRIPTION_EXTENDED", f"subscription:{sub.id}",
           {"end_date": before.isoformat()}, {"end_date": sub.end_date.isoformat(), "days": days, "reason": reason.strip()[:500]})
    return _sub_dict(sub, plan, db.get(Payment, sub.payment_id))


def admin_set_state(db: Session, admin_id: int, sub_id: int, action: str, reason: str) -> dict:
    """action: suspend | reactivate | cancel."""
    if action != "reactivate" and not (reason or "").strip():
        raise _bad("A reason is required")
    sub, plan = _sub_for_update(db, sub_id)
    before = sub_status(sub)
    if action == "suspend":
        if before != "ACTIVE":
            raise _bad("Only active subscriptions can be suspended")
        sub.suspended_at = now()
    elif action == "reactivate":
        if before != "SUSPENDED":
            raise _bad("Only suspended subscriptions can be reactivated")
        sub.suspended_at = None
    elif action == "cancel":
        if before in ("CANCELLED", "EXPIRED"):
            raise _bad("This subscription has already ended")
        sub.status, sub.ended_reason = "CANCELLED", (reason or "").strip()[:255]
    else:
        raise _bad("Unknown action")
    sub.updated_at = now()
    _audit(db, admin_id, f"SUBSCRIPTION_{action.upper()}", f"subscription:{sub.id}",
           {"status": before}, {"status": sub_status(sub), "reason": (reason or "").strip()[:500] or None})
    return _sub_dict(sub, plan, db.get(Payment, sub.payment_id))


def _resolve_free_plan(db: Session, role_norm: str, plan_code: str | None) -> Plan:
    """Fetch and validate an active, visible, ₹0 plan from the Admin-managed DB."""
    if plan_code:
        clean_code = str(plan_code).strip().upper()
        plan = db.query(Plan).filter(Plan.code == clean_code).first()
        if plan is None or plan.role != role_norm:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"code": "FREE_PLAN_NOT_FOUND", "message": "Selected plan was not found."},
            )
    else:
        default_code = BUYER_FREE_CODE if role_norm == "BUYER" else OWNER_FREE_CODE
        plan = db.query(Plan).filter(Plan.code == default_code).first()
        if plan is None:
            plan = (
                db.query(Plan)
                .filter(
                    Plan.role == role_norm,
                    Plan.price_paise == 0,
                    Plan.status == "ACTIVE",
                    Plan.visible.is_(True),
                    Plan.archived_at.is_(None),
                )
                .order_by(Plan.sort_order.asc(), Plan.id.asc())
                .first()
            )
        if plan is None and role_norm == "OWNER" and owner_free_limit(db) > 0:
            plan = ensure_owner_free_plan_row(db)
        if plan is None and role_norm == "BUYER":
            from . import buyer_plans as buyer_plan_svc

            plan = buyer_plan_svc._plan_row(db, buyer_plan_svc.FREE)
    if (
        plan is None
        or plan.archived_at is not None
        or plan.status != "ACTIVE"
        or not plan.visible
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "FREE_PLAN_UNAVAILABLE",
                "message": f"The {role_norm.title()} Free Plan is currently unavailable.",
            },
        )
    if int(plan.price_paise or 0) != 0:
        raise _bad("Selected plan is not a free plan. Please proceed through payment checkout.")
    return plan


def activate_free_plan(
    db: Session,
    user_id: int,
    role: str,
    *,
    plan_code: str | None = None,
    switch_current_role: bool = True,
) -> dict:
    """Server-authoritative free-plan activation for BUYER or OWNER.

    - Reads the published ₹0 plan directly from the DB (Admin is authoritative).
    - Never trusts client-supplied price or limit.
    - Never mutates the DB plan row or overrides it from .env when present.
    - Never creates a gateway payment or invoice (uses provider='FREE_PLAN',
      amount_paise=0, excluded from verified/paid totals).
    - Never downgrades an active paid plan (409 PAID_PLAN_ACTIVE).
    - Prevents duplicate activations and never resets consumed free usage.
    """
    from . import buyer_plans

    role_norm = (role or "").strip().upper()
    if role_norm not in ("BUYER", "OWNER"):
        raise _bad("Free plan activation is supported only for BUYER or OWNER.")

    user = _lock_user(db, user_id)
    if user.status != "active":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Account is not active.")

    if role_norm == "BUYER":
        if buyer_plans._active_legacy_paid(db, user_id) is not None or buyer_plans._active_paid(db, user_id) is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "PAID_PLAN_ACTIVE",
                    "message": "Your account already has an active paid Buyer plan.",
                },
            )
        plan = _resolve_free_plan(db, "BUYER", plan_code)

        existing_free = (
            db.query(Subscription)
            .filter(
                Subscription.user_id == user_id,
                Subscription.plan_id == plan.id,
            )
            .order_by(Subscription.id.desc())
            .first()
        )
        if existing_free is not None:
            if existing_free.status == "ACTIVE" and existing_free.suspended_at is None:
                users_roles.grant_role(db, user_id, "BUYER", source=FREE_PROVIDER)
                if switch_current_role:
                    users_roles.set_current_role(db, user_id, "BUYER")
                pay = db.get(Payment, existing_free.payment_id)
                out = _sub_dict(existing_free, plan, pay)
                out["already_active"] = True
                return out
            prior_status = (
                "SUSPENDED"
                if existing_free.status == "ACTIVE" and existing_free.suspended_at is not None
                else str(existing_free.status)
            )
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "FREE_PLAN_ALREADY_USED",
                    "prior_status": prior_status,
                    "message": "Your free Buyer allowance has already been used. Choose a paid plan to unlock more contacts.",
                },
            )

        from . import contact_credits as credit_svc

        credit_ent = credit_svc.summary(db, user_id)
        if (
            int(credit_ent.get("free_unlocks_total") or 0) > 0
            and int(credit_ent.get("free_unlocks_used") or 0) >= int(credit_ent.get("free_unlocks_total") or 0)
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "FREE_PLAN_ALREADY_USED",
                    "prior_status": "ALLOWANCE_EXHAUSTED",
                    "message": "Your free Buyer contact credits have already been used. Choose a paid plan to unlock more contacts.",
                },
            )

        sub, _ended = _activate(
            db,
            user_id,
            plan,
            FREE_PROVIDER,
            FREE_PROVIDER,
            0,
            None,
            "Replaced by Free Plan",
            validity_days=None,
            idempotency_key=f"free_buyer_{user_id}_{plan.id}",
        )
        pay = db.get(Payment, sub.payment_id)
        pay.status = "SUCCESS"
        pay.paid_at = now()
        db.flush()
        if switch_current_role:
            users_roles.set_current_role(db, user_id, "BUYER")
        out = _sub_dict(sub, plan, pay)
        out["already_active"] = False
        return out

    # OWNER free plan
    plan = _resolve_free_plan(db, "OWNER", plan_code)
    free_limit = (
        owner_free_limit(db)
        if plan.code == OWNER_FREE_CODE
        else (0 if plan.listing_limit is None or plan.listing_limit < 0 else max(0, int(plan.listing_limit)))
    )
    if free_limit <= 0:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "FREE_PLAN_UNAVAILABLE",
                "message": "The Owner Free Plan is currently unavailable.",
            },
        )

    capabilities.ensure_compatible(db, user_id, "OWNER")
    cur = current(db, user_id, "OWNER")
    if cur is not None:
        cur_sub, cur_plan = cur
        if cur_plan.id == plan.id:
            users_roles.grant_role(db, user_id, "OWNER", source=FREE_PROVIDER)
            if switch_current_role:
                users_roles.set_current_role(db, user_id, "OWNER")
            pay = db.get(Payment, cur_sub.payment_id)
            out = _sub_dict(cur_sub, cur_plan, pay)
            out["already_active"] = True
            return out
        cur_pay = db.get(Payment, cur_sub.payment_id)
        if cur_pay is not None and cur_pay.provider not in UNPAID_PROVIDERS:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "PAID_PLAN_ACTIVE",
                    "message": "Your account already has an active paid Owner plan.",
                },
            )

    used_free = free_owner_listing_count(db, user_id)
    prior_free = (
        db.query(Subscription.status, Subscription.suspended_at)
        .filter(Subscription.user_id == user_id, Subscription.plan_id == plan.id)
        .order_by(Subscription.id.desc())
        .first()
    )
    if prior_free is not None or used_free >= free_limit:
        if prior_free is not None:
            prior_status = (
                "SUSPENDED"
                if prior_free.status == "ACTIVE" and prior_free.suspended_at is not None
                else str(prior_free.status)
            )
        else:
            prior_status = "ALLOWANCE_EXHAUSTED"
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "FREE_PLAN_ALREADY_USED",
                "prior_status": prior_status,
                "message": "Your free Owner posting allowance has already been used. Choose a paid plan to post more properties.",
            },
        )

    sub, _ended = _activate(
        db,
        user_id,
        plan,
        FREE_PROVIDER,
        FREE_PROVIDER,
        0,
        None,
        "Activated Owner Free Plan",
        validity_days=None,
        idempotency_key=f"free_owner_{user_id}_{plan.id}",
    )
    pay = db.get(Payment, sub.payment_id)
    pay.status = "SUCCESS"
    pay.paid_at = now()
    db.flush()
    if switch_current_role:
        users_roles.set_current_role(db, user_id, "OWNER")
    out = _sub_dict(sub, plan, pay)
    out["already_active"] = False
    return out


def activate_default_free_plans(db: Session, user_id: int) -> dict[str, dict | None]:
    """Independently activate both BUYER and OWNER Free Plans during onboarding.

    Uses savepoints per role so an Admin-disabled Free Plan or already-active
    subscription for one role never blocks or affects the other role, and never
    changes the user's default active role away from BUYER. Emits structured,
    PII-free logs for every role outcome so partial failures never go unnoticed.
    """
    results: dict[str, dict | None] = {"BUYER": None, "OWNER": None}
    for role_name in ("BUYER", "OWNER"):
        plan_code = BUYER_FREE_CODE if role_name == "BUYER" else OWNER_FREE_CODE
        sp = db.begin_nested()
        try:
            activated = activate_free_plan(
                db, user_id, role_name, switch_current_role=False
            )
            sp.commit()
            results[role_name] = activated
            result_label = "already_active" if activated.get("already_active") else "activated"
            resolved_code = (activated.get("plan") or {}).get("code") or plan_code
            log.info(
                "default_free_plan_activation user_id=%s role=%s plan_code=%s result=%s reason=-",
                user_id,
                role_name,
                resolved_code,
                result_label,
                extra={
                    "event": "default_free_plan_activation",
                    "user_id": user_id,
                    "role": role_name,
                    "plan_code": resolved_code,
                    "result": result_label,
                    "reason": None,
                },
            )
        except HTTPException as exc:
            sp.rollback()
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            code = detail.get("code")
            prior_status = detail.get("prior_status")
            reason = f"{code}:{prior_status}" if (code and prior_status) else (code or f"HTTP_{exc.status_code}")
            if code in ("FREE_PLAN_UNAVAILABLE", "FREE_PLAN_ALREADY_USED", "PAID_PLAN_ACTIVE", "FREE_PLAN_NOT_FOUND"):
                log.warning(
                    "default_free_plan_activation user_id=%s role=%s plan_code=%s result=skipped reason=%s",
                    user_id,
                    role_name,
                    plan_code,
                    reason,
                    extra={
                        "event": "default_free_plan_activation",
                        "user_id": user_id,
                        "role": role_name,
                        "plan_code": plan_code,
                        "result": "skipped",
                        "reason": reason,
                    },
                )
                continue
            log.error(
                "default_free_plan_activation user_id=%s role=%s plan_code=%s result=error reason=%s",
                user_id,
                role_name,
                plan_code,
                reason,
                extra={
                    "event": "default_free_plan_activation",
                    "user_id": user_id,
                    "role": role_name,
                    "plan_code": plan_code,
                    "result": "error",
                    "reason": reason,
                },
            )
            raise
        except Exception as exc:
            sp.rollback()
            log.error(
                "default_free_plan_activation user_id=%s role=%s plan_code=%s result=error reason=%s",
                user_id,
                role_name,
                plan_code,
                exc.__class__.__name__,
                extra={
                    "event": "default_free_plan_activation",
                    "user_id": user_id,
                    "role": role_name,
                    "plan_code": plan_code,
                    "result": "error",
                    "reason": exc.__class__.__name__,
                },
            )
            raise
    return results


def activate_for_payment(db: Session, payment: Payment, plan: Plan) -> dict:
    """Activate an OWNER plan from a VERIFIED Razorpay payment row.

    The caller (payments._confirm_and_activate) holds the payment row FOR
    UPDATE and has already claimed the OWNER poster type (conflicts go to
    manual review there, never here). Idempotent: if ANY subscription already
    references this payment (even one later replaced), nothing is created
    again. Renewal/upgrade = the current OWNER plan is ended (history kept)
    and the new one starts now with the plan row's duration.
    """
    existing = db.query(Subscription).filter(Subscription.payment_id == payment.id).first()
    out = {"transaction_id": payment.provider_payment_id, "amount_paise": payment.amount_paise,
           "plan_code": plan.code}
    if existing is not None:
        return {**out, "activated": False, "subscription_id": existing.id}
    ensure_owner_plan_purchase_allowed(db, payment.user_id)
    capabilities.claim_poster_type(db, payment.user_id, "OWNER")
    t = now()
    _end_current(db, payment.user_id, "OWNER", f"Replaced by {plan.code} (payment)")
    sub = Subscription(user_id=payment.user_id, plan_id=plan.id, payment_id=payment.id, start_date=t,
                       end_date=(t + timedelta(days=plan.duration_days)) if plan.duration_days else None,
                       status="ACTIVE", source="PAYMENT", updated_at=t)
    capture_subscription_snapshot(sub, plan, total_price_paise=payment.amount_paise, duration_days=plan.duration_days)
    db.add(sub)
    db.flush()
    _record_owner_cycle_baseline(db, payment.user_id, sub)
    return {**out, "activated": True, "subscription_id": sub.id}



def my_payments(db: Session, user_id: int, page: int, page_size: int) -> tuple[list[dict], int]:
    """The caller's own payment records, newest first (read-only)."""
    base = (
        db.query(Payment, Plan.code, Plan.name, Plan.role, Subscription.id)
        .outerjoin(Plan, Plan.id == Payment.plan_id)
        .outerjoin(Subscription, Subscription.payment_id == Payment.id)
        .filter(Payment.user_id == user_id, Payment.provider != FREE_PROVIDER)
    )
    total = base.with_entities(func.count(Payment.id)).scalar() or 0
    rows = base.order_by(Payment.id.desc()).offset((page - 1) * page_size).limit(page_size).all()
    out = []
    for pay, code, name, role, sub_id in rows:
        paid = pay.status == "SUCCESS" and pay.provider not in UNPAID_PROVIDERS
        out.append({
            "id": pay.id, "plan_code": code, "plan_name": name, "plan_role": role, "provider": pay.provider,
            "paid": paid, "transaction_ref": pay.provider_payment_id if paid else None,
            "amount_paise": pay.amount_paise, "currency": pay.currency, "status": pay.status,
            "created_at": pay.created_at, "paid_at": pay.paid_at if paid else None, "subscription_id": sub_id,
        })
    return out, total
