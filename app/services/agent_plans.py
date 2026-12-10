"""RESTAMP agent (BROKER) plans — locality coverage subscriptions.

Tiers (validity from activation), mirroring the app's Agent Plan cards:
    AGENT STARTER   5 localities   ₹2,999   30 days
    AGENT PRO      10 localities   ₹6,999   30 days
    AGENT ELITE    15 localities  ₹14,999   30 days

Buying a plan (subscribe_simulated):
  1. records a payment + an ACTIVE subscription (one active agent plan at a
     time; a new purchase expires the previous one),
  2. replaces the agent's coverage with grants for every postcode of the
     chosen localities, expiring with the subscription,
  3. switches the account's current role to BROKER.

So a returning agent is recognised purely from server data: an ACTIVE,
unexpired agent subscription (status_for). Coverage stays the single source
of what the agent may browse (services/brokers.py).

Locality names are resolved by services/localities.resolve: canonical
records and aliases, spelling-insensitive, no substring matching, and only
localities an admin has left ENABLED can be newly selected. A plan's usage
is counted in distinct places (locality name keys), so "T Nagar" and
"T. Nagar" rows count once.

Unused allowance (add_localities): an agent who bought N localities but
chose fewer can add the rest later under the SAME subscription. No payment
or subscription row is written; the new grants expire with the plan (its
expiry never changes). The limit is enforced here, not only in the app. The
subscription row is locked FOR UPDATE and re-checked, so two concurrent adds
serialise and cannot both pass the limit check. No active plan -> 409, and
the app falls back to the normal purchase flow.

Admin (routers/admin.py, audited): assign localities to an agent within the
same plan limit (add_localities with actor_id), revoke one (revoke_locality:
the grant is removed, its history row is marked REVOKED, the plan is
untouched), and view an agent's coverage (admin_coverage).

PAYMENT IS SIMULATED for subscribe_simulated(), exactly like buyer plans:
provider="SIMULATED", no money is charged. The real gateway flow (Razorpay
order → signed payment → subscription + coverage) lives in
services/payments.py and activates through activate_for_payment() below.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException, status
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from ..models import (
    AgentLocationGroup,
    AuditLog,
    BrokerPostcodeAccessCurrent,
    BrokerPostcodeAccessHistory,
    DealerAreaSubscription,
    DealerFreePinGrant,
    DealerPinSubscription,
    Locality,
    Payment,
    PhysicalProperty,
    Plan,
    Postcode,
    PropertyListing,
    Subscription,
    User,
)
from . import brokers as broker_svc
from . import localities as locality_svc
from . import capabilities, users_roles


@dataclass(frozen=True)
class AgentPlan:
    code: str
    app_id: str  # the id the app uses for this plan card
    name: str
    price_paise: int
    duration_days: int
    locality_limit: int


PLANS = (
    AgentPlan("RESTAMP_AGENT_STARTER", "agent-starter", "Dealer Starter Plan", 299900, 30, 5),
    AgentPlan("RESTAMP_AGENT_PRO", "agent-pro", "Dealer Pro Plan", 699900, 30, 10),
    AgentPlan("RESTAMP_AGENT_ELITE", "agent-elite", "Dealer Elite Plan", 1499900, 30, 15),
)
# Accept either the server code or the app's card id.
BY_KEY = {**{p.code: p for p in PLANS}, **{p.app_id: p for p in PLANS}}

# Agent free trial: ONE area, no payment, no expiry (duration None), owner
# number reveals unlimited (the buyer reveal quota never applies to agents).
# Started once per account with start_trial; never purchasable through
# subscribe_simulated, and upgrading to a paid tier replaces it.
TRIAL = AgentPlan("RESTAMP_AGENT_TRIAL", "agent-trial", "Dealer Free Trial", 0, None, 1)
PIN_30 = AgentPlan("RESTAMP_AGENT_PIN_30", "agent-pin-30", "Dealer 30-Day PIN Plan", 20000, 30, 0)
PIN_60 = AgentPlan("RESTAMP_AGENT_PIN_60", "agent-pin-60", "Dealer 60-Day PIN Plan", 30000, 60, 0)
PIN_PLANS = (PIN_30, PIN_60)
PIN_PLAN_CODES = tuple(p.code for p in PIN_PLANS)
PIN_PLAN_BY_DURATION = {30: PIN_30, 60: PIN_60}
BY_KEY = {**BY_KEY, **{p.code: p for p in PIN_PLANS}, **{p.app_id: p for p in PIN_PLANS}}
BY_CODE = {p.code: p for p in (*PLANS, TRIAL, *PIN_PLANS)}
CODES = tuple(BY_CODE)

AREA_REQUIRED_CODE = "AGENT_AREA_NOT_IN_PLAN"
TRIAL_AREA_MESSAGE = (
    "Your free trial includes properties in one area. "
    "Upgrade your plan to explore properties in more areas."
)
PLAN_AREA_MESSAGE = "This property is outside the areas in your agent plan. Upgrade your plan to add more areas."


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def resolve_pin_plan(key: str, duration_days: int | None = None) -> AgentPlan | None:
    """Resolve a dynamic PIN plan by code/app_id or generic 'RESTAMP_AGENT_PIN' + duration_days."""
    if key in ("RESTAMP_AGENT_PIN", "agent-pin"):
        if duration_days not in PIN_PLAN_BY_DURATION:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="duration_days must be 30 or 60.",
            )
        return PIN_PLAN_BY_DURATION[duration_days]
    plan = BY_KEY.get(key)
    if plan is not None and plan.code in PIN_PLAN_CODES and duration_days is not None and duration_days != plan.duration_days:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"{plan.code} has a fixed {plan.duration_days}-day duration.",
        )
    return plan


def _plan_row(db: Session, plan: AgentPlan) -> Plan:
    """Get-or-create the catalogue row for an agent plan. An existing row is never
    overwritten: admins manage it (services/subscriptions.py)."""
    row = db.query(Plan).filter(Plan.code == plan.code).first()
    label = (
        f"Per-PIN Chennai coverage for {plan.duration_days} days"
        if plan.code in PIN_PLAN_CODES
        else f"{plan.locality_limit} localities"
    )
    if row is None:
        row = Plan(
            code=plan.code,
            name=plan.name,
            description=label,
            price_paise=plan.price_paise,
            duration_days=plan.duration_days,
            status="ACTIVE",
            role="BROKER",
            location_limit=None if plan.code in PIN_PLAN_CODES else plan.locality_limit,
        )
        db.add(row)
        db.flush()
    return row


def _from_row(row: Plan, sub: Subscription | None = None) -> AgentPlan:
    """The agent plan as stored: subscription snapshot takes precedence over
    mutable catalogue rows so future price changes never affect past purchases."""
    known = BY_CODE.get(row.code)
    snap_cap = bool(sub is not None and getattr(sub, "snapshot_captured", False))
    snap_limit = (
        sub.pin_count
        if (sub is not None and sub.pin_count is not None)
        else (sub.snapshot_location_limit if snap_cap else None)
    )
    snap_price = (
        sub.total_price_paise
        if (sub is not None and sub.total_price_paise is not None)
        else (sub.snapshot_price_paise if snap_cap else None)
    )
    snap_days = (
        sub.duration_days
        if (sub is not None and sub.duration_days is not None)
        else (sub.snapshot_duration_days if snap_cap else None)
    )
    limit = (
        snap_limit
        if snap_limit is not None
        else (row.location_limit if row.location_limit is not None else (known.locality_limit if known else 0))
    )
    price = int(snap_price) if snap_price is not None else int(row.price_paise)
    days = int(snap_days) if snap_days is not None else (row.duration_days if row.duration_days is not None else (known.duration_days if known else 30))
    name = (sub.snapshot_plan_name or row.name) if snap_cap else row.name
    if known is not None:
        return replace(known, name=name, price_paise=price, duration_days=days, locality_limit=limit)
    return AgentPlan(row.code, row.code.lower(), name, price, days, limit)


def _active(db: Session, user_id: int):
    """Latest ACTIVE, unexpired agent subscription -> (Subscription, AgentPlan) or None."""
    now = _now()
    rows = (
        db.query(Subscription, Plan)
        .join(Plan, Plan.id == Subscription.plan_id)
        .filter(
            Subscription.user_id == user_id,
            Subscription.status == "ACTIVE",
            or_(Plan.role == "BROKER", Plan.code.in_(CODES)),
            Subscription.suspended_at.is_(None),
            # The free trial has no end date; paid plans must not be expired.
            or_(Subscription.end_date.is_(None), Subscription.end_date > now),
        )
        .order_by(Subscription.end_date.is_(None).desc(), Subscription.end_date.desc(), Subscription.id.desc())
        .all()
    )
    if not rows:
        return None
    has_active_pins = None
    for sub, plan_row in rows:
        if plan_row.code in PIN_PLAN_CODES:
            if has_active_pins is None:
                # Legacy per-PIN rows and (q3r4s5t6u7v8) per-area rows both
                # keep a per-unit Dealer plan active.
                from . import brokers as _brokers

                has_active_pins = bool(_brokers.active_dealer_pin_subscriptions(db, user_id, now=now))
            if not has_active_pins:
                continue
        return sub, _from_row(plan_row, sub)
    return None


def format_expiry_date(expires_at: datetime) -> str:
    return expires_at.strftime("%d %B %Y")


def _remaining_validity(expires_at: datetime, now: datetime) -> tuple[int, int]:
    secs = max(0, int((expires_at - now).total_seconds()))
    if secs <= 0:
        return 0, 0
    days = (secs + 86399) // 86400
    hours = (secs + 3599) // 3600
    return days, hours


def _active_pin_subscriptions_map(
    db: Session,
    user_id: int,
    group_ids: list[int] | None = None,
    *,
    now: datetime | None = None,
) -> dict[int, DealerPinSubscription]:
    check_now = now or _now()
    q = (
        db.query(DealerPinSubscription)
        .join(Subscription, Subscription.id == DealerPinSubscription.subscription_id)
        .filter(
            DealerPinSubscription.user_id == user_id,
            DealerPinSubscription.revoked_at.is_(None),
            DealerPinSubscription.expires_at > check_now,
            Subscription.user_id == user_id,
            Subscription.status == "ACTIVE",
            Subscription.suspended_at.is_(None),
        )
    )
    if group_ids is not None:
        clean_ids = sorted({int(i) for i in group_ids})
        if not clean_ids:
            return {}
        q = q.filter(DealerPinSubscription.group_id.in_(clean_ids))
    out: dict[int, DealerPinSubscription] = {}
    for row in q.order_by(DealerPinSubscription.expires_at.desc(), DealerPinSubscription.id.desc()).all():
        gid = int(row.group_id)
        if gid not in out:
            out[gid] = row
    return out


def ensure_pin_groups_purchasable(
    db: Session,
    user_id: int,
    groups: list,
    *,
    now: datetime | None = None,
) -> None:
    """Reject (HTTP 409) if any selected PIN group is already active for this dealer."""
    check_now = now or _now()
    active_map = _active_pin_subscriptions_map(
        db, user_id, [int(g.id) for g in groups], now=check_now
    )
    if not active_map:
        return
    blocked = [g for g in groups if int(g.id) in active_map]
    if len(blocked) == 1:
        sub = active_map[int(blocked[0].id)]
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"This location is already active in your subscription until {format_expiry_date(sub.expires_at)}.",
        )
    parts = [
        f"{g.primary_name} - {g.pincode} (until {format_expiry_date(active_map[int(g.id)].expires_at)})"
        for g in blocked
    ]
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=f"Selected locations are already active in your subscription: {', '.join(parts)}.",
    )


def location_availability_map(
    db: Session,
    user_id: int,
    *,
    now: datetime | None = None,
) -> dict[int, dict]:
    """Per-group availability for Dealer Plans picker: active vs expired vs available."""
    check_now = now or _now()
    rows = (
        db.query(DealerPinSubscription, Subscription)
        .join(Subscription, Subscription.id == DealerPinSubscription.subscription_id)
        .filter(DealerPinSubscription.user_id == user_id)
        .order_by(DealerPinSubscription.expires_at.desc(), DealerPinSubscription.id.desc())
        .all()
    )
    out: dict[int, dict] = {}
    for row, parent_sub in rows:
        gid = int(row.group_id)
        is_active = (
            row.revoked_at is None
            and row.expires_at > check_now
            and parent_sub.status == "ACTIVE"
            and parent_sub.suspended_at is None
        )
        existing = out.get(gid)
        if existing is not None and existing["is_active_subscription"]:
            continue
        if is_active:
            rem_days, _ = _remaining_validity(row.expires_at, check_now)
            out[gid] = {
                "subscription_status": "ACTIVE",
                "is_active_subscription": True,
                "selectable": False,
                "purchased_at": row.purchased_at.replace(tzinfo=timezone.utc),
                "expires_at": row.expires_at.replace(tzinfo=timezone.utc),
                "remaining_days": rem_days,
                "duration_days": int(row.duration_days),
                "blocked_reason": (
                    f"This location is already active in your subscription until "
                    f"{format_expiry_date(row.expires_at)}."
                ),
            }
        elif existing is None:
            out[gid] = {
                "subscription_status": "EXPIRED",
                "is_active_subscription": False,
                "selectable": True,
                "purchased_at": row.purchased_at.replace(tzinfo=timezone.utc),
                "expires_at": row.expires_at.replace(tzinfo=timezone.utc),
                "remaining_days": 0,
                "duration_days": int(row.duration_days),
                "blocked_reason": None,
            }
    return out


def attach_location_availability(db: Session, user_id: int, items: list[dict]) -> list[dict]:
    avail = location_availability_map(db, user_id)
    enriched = []
    for item in items:
        gid = int(item["id"])
        meta = avail.get(gid)
        if meta is None:
            enriched.append(
                {
                    **item,
                    "subscription_status": "AVAILABLE",
                    "is_active_subscription": False,
                    "selectable": True,
                    "purchased_at": None,
                    "expires_at": None,
                    "remaining_days": None,
                    "duration_days": None,
                    "blocked_reason": None,
                }
            )
        else:
            enriched.append({**item, **meta})
    return enriched


def list_purchased_locations(db: Session, user_id: int) -> dict:
    """Return all active (nearest expiry first) and expired (most recent first)
    per-PIN subscriptions for the authenticated dealer only."""
    from . import location_master as lm_svc

    now = _now()
    rows = (
        db.query(DealerPinSubscription, AgentLocationGroup, Subscription)
        .join(AgentLocationGroup, AgentLocationGroup.id == DealerPinSubscription.group_id)
        .join(Subscription, Subscription.id == DealerPinSubscription.subscription_id)
        .filter(DealerPinSubscription.user_id == user_id)
        .all()
    )
    if not rows:
        return {"active_count": 0, "expired_count": 0, "active": [], "expired": []}

    catalog_by_id = {int(g["id"]): g for g in lm_svc.list_groups(db, admin=True)["items"]}
    active: list[dict] = []
    expired: list[dict] = []
    for sub, group, parent_sub in rows:
        gid = int(group.id)
        meta = catalog_by_id.get(gid)
        localities = list(meta["localities"]) if meta else [group.primary_name]
        display_name = (
            meta["display_name"] if meta else lm_svc.display_name(group.primary_name, localities, group.pincode)
        )
        locality_count = int(meta["locality_count"]) if meta else len(localities)
        is_active = (
            sub.revoked_at is None
            and sub.expires_at > now
            and parent_sub.status == "ACTIVE"
            and parent_sub.suspended_at is None
        )
        rem_days, rem_hours = _remaining_validity(sub.expires_at, now) if is_active else (0, 0)
        entry = {
            "subscription_record_id": int(sub.id),
            "subscription_id": int(sub.subscription_id),
            "payment_id": int(sub.payment_id),
            "group_id": gid,
            "pincode": broker_svc.normalize_pincode(sub.pincode or group.pincode) or sub.pincode or group.pincode,
            "primary_name": group.primary_name,
            "display_name": display_name,
            "zone": str(group.zone),
            "localities": localities,
            "locality_count": locality_count,
            "duration_days": int(sub.duration_days),
            "unit_price_paise": int(sub.unit_price_paise),
            "purchased_at": sub.purchased_at.replace(tzinfo=timezone.utc),
            "expires_at": sub.expires_at.replace(tzinfo=timezone.utc),
            "remaining_days": rem_days,
            "remaining_hours": rem_hours,
            "expiring_soon": bool(is_active and rem_days <= 5),
            "status": "ACTIVE" if is_active else "EXPIRED",
            "selectable": not is_active,
        }
        if is_active:
            active.append(entry)
        else:
            expired.append(entry)

    active.sort(key=lambda r: (r["expires_at"], r["display_name"].lower()))
    expired.sort(key=lambda r: (r["expires_at"], r["purchased_at"]), reverse=True)
    return {
        "active_count": len(active),
        "expired_count": len(expired),
        "active": active,
        "expired": expired,
    }


NOT_SERVED = "None of the chosen localities are served yet."
NOT_AVAILABLE = "None of the chosen localities are available for agents."


def _clean_names(localities: list[str]) -> list[str]:
    return list(dict.fromkeys(n.strip() for n in localities if n and n.strip()))


def _slots(db: Session, postcode_ids) -> dict[str, str]:
    """{slot key: label} for granted postcodes — what a plan's location
    limit counts. ONE slot per Agent Location Master PIN-code group, however
    many localities that PIN code has (adding localities to a PIN code never
    uses more slots). Postcodes outside the master (older grants) keep the
    previous per-locality key, so existing entitlements are never reduced."""
    from . import location_master as lm_svc

    ids = sorted({int(i) for i in postcode_ids})
    groups = lm_svc.groups_for_postcodes(db, ids)
    out = {f"pin:{g.pincode}": f"{g.primary_name} - {g.pincode}" for g in groups.values()}
    out.update(locality_svc.postcode_keys(db, [i for i in ids if i not in groups]))
    return out


def _granted_usage(db: Session, postcode_ids) -> int:
    """Slots ALREADY-GRANTED coverage uses: the smaller of the PIN-group count
    (_slots) and the previous per-locality count (postcode_keys).

    Grandfathering: before the Agent Location Master, a locality spanning
    several PIN codes used ONE slot. Counting existing grants with the new
    per-PIN rule alone could silently cut an existing agent's remaining slots,
    so existing coverage is never counted higher than the previous rule did.
    NEW choices (purchases, trial, additions) are still counted per PIN group.
    Limitation: where a locality spans several PINs this can leave an agent
    one slot more than the strict PIN rule would (never fewer than before)."""
    ids = sorted({int(i) for i in postcode_ids})
    if not ids:
        return 0
    return min(len(_slots(db, ids)), len(locality_svc.postcode_keys(db, ids)))


def _covered(db: Session, user_id: int) -> dict[str, str]:
    """{slot key: label} the agent covers now (unexpired grants)."""
    return _slots(db, broker_svc.active_postcode_ids(db, user_id))


def _covered_groups(db: Session, user_id: int) -> list[dict]:
    """The Agent Location Master groups the agent covers (stable ids)."""
    from . import location_master as lm_svc

    groups = lm_svc.groups_for_postcodes(db, broker_svc.active_postcode_ids(db, user_id))
    return sorted(
        ({"id": int(g.id), "pincode": g.pincode, "primary_name": g.primary_name, "zone": g.zone,
          "is_active": bool(g.is_active)}
         for g in groups.values()),
        key=lambda g: g["pincode"],
    )


def _group_choice(db: Session, group_ids) -> tuple[list, list[str], list[str]]:
    """Chosen Agent Location Master groups -> (published active groups,
    labels, unknown ids as strings). Read only: a group whose PIN has no
    postcodes row yet is still a valid choice (see _materialize). Ids are the
    stable group ids from /locations/agent-groups."""
    from . import location_master as lm_svc

    found, unknown = lm_svc.resolve_group_ids(db, group_ids)
    return found, [f"{g.primary_name} - {g.pincode}" for g in found], [str(i) for i in unknown]


def _group_key(g) -> str:
    return f"pin:{g.pincode}"


def _materialize(db: Session, groups) -> list[int]:
    """Postcode ids to grant for these groups, linking/creating each PIN's
    postcodes row (location_master.ensure_group_postcode). Call ONLY on a
    grant path and only AFTER the plan limit has passed."""
    from . import location_master as lm_svc

    return sorted({lm_svc.ensure_group_postcode(db, int(g.id)) for g in groups})


def _check_limit(db: Session, plan: AgentPlan, kept_ids, extra_keys, noun: str) -> None:
    """Renewal-aware limit: coverage the agent ALREADY holds and chose again
    (``kept_ids``) is counted with the grandfathered rule (_granted_usage);
    everything else (``extra_keys``, PIN-group / locality slot keys) counts
    one slot each under the PIN rule. Raises 422; nothing is written."""
    if _granted_usage(db, kept_ids) + len(extra_keys) > plan.locality_limit:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"{plan.name} covers up to {plan.locality_limit} {noun}.",
        )


def _split(resolved: list) -> tuple[list, list[str], list[str]]:
    ok = [r for r in resolved if r.status == "ok"]
    unknown = [r.requested for r in resolved if r.status == "unknown"]
    unavailable = [r.requested for r in resolved if r.status == "unavailable"]
    return ok, unknown, unavailable


def _refuse_when_nothing_usable(ok: list, unavailable: list[str]) -> None:
    if not ok:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=NOT_AVAILABLE if unavailable else NOT_SERVED,
        )


def catalogue() -> list[dict]:
    """The purchasable agent plan cards (the free trial is not sold)."""
    return [
        {
            "code": p.code,
            "app_id": p.app_id,
            "name": p.name,
            "price_paise": p.price_paise,
            "duration_days": p.duration_days,
            "locality_limit": p.locality_limit,
        }
        for p in PLANS
    ]


def status_for(db: Session, user_id: int) -> dict:
    """The caller's agent plan (or has_plan=False) plus covered localities."""
    from . import free_allowances

    free_limit = free_allowances.get_allowance(db, "BROKER")
    free_used = free_allowances.dealer_free_used(db, user_id)
    free_rem = max(0, free_limit - free_used)
    active = _active(db, user_id)
    if active is None:
        return {
            "has_plan": False,
            "free_slots_total": free_limit,
            "free_slots_used": free_used,
            "free_slots_remaining": free_rem,
        }
    sub, plan = active
    localities = sorted(_covered(db, user_id).values())
    groups = _covered_groups(db, user_id)
    used = _granted_usage(db, broker_svc.active_postcode_ids(db, user_id))
    is_trial_plan = plan.code == TRIAL.code
    eff_limit = free_limit if is_trial_plan else plan.locality_limit
    eff_remaining = free_rem if is_trial_plan else max(0, plan.locality_limit - used)
    return {
        "has_plan": True,
        "plan_code": plan.code,
        "plan_id": plan.app_id,
        "plan_name": plan.name,
        "price_paise": int(sub.total_price_paise) if sub.total_price_paise is not None else plan.price_paise,
        "duration_days": int(sub.duration_days) if sub.duration_days is not None else plan.duration_days,
        "pin_count": int(sub.pin_count) if sub.pin_count is not None else None,
        "unit_price_paise": int(sub.unit_price_paise) if sub.unit_price_paise is not None else None,
        "total_price_paise": int(sub.total_price_paise) if sub.total_price_paise is not None else None,
        "locality_limit": eff_limit,
        "start_date": sub.start_date,
        "valid_until": sub.end_date,
        "is_trial": is_trial_plan,
        "localities": localities,
        "location_groups": groups,
        "group_ids": [g["id"] for g in groups],
        "localities_remaining": eff_remaining,
        "free_slots_total": free_limit,
        "free_slots_used": free_used,
        "free_slots_remaining": free_rem,
    }


