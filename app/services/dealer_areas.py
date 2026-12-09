"""Area-based Dealer subscriptions (q3r4s5t6u7v8).

The purchase unit is an AREA: one verified, published, active Location
Master locality record (``location_master_records.id`` is the canonical area
id). Its PIN code is secondary information. An area is offered to Dealers
only when its PIN group is published, verified and active AND its district is
live in Admin coverage (location_master.resolve_group_ids applies both).

Pricing is the existing per-unit Dealer pricing (agent_pricing:
30 days = Rs 200, 60 days = Rs 300 per area). The server computes every
total; a client total is never read.

Entitlements (dealer_area_subscriptions): one row per purchased area per
period. Expiry is per row. A row is ACTIVE while not revoked, unexpired and
its parent subscription is ACTIVE and not suspended. Renewal = buying the
area again after it expired (a new row; history is kept).

Rules that keep money and access safe:
  * one ACTIVE entitlement per (dealer, area): a second purchase is 409;
  * legacy PIN compatibility: an ACTIVE legacy per-PIN subscription already
    covers every area under that PIN, so those areas are refused (409, never
    charged twice) until it expires; legacy rows are never modified;
  * access is granted at the area's PIN code (listings carry a postcode, not
    a locality), and never shortened: a postcode grant keeps the latest
    expiry of everything that covers it;
  * activation re-validates the exact areas recorded at checkout. If an area
    became unavailable (district removed) or already active before payment
    completed, the paid payment is flagged for manual review instead of
    silently granting or silently dropping it.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from ..models import (
    BrokerPostcodeAccessCurrent,
    BrokerPostcodeAccessHistory,
    DealerAreaCheckoutItem,
    DealerAreaSubscription,
    DealerPinSubscription,
    Payment,
    Plan,
    Subscription,
    User,
)
from ..models.location_master import AgentLocationGroup, LocationMasterRecord
from . import location_master as lm_svc

MAX_AREAS = 50
REVIEW_AREA_UNAVAILABLE = "AREA_UNAVAILABLE"


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _utc(dt: datetime | None):
    return dt.replace(tzinfo=timezone.utc) if dt is not None else None


def _fmt(dt: datetime) -> str:
    return dt.strftime("%d %b %Y")


# ------------------------------------------------------------- catalogue ---

def _eligible(db: Session, record_ids=None, *, coverage: bool = True) -> list[tuple[LocationMasterRecord, AgentLocationGroup]]:
    """(record, group) for every purchasable area (optionally only ``record_ids``).
    ``coverage=False`` skips only the district gate (Admin counts)."""
    version = lm_svc.published_version(db)
    q = db.query(LocationMasterRecord).filter(
        LocationMasterRecord.version <= version,
        LocationMasterRecord.is_active.is_(True),
        LocationMasterRecord.verification_status == "VERIFIED",
    )
    if record_ids is not None:
        ids = sorted({int(i) for i in record_ids})
        if not ids:
            return []
        q = q.filter(LocationMasterRecord.id.in_(ids))
    recs = q.all()
    pins = sorted({r.pincode for r in recs})
    if not pins:
        return []
    group_ids = [int(g.id) for g in db.query(AgentLocationGroup.id).filter(AgentLocationGroup.pincode.in_(pins))]
    live, _unknown = lm_svc.resolve_group_ids(db, group_ids, coverage=coverage)
    by_pin = {g.pincode: g for g in live}
    return [(r, by_pin[r.pincode]) for r in recs if r.pincode in by_pin]


def _area_out(r: LocationMasterRecord, g: AgentLocationGroup) -> dict:
    return {
        "id": int(r.id),
        "name": r.display_name,
        "pincode": r.pincode,
        "state": g.state,
        "district": g.district,
        "city": g.city,
        "group_id": int(g.id),
        # The PIN group's map point (only for map discovery; never decides availability).
        "latitude": g.latitude,
        "longitude": g.longitude,
        "coordinate_source": g.coordinate_source or "NONE",
    }


def catalogue(db: Session, *, q: str | None = None, state: str | None = None, district: str | None = None) -> dict:
    """Dealer area options: only verified, published areas of live districts."""
    from . import dealer_coverage as cov_svc

    items = [_area_out(r, g) for r, g in _eligible(db)]
    if state and state.strip():
        s = state.strip().lower()
        items = [i for i in items if (i["state"] or "").lower() == s]
    if district and district.strip():
        d = district.strip().lower()
        items = [i for i in items if (i["district"] or "").lower() == d]
    if q and q.strip():
        term = q.strip().lower()
        key = lm_svc.name_key(term)
        items = [i for i in items if term in i["pincode"] or term in i["name"].lower()
                 or (key and key in lm_svc.name_key(i["name"]))]
    items.sort(key=lambda i: (i["state"] or "", i["district"] or "", i["name"].lower(), i["pincode"]))
    return {"items": items, "total": len(items), "states": cov_svc.group_tree(items)}


# ---------------------------------------------------------------- status ---

def _active_area_rows(db: Session, user_id: int, now: datetime, record_ids=None) -> dict[int, DealerAreaSubscription]:
    q = (
        db.query(DealerAreaSubscription)
        .join(Subscription, Subscription.id == DealerAreaSubscription.subscription_id)
        .filter(
            DealerAreaSubscription.user_id == user_id,
            DealerAreaSubscription.revoked_at.is_(None),
            DealerAreaSubscription.expires_at > now,
            Subscription.status == "ACTIVE",
            Subscription.suspended_at.is_(None),
        )
    )
    if record_ids is not None:
        q = q.filter(DealerAreaSubscription.record_id.in_(sorted({int(i) for i in record_ids}) or [0]))
    out: dict[int, DealerAreaSubscription] = {}
    for row in q.order_by(DealerAreaSubscription.expires_at.desc()).all():
        out.setdefault(int(row.record_id), row)
    return out


def legacy_pin_coverage(db: Session, user_id: int, now: datetime) -> dict[str, datetime]:
    """{pincode: expires_at} of ACTIVE legacy per-PIN subscriptions."""
    from . import brokers as broker_svc

    return broker_svc.active_dealer_pin_subscriptions(db, user_id, now=now, include_areas=False)


def attach_status(db: Session, user_id: int, items: list[dict]) -> list[dict]:
    now = _now()
    active = _active_area_rows(db, user_id, now)
    legacy = legacy_pin_coverage(db, user_id, now)
    last = {}
    for row in (
        db.query(DealerAreaSubscription)
        .filter(DealerAreaSubscription.user_id == user_id)
        .order_by(DealerAreaSubscription.expires_at.desc())
    ):
        last.setdefault(int(row.record_id), row)
    out = []
    for it in items:
        rid = int(it["id"])
        a = active.get(rid)
        if a is not None:
            meta = {"subscription_status": "ACTIVE", "selectable": False, "expires_at": _utc(a.expires_at),
                    "blocked_reason": f"Already active until {_fmt(a.expires_at)}."}
        elif it["pincode"] in legacy:
            exp = legacy[it["pincode"]]
            meta = {"subscription_status": "COVERED_BY_PIN", "selectable": False, "expires_at": _utc(exp),
                    "blocked_reason": f"Covered by your PIN {it['pincode']} subscription until {_fmt(exp)}."}
        elif rid in last:
            meta = {"subscription_status": "EXPIRED", "selectable": True, "expires_at": _utc(last[rid].expires_at),
                    "blocked_reason": None}
        else:
            meta = {"subscription_status": "AVAILABLE", "selectable": True, "expires_at": None, "blocked_reason": None}
        out.append({**it, **meta})
    return out


# ------------------------------------------------------------- purchases ---

def resolve_strict(db: Session, area_ids) -> list[tuple[LocationMasterRecord, AgentLocationGroup]]:
    """Every id must be a currently purchasable area (422 otherwise)."""
    ids = sorted({int(i) for i in area_ids or [] if str(i).strip().isdigit()})
    if not ids:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Choose at least one area.")
    if len(ids) > MAX_AREAS:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                            detail=f"Choose at most {MAX_AREAS} areas per checkout.")
    found = _eligible(db, ids)
    if len(found) != len(ids):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                            detail="One or more selected areas are unavailable.")
    return found


def ensure_purchasable(db: Session, user_id: int, areas, *, now: datetime | None = None) -> None:
    """409 when an area is already active, or covered by an active legacy PIN subscription."""
    now = now or _now()
    active = _active_area_rows(db, user_id, now, [r.id for r, _ in areas])
    legacy = legacy_pin_coverage(db, user_id, now)
    blocked = []
    for r, _g in areas:
        if int(r.id) in active:
            blocked.append(f"{r.display_name} (active until {_fmt(active[int(r.id)].expires_at)})")
        elif r.pincode in legacy:
            blocked.append(f"{r.display_name} (covered by your PIN {r.pincode} subscription until {_fmt(legacy[r.pincode])})")
    if blocked:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail="Already covered: " + ", ".join(blocked) + ".")


def price(db: Session, duration_days: int, count: int) -> tuple[int, int]:
    from . import agent_pricing

    return agent_pricing.calculate_total(db, duration_days, count)


def has_checkout_items(db: Session, payment_id: int) -> bool:
    return db.query(DealerAreaCheckoutItem.id).filter(DealerAreaCheckoutItem.payment_id == payment_id).first() is not None


def record_checkout(db: Session, payment_id: int, areas, unit_price_paise: int) -> None:
    for r, _g in areas:
        db.add(DealerAreaCheckoutItem(payment_id=payment_id, record_id=int(r.id), unit_price_paise=unit_price_paise))
    db.flush()


def _extend_postcode_access(db: Session, user_id: int, postcode_ids, now: datetime, end: datetime, reason: str) -> None:
    """Grant each postcode until ``end`` without ever shortening an existing grant."""
    for pid in sorted({int(p) for p in postcode_ids}):
        cur = (
            db.query(BrokerPostcodeAccessCurrent)
            .filter(BrokerPostcodeAccessCurrent.broker_user_id == user_id,
                    BrokerPostcodeAccessCurrent.postcode_id == pid)
            .with_for_update()
            .first()
        )
        if cur is not None:
            if cur.expires_at is None or cur.expires_at >= end:
                continue
            cur.expires_at = end
            cur.granted_at = now
        else:
            db.add(BrokerPostcodeAccessCurrent(broker_user_id=user_id, postcode_id=pid, granted_by=user_id,
                                               granted_at=now, expires_at=end))
        db.add(BrokerPostcodeAccessHistory(broker_user_id=user_id, postcode_id=pid, granted_by=user_id,
                                           granted_at=now, status="ACTIVE", reason=reason))


def activate(db: Session, user_id: int, plan, areas, payment_id: int, now: datetime, *,
             unit_price_paise: int, total_price_paise: int, source: str | None) -> Subscription:
    """Create the subscription and one entitlement per area. Caller holds the
    user row lock (or this takes it). Flushes; the caller commits."""
    from . import agent_plans as ap
    from . import capabilities

    capabilities.claim_poster_type(db, user_id, "BROKER")
    db.query(User.id).filter(User.id == user_id).with_for_update().one()
    ensure_purchasable(db, user_id, areas, now=now)
    days = int(plan.duration_days)
    end = now + timedelta(days=days)
    # As for PIN plans: an active trial/legacy non-PIN agent plan is replaced.
    legacy_codes = tuple(c for c in ap.CODES if c not in ap.PIN_PLAN_CODES)
    db.query(Subscription).filter(
        Subscription.user_id == user_id,
        Subscription.status == "ACTIVE",
        Subscription.plan_id.in_(db.query(Plan.id).filter(Plan.code.in_(legacy_codes)).scalar_subquery()),
    ).update({Subscription.status: "EXPIRED"}, synchronize_session=False)
    sub = Subscription(
        user_id=user_id, plan_id=ap._plan_row(db, plan).id, payment_id=payment_id, start_date=now, end_date=end,
        status="ACTIVE", source=source, pin_count=len(areas), duration_days=days,
        unit_price_paise=unit_price_paise, total_price_paise=total_price_paise,
    )
    db.add(sub)
    db.flush()
    groups = {int(g.id): g for _r, g in areas}
    pids = [lm_svc.ensure_group_postcode(db, gid) for gid in groups]
    _extend_postcode_access(db, user_id, pids, now, end, f"Dealer area purchase ({plan.code})")
    for r, g in areas:
        db.add(DealerAreaSubscription(
            user_id=user_id, record_id=int(r.id), group_id=int(g.id), area_name=r.display_name[:255],
            pincode=r.pincode, state=g.state, district=g.district, subscription_id=sub.id, payment_id=payment_id,
            duration_days=days, unit_price_paise=unit_price_paise, purchased_at=now, expires_at=end,
        ))
    from . import users_roles

    users_roles.set_current_role(db, user_id, "BROKER")
    db.flush()
    return sub


def activate_for_payment(db: Session, payment: Payment, plan, notes: dict) -> dict:
    """Activate a verified area payment (row locked by the caller).

    Idempotent: a payment that already has a subscription returns activated
    False. Activates exactly the checkout items; the order notes and the
    paid amount must match them. Unavailable/already-covered areas flag the
    payment for manual review (no partial grant, nothing silently dropped)."""
    from . import agent_plans as ap

    if db.query(Subscription.id).filter(Subscription.payment_id == payment.id).first() is not None:
        result = ap.status_for(db, payment.user_id)
        result.update({"activated": False, "transaction_id": payment.provider_payment_id,
                       "amount_paise": payment.amount_paise})
        return result
    items = db.query(DealerAreaCheckoutItem).filter(DealerAreaCheckoutItem.payment_id == payment.id).all()
    units = {int(i.unit_price_paise) for i in items}
    # Items + the verified paid amount are authoritative (server-side). The
    # order notes, when the gateway returned them, must agree as well.
    notes_ok = True
    if notes.get("area_count") is not None:
        try:
            notes_ok = (int(notes["area_count"]) == len(items)
                        and int(notes.get("duration_days", -1)) == int(plan.duration_days)
                        and int(notes.get("total_price_paise", -1)) == int(payment.amount_paise))
        except (TypeError, ValueError):
            notes_ok = False
    if (not items or len(units) != 1 or not notes_ok
            or len(items) * next(iter(units)) != int(payment.amount_paise)):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail="This payment's area order does not match its pricing. Contact support.")
    unit = int(items[0].unit_price_paise)
    db.query(User.id).filter(User.id == payment.user_id).with_for_update().one()
    ids = [int(i.record_id) for i in items]
    found = _eligible(db, ids)
    problem = len(found) != len(ids)
    if not problem:
        try:
            ensure_purchasable(db, payment.user_id, found)
        except HTTPException:
            problem = True
    if problem:
        payment.activation_review_status = "PENDING"
        payment.activation_review_reason = REVIEW_AREA_UNAVAILABLE
        payment.activation_review_at = _now()
        db.flush()
        return {"payment_id": payment.id, "status": payment.status, "activated": False, "manual_review": True,
                "review_reason": REVIEW_AREA_UNAVAILABLE, "transaction_id": payment.provider_payment_id,
                "amount_paise": payment.amount_paise}
    activate(db, payment.user_id, plan, found, payment.id, _now(), unit_price_paise=unit,
             total_price_paise=int(payment.amount_paise), source="RAZORPAY")
    result = ap.status_for(db, payment.user_id)
    result.update({"activated": True, "transaction_id": payment.provider_payment_id,
                   "amount_paise": payment.amount_paise, "area_count": len(found)})
    return result


# --------------------------------------------------------------- history ---

def purchased(db: Session, user_id: int) -> dict:
    """Active (nearest expiry first) and expired (latest first) area
    entitlements of THIS dealer, plus legacy PIN subscriptions unchanged."""
    from . import agent_plans as ap

    now = _now()
    rows = (
        db.query(DealerAreaSubscription, Subscription)
        .join(Subscription, Subscription.id == DealerAreaSubscription.subscription_id)
        .filter(DealerAreaSubscription.user_id == user_id)
        .all()
    )
    purchasable = {int(r.id) for r, _g in _eligible(db, [a.record_id for a, _s in rows])} if rows else set()
    active_ids = set(_active_area_rows(db, user_id, now))
    legacy = legacy_pin_coverage(db, user_id, now)
    active, expired = [], []
    for a, s in rows:
        is_active = (a.revoked_at is None and a.expires_at > now and s.status == "ACTIVE" and s.suspended_at is None)
        rem = max(0, (a.expires_at - now).days) if is_active else 0
        entry = {
            "id": int(a.id), "area_id": int(a.record_id), "name": a.area_name, "pincode": a.pincode,
            "state": a.state, "district": a.district, "group_id": int(a.group_id),
            "subscription_id": int(a.subscription_id),
            "payment_id": int(a.payment_id), "duration_days": int(a.duration_days),
            "unit_price_paise": int(a.unit_price_paise), "purchased_at": _utc(a.purchased_at),
            "expires_at": _utc(a.expires_at), "remaining_days": rem,
            "status": "ACTIVE" if is_active else "EXPIRED",
            "renewable": (not is_active and int(a.record_id) in purchasable
                          and int(a.record_id) not in active_ids and a.pincode not in legacy),
        }
        (active if is_active else expired).append(entry)
    active.sort(key=lambda e: (e["expires_at"], e["name"].lower()))
    expired.sort(key=lambda e: (e["expires_at"], e["purchased_at"]), reverse=True)
    # An older expired row of an area bought again is history, not renewable.
    seen: set[int] = set(e["area_id"] for e in active)
    for e in expired:
        if e["area_id"] in seen:
            e["renewable"] = False
        seen.add(e["area_id"])
    legacy_list = ap.list_purchased_locations(db, user_id)
    return {"active_count": len(active), "expired_count": len(expired), "active": active, "expired": expired,
            "legacy_pins": legacy_list}