def _resolve_choice(
    db: Session, plan: AgentPlan, localities: list[str], group_ids=None,
    *, user_id: int | None = None, materialize: bool = True,
) -> tuple[list[int], list[str], list[str], list[str]]:
    """Validate a locality choice against the plan's limit: (postcode_ids,
    canonical names, unmatched, unavailable). Raises 422 when nothing is
    usable or the limit would be exceeded. ``group_ids`` (Agent Location
    Master PIN groups) take precedence over names.

    Renewal grandfathering (``user_id``): chosen coverage the agent ALREADY
    holds (unexpired grants) is counted with _granted_usage, so renewing the
    exact same multi-PIN coverage is never refused only because the PIN rule
    counts it higher than the previous rule did; anything NEW in the choice
    counts one slot per PIN group. Without user_id everything counts as new.

    ``materialize=False`` (checkout creation) validates without writing; the
    group path's postcode ids are then []. With materialize (grant paths),
    postcodes rows are linked/created only after the limit has passed."""
    existing = set(broker_svc.active_postcode_ids(db, user_id)) if user_id else set()
    if group_ids:
        groups, labels, unknown = _group_choice(db, group_ids)
        if not groups:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=NOT_SERVED)
        kept = sorted({int(g.postcode_id) for g in groups
                       if g.postcode_id is not None and int(g.postcode_id) in existing})
        kept_keys = set(_slots(db, kept))
        extra = {_group_key(g) for g in groups
                 if g.postcode_id is None or int(g.postcode_id) not in existing} - kept_keys
        _check_limit(db, plan, kept, extra, "locations")
        postcode_ids = _materialize(db, groups) if materialize else []
        return postcode_ids, sorted(labels), unknown, []
    names = _clean_names(localities)
    if not names:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Choose at least one locality.",
        )
    resolved = locality_svc.resolve(db, names)
    ok, unmatched, unavailable = _split(resolved)
    if len(names) > plan.locality_limit or len({r.key for r in ok}) > plan.locality_limit:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"{plan.name} covers up to {plan.locality_limit} localities.",
        )
    _refuse_when_nothing_usable(ok, unavailable)
    postcode_ids = sorted({pid for r in ok for pid in r.postcode_ids})
    # p2q3r4s5t6u7: the legacy locality-name path must obey the same
    # district coverage gate as PIN groups. A PIN is grantable only if it is
    # a published Agent Location Master group in a LIVE district.
    from . import location_master as lm_svc

    by_pc = lm_svc.groups_for_postcodes(db, postcode_ids)
    live_groups, _unknown = lm_svc.resolve_group_ids(db, [int(g.id) for g in by_pc.values()])
    live_pcs = {int(g.postcode_id) for g in live_groups if g.postcode_id is not None}
    postcode_ids = [p for p in postcode_ids if p in live_pcs]
    if not postcode_ids:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=NOT_SERVED)
    kept = [p for p in postcode_ids if p in existing]
    extra = set(_slots(db, [p for p in postcode_ids if p not in existing])) - set(_slots(db, kept))
    _check_limit(db, plan, kept, extra, "localities")
    canonical = sorted({r.name for r in ok if r.name})
    return postcode_ids, canonical, unmatched, unavailable


def _activate(
    db: Session,
    user_id: int,
    plan: AgentPlan,
    postcode_ids: list[int],
    payment_id: int,
    now: datetime,
    *,
    duration_days: int | None = None,
    pin_count: int | None = None,
    unit_price_paise: int | None = None,
    total_price_paise: int | None = None,
    source: str | None = None,
    pin_groups: list | None = None,
) -> None:
    """Activate an agent plan from a payment row.

    For configurable per-PIN plans (`pin_groups` given), each PIN code retains an
    independent subscription period (`dealer_pin_subscriptions`) and independent
    expiry in `broker_postcode_access_current`; active subscriptions on other
    PIN codes are preserved untouched, while any already-active chosen PIN is
    refused with HTTP 409.
    """
    # Dealer XOR Owner: refuse (409) before any write when the account is an
    # Owner; otherwise record BROKER as the poster type.
    capabilities.claim_poster_type(db, user_id, "BROKER")
    eff_days = int(duration_days if duration_days is not None else plan.duration_days)
    end = now + timedelta(days=eff_days)

    if pin_groups is not None:
        db.query(User.id).filter(User.id == user_id).with_for_update().one()
        ensure_pin_groups_purchasable(db, user_id, pin_groups, now=now)
        # Expire only legacy/trial non-PIN subscriptions when upgrading to PIN plans.
        legacy_codes = tuple(c for c in CODES if c not in PIN_PLAN_CODES)
        expired_legacy = (
            db.query(Subscription)
            .filter(
                Subscription.user_id == user_id,
                Subscription.status == "ACTIVE",
                Subscription.plan_id.in_(db.query(Plan.id).filter(Plan.code.in_(legacy_codes)).scalar_subquery()),
            )
            .update({Subscription.status: "EXPIRED"}, synchronize_session=False)
        )
        if expired_legacy:
            active_pin_pids = broker_svc.active_pin_postcode_ids(db, user_id, now=now)
            q_clear = db.query(BrokerPostcodeAccessCurrent).filter(
                BrokerPostcodeAccessCurrent.broker_user_id == user_id
            )
            if active_pin_pids:
                q_clear = q_clear.filter(~BrokerPostcodeAccessCurrent.postcode_id.in_(active_pin_pids))
            q_clear.delete(synchronize_session=False)
        from . import subscriptions as sub_svc

        plan_row = _plan_row(db, plan)
        sub = Subscription(
            user_id=user_id,
            plan_id=plan_row.id,
            payment_id=payment_id,
            start_date=now,
            end_date=end,
            status="ACTIVE",
            source=source,
            pin_count=pin_count,
            duration_days=eff_days,
            unit_price_paise=unit_price_paise,
            total_price_paise=total_price_paise,
        )
        sub_svc.capture_subscription_snapshot(sub, plan_row, total_price_paise=total_price_paise, duration_days=eff_days)
        db.add(sub)
        db.flush()

        target_pids = sorted({int(p) for p in postcode_ids})
        if target_pids:
            (
                db.query(BrokerPostcodeAccessHistory)
                .filter(
                    BrokerPostcodeAccessHistory.broker_user_id == user_id,
                    BrokerPostcodeAccessHistory.postcode_id.in_(target_pids),
                    BrokerPostcodeAccessHistory.status == "ACTIVE",
                )
                .update(
                    {
                        BrokerPostcodeAccessHistory.status: "EXPIRED",
                        BrokerPostcodeAccessHistory.revoked_at: now,
                        BrokerPostcodeAccessHistory.revoked_by: user_id,
                    },
                    synchronize_session=False,
                )
            )
            db.query(BrokerPostcodeAccessCurrent).filter(
                BrokerPostcodeAccessCurrent.broker_user_id == user_id,
                BrokerPostcodeAccessCurrent.postcode_id.in_(target_pids),
            ).delete(synchronize_session=False)
            _grant(db, user_id, user_id, target_pids, now, end, f"Agent plan purchase ({plan.code})")

        unit_snapshot = int(unit_price_paise if unit_price_paise is not None else plan.price_paise)
        for grp in pin_groups:
            db.add(
                DealerPinSubscription(
                    user_id=user_id,
                    group_id=int(grp.id),
                    pincode=grp.pincode,
                    subscription_id=sub.id,
                    payment_id=payment_id,
                    duration_days=eff_days,
                    unit_price_paise=unit_snapshot,
                    purchased_at=now,
                    expires_at=end,
                )
            )
    else:
        (
            db.query(Subscription)
            .filter(
                Subscription.user_id == user_id,
                Subscription.status == "ACTIVE",
                Subscription.plan_id.in_(db.query(Plan.id).filter(Plan.code.in_(CODES)).scalar_subquery()),
            )
            .update({Subscription.status: "EXPIRED"}, synchronize_session=False)
        )
        from . import subscriptions as sub_svc

        plan_row = _plan_row(db, plan)
        sub = Subscription(
            user_id=user_id,
            plan_id=plan_row.id,
            payment_id=payment_id,
            start_date=now,
            end_date=end,
            status="ACTIVE",
            source=source,
            pin_count=pin_count,
            duration_days=eff_days,
            unit_price_paise=unit_price_paise,
            total_price_paise=total_price_paise,
        )
        sub_svc.capture_subscription_snapshot(sub, plan_row, total_price_paise=total_price_paise, duration_days=eff_days)
        db.add(sub)
        (
            db.query(BrokerPostcodeAccessHistory)
            .filter(
                BrokerPostcodeAccessHistory.broker_user_id == user_id,
                BrokerPostcodeAccessHistory.status == "ACTIVE",
            )
            .update(
                {
                    BrokerPostcodeAccessHistory.status: "EXPIRED",
                    BrokerPostcodeAccessHistory.revoked_at: now,
                    BrokerPostcodeAccessHistory.revoked_by: user_id,
                },
                synchronize_session=False,
            )
        )
        db.query(BrokerPostcodeAccessCurrent).filter(
            BrokerPostcodeAccessCurrent.broker_user_id == user_id
        ).delete(synchronize_session=False)
        _grant(db, user_id, user_id, postcode_ids, now, end, f"Agent plan purchase ({plan.code})")

    users_roles.set_current_role(db, user_id, "BROKER")
    db.flush()


def _resolve_pin_groups_strict(db: Session, group_ids) -> list:
    from . import location_master as lm_svc

    ids = sorted({int(i) for i in group_ids or [] if str(i).strip().isdigit()})
    if not ids:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Choose at least one active PIN location.",
        )
    groups, unknown = lm_svc.resolve_group_ids(db, ids)
    if unknown or len(groups) != len(ids):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="One or more selected PIN locations are unavailable.",
        )
    return groups


def subscribe_simulated(
    db: Session,
    user_id: int,
    key: str,
    localities: list[str],
    group_ids=None,
    *,
    duration_days: int | None = None,
    area_ids=None,
) -> dict:
    """Activate an agent plan for the chosen PIN-code groups. PAYMENT IS SIMULATED.
    Development environments only: refused (403) in production/staging."""
    from .buyer_plans import require_simulated_purchase_allowed
    from . import agent_pricing

    require_simulated_purchase_allowed()
    plan = resolve_pin_plan(key, duration_days)
    if plan is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    if area_ids:
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail="Area-based dealer purchases are deprecated. Please select PIN-code groups (group_ids).",
        )

    pin_groups = None
    if plan.code in PIN_PLAN_CODES:
        db.query(User.id).filter(User.id == user_id).with_for_update().one()
        groups = _resolve_pin_groups_strict(db, group_ids)
        ensure_pin_groups_purchasable(db, user_id, groups)
        pin_groups = groups
        pin_count = len(groups)
        unit_price_paise, amount_paise = agent_pricing.calculate_total(db, plan.duration_days, pin_count)
        postcode_ids = _materialize(db, groups)
        unmatched, unavailable = [], []
        snap_days = plan.duration_days
        snap_pins = pin_count
    else:
        postcode_ids, _canonical, unmatched, unavailable = _resolve_choice(
            db, plan, localities, group_ids, user_id=user_id
        )
        row_tmp = _plan_row(db, plan)
        amount_paise = int(row_tmp.price_paise)
        unit_price_paise = None
        snap_days = plan.duration_days
        snap_pins = None

    row = _plan_row(db, plan)
    now = _now()
    payment = Payment(
        user_id=user_id,
        provider="SIMULATED",
        provider_payment_id=f"SIM-{uuid.uuid4().hex[:16]}",
        amount_paise=amount_paise,
        currency="INR",
        status="SUCCESS",
        plan_id=row.id,
        idempotency_key=uuid.uuid4().hex,
        paid_at=now,
    )
    db.add(payment)
    db.flush()

    _activate(
        db,
        user_id,
        plan,
        postcode_ids,
        payment.id,
        now,
        duration_days=snap_days,
        pin_count=snap_pins,
        unit_price_paise=unit_price_paise,
        total_price_paise=amount_paise if snap_pins is not None else None,
        source="SIMULATED",
        pin_groups=pin_groups,
    )

    result = status_for(db, user_id)
    result["transaction_id"] = payment.provider_payment_id
    result["amount_paise"] = amount_paise
    result["unmatched_localities"] = unmatched
    result["unavailable_localities"] = unavailable
    result["simulated"] = True
    return result


def bypass_purchase_pins(
    db: Session,
    user_id: int,
    duration_days: int,
    group_ids,
    *,
    idempotency_key: str | None = None,
    area_ids=None,
) -> dict:
    """TEMPORARY payment bypass for Dealer per-PIN plans (no gateway).
    Buys PIN-code groups (``group_ids``); ``area_ids`` are deprecated (410 Gone).

    The same server rules as a real checkout + verify, minus the money:
    - only while config.payment_bypass_enabled() (never in production);
    - the caller's CURRENT role must be BROKER (a Buyer/Owner session is
      refused with 403, like the other poster-plan bypasses);
    - 30/60-day plan resolved server-side; every group id must be an active
      Agent Location Master group (422 otherwise); groups already active for
      this dealer are refused with 409 (checked under the user row lock, so a
      different idempotency key can never create a second active row);
    - the price comes from the admin PIN pricing (agent_pricing), never the
      client; the payment row is provider BYPASS, status INITIATED (never
      SUCCESS: bypass purchases are not counted as paid);
    - a replay with the same idempotency key returns the original purchase
      (already_active=True) and writes nothing.
    Flushes; the caller commits.
    """
    from . import agent_pricing
    from . import subscriptions as sub_svc

    # Deprecated area payloads (alone or mixed with group_ids) are refused
    # first, so neither an idempotent replay nor a partial PIN purchase can
    # slip through a request that still carries area_ids.
    if area_ids:
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail="Area-based dealer purchases are deprecated. Please select PIN-code groups (group_ids).",
        )
    provider, source = sub_svc.resolve_demo_or_bypass_mode(db, user_id)
    if duration_days not in (30, 60):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="duration_days must be 30 or 60")
    plan = resolve_pin_plan(f"RESTAMP_AGENT_PIN_{duration_days}", duration_days)
    if plan is None or plan.code not in PIN_PLAN_CODES:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    db.query(User.id).filter(User.id == user_id).with_for_update().one()

    scoped_key = sub_svc._scoped_bypass_key(user_id, idempotency_key)
    if scoped_key is not None:
        prev = (
            db.query(Payment)
            .filter(Payment.user_id == user_id, Payment.idempotency_key == scoped_key)
            .first()
        )
        if prev is not None:
            prev_sub = db.query(Subscription).filter(Subscription.payment_id == prev.id).first()
            if prev_sub is not None:
                return _pin_purchase_result(db, user_id, prev, prev_sub, already_active=True)

    if users_roles.get_current_role(db, user_id) != "BROKER":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="BROKER role required")

    groups = _resolve_pin_groups_strict(db, group_ids)
    ensure_pin_groups_purchasable(db, user_id, groups)
    pin_count = len(groups)
    unit_p, total_p = agent_pricing.calculate_total(db, plan.duration_days, pin_count)
    postcode_ids = _materialize(db, groups)
    now_p = _now()
    demo_pay, demo_order = (
        sub_svc.generate_demo_payment_ref() if provider == sub_svc.DEMO_PROVIDER else (None, None)
    )
    pay_p = Payment(
        user_id=user_id, provider=provider, provider_payment_id=demo_pay, provider_order_id=demo_order,
        amount_paise=total_p, currency="INR", status="INITIATED", plan_id=_plan_row(db, plan).id,
        idempotency_key=scoped_key or uuid.uuid4().hex,
    )
    db.add(pay_p)
    db.flush()
    _activate(
        db,
        user_id,
        plan,
        postcode_ids,
        pay_p.id,
        now_p,
        duration_days=plan.duration_days,
        pin_count=pin_count,
        unit_price_paise=unit_p,
        total_price_paise=total_p,
        source=source,
        pin_groups=groups,
    )
    sub_p = db.query(Subscription).filter(Subscription.payment_id == pay_p.id).one()
    from . import email as email_svc

    email_svc.enqueue_transactional(
        db,
        user_id=user_id,
        template="SUBSCRIPTION_CONFIRMED",
        dedupe_key=f"sub:{sub_p.id}:confirmed",
        message=f"Your RESTAMP Dealer plan ({plan.name}) for {pin_count} PIN code(s) is now active.",
        target_kind="ACCOUNT",
    )
    return _pin_purchase_result(db, user_id, pay_p, sub_p, already_active=False)


def _pin_purchase_result(db: Session, user_id: int, payment, sub, *, already_active: bool) -> dict:
    """Current dealer plan status plus THIS purchase's own facts."""
    from . import subscriptions as sub_svc

    rows = (
        db.query(DealerPinSubscription)
        .filter(DealerPinSubscription.subscription_id == sub.id)
        .order_by(DealerPinSubscription.pincode)
        .all()
    )
    area_rows = (
        db.query(DealerAreaSubscription)
        .filter(DealerAreaSubscription.subscription_id == sub.id)
        .order_by(DealerAreaSubscription.area_name)
        .all()
    )
    if area_rows:
        rows = area_rows
    result = status_for(db, user_id)
    is_demo = payment.provider == sub_svc.DEMO_PROVIDER
    result.update({
        "already_active": already_active,
        "bypass": True,
        "demo_mode": is_demo,
        "payment_provider": payment.provider,
        "transaction_id": payment.provider_payment_id or f"BYPASS-{payment.id}",
        "amount_paise": int(payment.amount_paise),
        "purchase": {
            "subscription_id": int(sub.id),
            "duration_days": int(sub.duration_days or 0),
            "pin_count": len(rows),
            "unit_price_paise": int(sub.unit_price_paise) if sub.unit_price_paise is not None else None,
            "total_price_paise": int(payment.amount_paise),
            "start_date": sub.start_date,
            "expires_at": sub.end_date,
            "group_ids": [int(r.group_id) for r in rows],
            "pincodes": [r.pincode for r in rows],
            "area_ids": [int(r.record_id) for r in area_rows],
            "areas": [r.area_name for r in area_rows],
        },
    })
    return result


def activate_for_payment(
    db: Session,
    payment: Payment,
    plan: AgentPlan,
    localities: list[str],
    group_ids=None,
    *,
    order_notes: dict | None = None,
) -> dict:
    """Activate an agent plan from a verified payment row (real payment flow).

    The locality choice is re-validated here against the plan's limit — the
    server decides what is grantable, never the client. Idempotent: an ACTIVE
    subscription already tied to this payment returns the current status
    (activated=False) without touching coverage again. The caller must hold
    the payment row locked (FOR UPDATE) so a concurrent verify and webhook
    cannot both activate."""
    existing = (
        db.query(Subscription)
        # ANY subscription for this payment (even one later replaced/expired):
        # a re-sent verify or webhook must never activate the same payment twice.
        .filter(Subscription.payment_id == payment.id)
        .first()
    )
    if existing is not None:
        result = status_for(db, payment.user_id)
        result["transaction_id"] = payment.provider_payment_id
        result["amount_paise"] = payment.amount_paise
        result["activated"] = False
        return result
    pin_groups = None
    if plan.code in PIN_PLAN_CODES:
        notes = order_notes or {}
        try:
            snap_days = int(notes.get("duration_days", plan.duration_days))
            snap_pins = int(notes.get("pin_count", 0))
            unit_price_paise = int(notes.get("unit_price_paise", -1))
            total_price_paise = int(notes.get("total_price_paise", -1))
        except (TypeError, ValueError):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This payment's order pricing snapshot is invalid. Contact support.",
            )
        db.query(User.id).filter(User.id == payment.user_id).with_for_update().one()
        groups = _resolve_pin_groups_strict(db, group_ids)
        ensure_pin_groups_purchasable(db, payment.user_id, groups)
        if (
            snap_days != plan.duration_days
            or snap_pins != len(groups)
            or unit_price_paise < 0
            or total_price_paise != int(payment.amount_paise)
            or snap_pins * unit_price_paise != total_price_paise
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This payment's order does not match the selected PIN pricing. Contact support.",
            )
        pin_groups = groups
        postcode_ids = _materialize(db, groups)
        unmatched, unavailable = [], []
    else:
        postcode_ids, _canonical, unmatched, unavailable = _resolve_choice(
            db, plan, localities, group_ids, user_id=payment.user_id
        )
        snap_days = plan.duration_days
        snap_pins = None
        unit_price_paise = None
        total_price_paise = None
    now = _now()
    _activate(
        db,
        payment.user_id,
        plan,
        postcode_ids,
        payment.id,
        now,
        duration_days=snap_days,
        pin_count=snap_pins,
        unit_price_paise=unit_price_paise,
        total_price_paise=total_price_paise,
        source="PAYMENT",
        pin_groups=pin_groups,
    )
    result = status_for(db, payment.user_id)
    result["transaction_id"] = payment.provider_payment_id
    result["amount_paise"] = payment.amount_paise
    result["unmatched_localities"] = unmatched
    result["unavailable_localities"] = unavailable
    result["activated"] = True
    return result


def _grant(db: Session, user_id: int, actor_id: int, postcode_ids, now, end, reason: str) -> None:
    for pid in postcode_ids:
        db.add(
            BrokerPostcodeAccessCurrent(
                broker_user_id=user_id,
                postcode_id=pid,
                granted_by=actor_id,
                granted_at=now,
                expires_at=end,
            )
        )
        db.add(
            BrokerPostcodeAccessHistory(
                broker_user_id=user_id,
                postcode_id=pid,
                granted_by=actor_id,
                granted_at=now,
                status="ACTIVE",
                reason=reason,
            )
        )


def _lock_active(db: Session, user_id: int):
    """Active plan with its subscription row locked FOR UPDATE, re-checked
    after the lock (a concurrent purchase may have replaced it). 409 if none."""
    active = _active(db, user_id)
    if active is not None:
        sub, plan = active
        sub = db.query(Subscription).filter(Subscription.id == sub.id).with_for_update().one()
        db.refresh(sub)
        if sub.status == "ACTIVE" and (sub.end_date is None or sub.end_date > _now()):
            return sub, plan
    raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="No active agent plan")


def add_localities(
    db: Session, user_id: int, localities: list[str], *, actor_id: int | None = None, group_ids=None
) -> dict:
    """Add localities to the agent's ACTIVE plan, within its limit.

    No payment and no new subscription: the unused allowance was already paid
    for, and the plan's expiry is unchanged. Already-covered places are
    skipped (no duplicate grants). Unknown and admin-disabled names are
    listed in the result and never granted. Raises 409 without an active
    plan, 422 when nothing chosen is usable or the plan limit would be
    exceeded (nothing is written in either case). `actor_id` is the admin
    when an admin assigns on the agent's behalf (audited); default: the agent.
    """
    names = _clean_names(localities or [])
    if not names and not group_ids:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Choose at least one locality.",
        )
    if actor_id is not None and db.query(User.id).filter(User.id == user_id).first() is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    sub, plan = _lock_active(db, user_id)

    groups: list = []
    chosen_ids: list[int] = []
    if group_ids:
        groups, _labels, unmatched = _group_choice(db, group_ids)
        unavailable: list[str] = []
        if not groups:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=NOT_SERVED)
    else:
        resolved = locality_svc.resolve(db, names)
        ok, unmatched, unavailable = _split(resolved)
        _refuse_when_nothing_usable(ok, unavailable)
        chosen_ids = [pid for r in ok for pid in r.postcode_ids]

    # LOCKING read: under REPEATABLE READ a plain read would reuse the
    # snapshot taken before the plan lock was granted and miss grants a
    # concurrent add just committed (letting both exceed the limit).
    current_ids = {
        int(r[0])
        for r in db.query(BrokerPostcodeAccessCurrent.postcode_id)
        .filter(BrokerPostcodeAccessCurrent.broker_user_id == user_id, broker_svc._grant_is_active())
        .with_for_update()
        .all()
    }
    current = _slots(db, current_ids)
    if group_ids:
        new_groups = [g for g in groups if g.postcode_id is None or int(g.postcode_id) not in current_ids]
        added = {_group_key(g): f"{g.primary_name} - {g.pincode}" for g in new_groups
                 if _group_key(g) not in current}
    else:
        new_ids = sorted({pid for pid in chosen_ids if pid not in current_ids})
        added = {k: n for k, n in _slots(db, new_ids).items() if k not in current}
    # Existing grants are grandfathered (_granted_usage); additions per PIN group.
    if plan.code == TRIAL.code:
        from . import free_allowances

        free_limit = free_allowances.get_allowance(db, "BROKER")
        free_used = free_allowances.dealer_free_used(db, user_id)
        if free_used + len(added) > free_limit:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"{plan.name} covers up to {free_limit} localities.",
            )
    else:
        _check_limit(db, plan, current_ids, added, "localities")
    if group_ids:
        # Only now (limit passed) link/create the PINs' postcodes rows.
        new_ids = [pid for pid in _materialize(db, new_groups) if pid not in current_ids]

    by_admin = actor_id is not None
    actor = actor_id if by_admin else user_id
    if new_ids:
        now = _now()
        # An old, expired grant for the same postcode would collide with the
        # (broker, postcode) primary key; it no longer counts, so replace it.
        db.query(BrokerPostcodeAccessCurrent).filter(
            BrokerPostcodeAccessCurrent.broker_user_id == user_id,
            BrokerPostcodeAccessCurrent.postcode_id.in_(new_ids),
        ).delete(synchronize_session=False)
        reason = (
            f"Locality added under active plan ({plan.code})"
            if not by_admin
            else f"Assigned by admin under active plan ({plan.code})"
        )
        _grant(db, user_id, actor, new_ids, now, sub.end_date, reason)
        if plan.code == TRIAL.code:
            from . import location_master as lm_svc

            grps = new_groups if group_ids else list(lm_svc.groups_for_postcodes(db, new_ids).values())
            for grp in grps:
                exists_g = (
                    db.query(DealerFreePinGrant.id)
                    .filter(DealerFreePinGrant.user_id == user_id, DealerFreePinGrant.group_id == int(grp.id))
                    .first()
                )
                if exists_g is None:
                    db.add(
                        DealerFreePinGrant(
                            user_id=user_id,
                            group_id=int(grp.id),
                            pincode=grp.pincode,
                            postcode_id=grp.postcode_id,
                            subscription_id=sub.id,
                            granted_at=now,
                        )
                    )
        if by_admin:
            db.add(AuditLog(
                user_id=actor,
                action="AGENT_LOCALITY_ASSIGNED",
                entity="broker_coverage",
                before_json={"agent_user_id": user_id, "localities": sorted(current.values())},
                after_json={"agent_user_id": user_id, "added": sorted(added.values()), "plan_code": plan.code},
                created_at=now,
            ))
        db.flush()

    result = status_for(db, user_id)
    result["added_localities"] = sorted(added.values())
    result["unmatched_localities"] = unmatched
    result["unavailable_localities"] = unavailable
    return result


def revoke_locality(db: Session, admin_id: int, agent_id: int, locality_id: int, reason: str | None) -> dict:
    """Admin removes one place from an agent's coverage. The grants are
    removed from the current table only; their history rows are marked
    REVOKED (who/when kept). The plan, its payment and expiry are untouched,
    and the freed slot can be used again. 404 if the agent doesn't cover it."""
    loc = db.query(Locality).filter(Locality.id == locality_id).first()
    if loc is None or db.query(User.id).filter(User.id == agent_id).first() is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    key = locality_svc.name_key(loc.name)
    rows = (
        db.query(BrokerPostcodeAccessCurrent.postcode_id, Locality.name)
        .join(Postcode, Postcode.id == BrokerPostcodeAccessCurrent.postcode_id)
        .join(Locality, Locality.id == Postcode.locality_id)
        .filter(BrokerPostcodeAccessCurrent.broker_user_id == agent_id)
        .with_for_update()
        .all()
    )
    ids = sorted(int(pid) for pid, name in rows if locality_svc.name_key(name) == key)
    if not ids:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    now = _now()
    revoked_pins = sorted(
        {
            p
            for (raw_pin,) in db.query(Postcode.pincode).filter(Postcode.id.in_(ids)).all()
            if (p := broker_svc.normalize_pincode(raw_pin))
        }
    )
    if revoked_pins:
        (
            db.query(DealerPinSubscription)
            .filter(
                DealerPinSubscription.user_id == agent_id,
                DealerPinSubscription.pincode.in_(revoked_pins),
                DealerPinSubscription.revoked_at.is_(None),
            )
            .update({DealerPinSubscription.revoked_at: now}, synchronize_session=False)
        )
    db.query(BrokerPostcodeAccessCurrent).filter(
        BrokerPostcodeAccessCurrent.broker_user_id == agent_id,
        BrokerPostcodeAccessCurrent.postcode_id.in_(ids),
    ).delete(synchronize_session=False)
    marked = (
        db.query(BrokerPostcodeAccessHistory)
        .filter(
            BrokerPostcodeAccessHistory.broker_user_id == agent_id,
            BrokerPostcodeAccessHistory.postcode_id.in_(ids),
            BrokerPostcodeAccessHistory.status == "ACTIVE",
        )
        .update(
            {
                BrokerPostcodeAccessHistory.status: "REVOKED",
                BrokerPostcodeAccessHistory.revoked_at: now,
                BrokerPostcodeAccessHistory.revoked_by: admin_id,
            },
            synchronize_session=False,
        )
    )
    if not marked:  # a grant written outside the app had no history row
        for pid in ids:
            db.add(BrokerPostcodeAccessHistory(
                broker_user_id=agent_id, postcode_id=pid, granted_by=admin_id, granted_at=now,
                revoked_at=now, revoked_by=admin_id, status="REVOKED", reason=(reason or "Revoked by admin")[:500],
            ))
    db.add(AuditLog(
        user_id=admin_id,
        action="AGENT_LOCALITY_REVOKED",
        entity="broker_coverage",
        before_json={"agent_user_id": agent_id, "locality_id": loc.id, "locality": loc.name, "postcode_ids": ids},
        after_json={"agent_user_id": agent_id, "locality_id": loc.id, "revoked": True, "reason": reason},
        created_at=now,
    ))
    db.flush()
    return admin_coverage(db, agent_id)


def admin_coverage(db: Session, agent_id: int) -> dict:
    """An agent's plan + allowance and covered postcodes, for admins."""
    if db.query(User.id).filter(User.id == agent_id).first() is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    plan = status_for(db, agent_id)
    ids = broker_svc.active_postcode_ids(db, agent_id)
    meta = {
        int(pid): (int(lid), bool(flag))
        for pid, lid, flag in db.query(Postcode.id, Postcode.locality_id, Locality.agent_enabled)
        .join(Locality, Locality.id == Postcode.locality_id)
        .filter(Postcode.id.in_(ids or [0]))
    }
    coverage = [
        {
            "postcode_id": c["postcode_id"],
            "pincode": c["pincode"],
            "locality_id": meta.get(c["postcode_id"], (0, False))[0],
            "locality": c["locality"],
            "city": c["city"],
            "expires_at": c["expires_at"],
            "agent_enabled": meta.get(c["postcode_id"], (0, False))[1],
        }
        for c in broker_svc.list_covered_locations(db, agent_id)
    ]
    return {"user_id": agent_id, "plan": plan, "coverage": coverage}


def start_trial(
    db: Session,
    user_id: int,
    locality: str,
    group_id: int | None = None,
    *,
    area_id: int | None = None,
) -> dict:
    """Start the agent free trial with ONE area (no payment, no expiry).

    Once per account: refused (409) while any agent plan is active and once a
    trial was ever started, so an agent cannot hop between areas by starting
    trials again; a second area needs a paid plan. PIN-group trials
    (group_id) are deprecated (410 Gone); use area_id."""
    from . import free_allowances, location_master as lm_svc, subscriptions as sub_svc

    name = (locality or "").strip()
    if area_id is not None:
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail="Area-based trials are deprecated; choose a PIN group (group_id) or locality instead.",
        )
    if not name and not group_id:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Choose an area.")
    capabilities.ensure_compatible(db, user_id, "BROKER")
    db.query(User.id).filter(User.id == user_id).with_for_update().one()

    free_limit = free_allowances.get_allowance(db, "BROKER")
    free_used = free_allowances.dealer_free_used(db, user_id)

    active_trial = (
        db.query(Subscription)
        .join(Plan, Plan.id == Subscription.plan_id)
        .filter(
            Subscription.user_id == user_id,
            Subscription.status == "ACTIVE",
            Subscription.suspended_at.is_(None),
            Plan.code == TRIAL.code,
        )
        .order_by(Subscription.id.desc())
        .first()
    )

    if free_limit <= 0:
        detail = "Free trial already used" if free_used > 0 else "Free Dealer PIN slots are currently disabled."
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail)

    if free_used >= free_limit:
        if active_trial is not None and free_limit == 1:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Dealer plan already active")
        if free_limit == 1 and free_used >= 1:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Free trial already used")
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Your free Dealer allowance allows {free_limit} PIN group{'s' if free_limit != 1 else ''} ({free_used} already used).",
        )

    if group_id:
        groups, _labels, _unknown = _group_choice(db, [group_id])
        if not groups:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=NOT_SERVED)
        ensure_pin_groups_purchasable(db, user_id, groups)
        postcode_ids = _materialize(db, groups)
        selected_groups = groups
    else:
        ok, unmatched, unavailable = _split(locality_svc.resolve(db, [name]))
        _refuse_when_nothing_usable(ok, unavailable)
        postcode_ids = sorted(set(ok[0].postcode_ids))
        selected_groups = list(lm_svc.groups_for_postcodes(db, postcode_ids).values())

    now = _now()
    already_active_pids = {
        int(r[0])
        for r in db.query(BrokerPostcodeAccessCurrent.postcode_id)
        .filter(
            BrokerPostcodeAccessCurrent.broker_user_id == user_id,
            BrokerPostcodeAccessCurrent.postcode_id.in_(postcode_ids or [-1]),
            broker_svc._grant_is_active(),
        )
        .all()
    }
    if already_active_pids:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This location is already active in your coverage.",
        )

    slots_needed = max(1, len(selected_groups))
    if free_used + slots_needed > free_limit:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Your free Dealer allowance allows {free_limit} PIN group{'s' if free_limit != 1 else ''} ({free_used} already used).",
        )

    trial_sub = active_trial
    if trial_sub is None:
        row = _plan_row(db, TRIAL)
        payment = Payment(
            user_id=user_id,
            provider="FREE_TRIAL",
            provider_payment_id=f"TRIAL-{uuid.uuid4().hex[:16]}",
            amount_paise=0,
            currency="INR",
            status="SUCCESS",
            plan_id=row.id,
            idempotency_key=uuid.uuid4().hex,
            paid_at=now,
        )
        db.add(payment)
        db.flush()
        trial_sub = Subscription(
            user_id=user_id,
            plan_id=row.id,
            payment_id=payment.id,
            start_date=now,
            end_date=None,
            status="ACTIVE",
            source="TRIAL",
        )
        sub_svc.capture_subscription_snapshot(trial_sub, row, total_price_paise=0, duration_days=None)
        db.add(trial_sub)
        db.flush()

    if postcode_ids:
        db.query(BrokerPostcodeAccessCurrent).filter(
            BrokerPostcodeAccessCurrent.broker_user_id == user_id,
            BrokerPostcodeAccessCurrent.postcode_id.in_(postcode_ids),
        ).delete(synchronize_session=False)
        _grant(db, user_id, user_id, postcode_ids, now, None, f"Agent free trial ({TRIAL.code})")

    for grp in selected_groups:
        existing_grant = (
            db.query(DealerFreePinGrant)
            .filter(
                DealerFreePinGrant.user_id == user_id,
                DealerFreePinGrant.group_id == int(grp.id),
            )
            .first()
        )
        if existing_grant is None:
            db.add(
                DealerFreePinGrant(
                    user_id=user_id,
                    group_id=int(grp.id),
                    pincode=grp.pincode,
                    postcode_id=grp.postcode_id,
                    subscription_id=trial_sub.id,
                    granted_at=now,
                )
            )
        elif existing_grant.revoked_at is not None:
            existing_grant.revoked_at = None
            existing_grant.granted_at = now
            existing_grant.subscription_id = trial_sub.id

    capabilities.claim_poster_type(db, user_id, "BROKER")
    users_roles.set_current_role(db, user_id, "BROKER")
    db.flush()
    return status_for(db, user_id)


def ensure_listing_in_plan(db: Session, user_id: int, listing_id: int) -> None:
    """Agents may act only on listings inside their covered areas (free trial:
    one area; paid plans: their localities). Raises 402 AGENT_AREA_NOT_IN_PLAN
    otherwise. A missing listing is left to the caller's own 404."""
    row = (
        db.query(PhysicalProperty.postcode_id)
        .join(PropertyListing, PropertyListing.physical_property_id == PhysicalProperty.id)
        .filter(PropertyListing.id == listing_id)
        .first()
    )
    if row is None:
        return
    if int(row[0]) in set(broker_svc.area_postcode_ids(db, user_id)):
        return
    active = _active(db, user_id)
    trial = active is None or active[1].code == TRIAL.code
    raise HTTPException(
        status_code=status.HTTP_402_PAYMENT_REQUIRED,
        detail={
            "code": AREA_REQUIRED_CODE,
            "message": TRIAL_AREA_MESSAGE if trial else PLAN_AREA_MESSAGE,
            "has_plan": active is not None,
            "is_trial": bool(active is not None and active[1].code == TRIAL.code),
        },
    )
