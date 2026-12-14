"""Admin-configurable per-PIN agent pricing (30-day and 60-day durations).

Initial defaults (seeded by migration e1f2a3b4c5d6 and ensured on read if
missing in a clean DB):
  - 30 days: Rs 200 per PIN (20000 paise)
  - 60 days: Rs 300 per PIN (30000 paise)

Every purchase computes ``total = selected_pin_count * price_per_pin_paise``
server-side and snapshots ``pin_count``, ``duration_days``, ``unit_price_paise``
and ``total_price_paise`` on ``subscriptions`` (and ``payments.amount_paise``),
so later admin price updates never alter existing subscriptions.
"""
from __future__ import annotations

from datetime import datetime, timezone

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from ..models import AgentPinPricing, AuditLog, Plan, PlanVersion

SUPPORTED_DURATIONS = (30, 60)
DEFAULT_PRICES_PAISE = {30: 20000, 60: 30000}
PIN_PLAN_CODE_BY_DURATION = {30: "RESTAMP_AGENT_PIN_30", 60: "RESTAMP_AGENT_PIN_60"}
MIN_PRICE_PAISE = 100
MAX_PRICE_PAISE = 10_000_000


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def _tier_dict(row: AgentPinPricing, *, include_draft: bool = False) -> dict:
    paise = int(row.price_per_pin_paise)
    out = {
        "duration_days": int(row.duration_days),
        "price_per_pin_paise": paise,
        "price_per_pin_rupees": paise // 100 if paise % 100 == 0 else paise / 100,
        "currency": "INR",
        "is_active": bool(row.is_active),
        "version": int(row.version),
        "published_at": row.published_at,
        "updated_by_user_id": int(row.updated_by_user_id) if row.updated_by_user_id is not None else None,
        "updated_at": row.updated_at,
    }
    if include_draft:
        draft_paise = (
            int(row.draft_price_per_pin_paise)
            if row.has_draft and row.draft_price_per_pin_paise is not None
            else None
        )
        out.update(
            {
                "has_draft": bool(row.has_draft and draft_paise is not None),
                "draft_price_per_pin_paise": draft_paise,
                "draft_price_per_pin_rupees": (
                    (draft_paise // 100 if draft_paise % 100 == 0 else draft_paise / 100)
                    if draft_paise is not None
                    else None
                ),
            }
        )
    return out


def ensure_defaults(db: Session) -> None:
    """Create missing 30/60-day default rows without overwriting admin edits."""
    existing = {int(r.duration_days) for r in db.query(AgentPinPricing).all()}
    added = False
    for days in SUPPORTED_DURATIONS:
        if days not in existing:
            db.add(
                AgentPinPricing(
                    duration_days=days,
                    price_per_pin_paise=DEFAULT_PRICES_PAISE[days],
                    has_draft=False,
                    published_at=_now(),
                    is_active=True,
                    version=1,
                )
            )
            added = True
    if added:
        db.flush()


def list_pricing(db: Session, *, include_draft: bool = False) -> list[dict]:
    ensure_defaults(db)
    rows = (
        db.query(AgentPinPricing)
        .filter(AgentPinPricing.duration_days.in_(SUPPORTED_DURATIONS))
        .order_by(AgentPinPricing.duration_days)
        .all()
    )
    return [_tier_dict(r, include_draft=include_draft) for r in rows]


def get_tier(db: Session, duration_days: int) -> AgentPinPricing:
    if duration_days not in SUPPORTED_DURATIONS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="duration_days must be 30 or 60.",
        )
    ensure_defaults(db)
    row = (
        db.query(AgentPinPricing)
        .filter(AgentPinPricing.duration_days == duration_days, AgentPinPricing.is_active.is_(True))
        .first()
    )
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"{duration_days}-day PIN pricing is currently unavailable.",
        )
    return row


def calculate_total(db: Session, duration_days: int, selected_pin_count: int) -> tuple[int, int]:
    """Server-side calculation: (unit_price_paise, selected_pin_count * unit_price_paise)."""
    if not isinstance(selected_pin_count, int) or isinstance(selected_pin_count, bool) or selected_pin_count < 1:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Choose at least one active PIN location.",
        )
    tier = get_tier(db, duration_days)
    unit = int(tier.price_per_pin_paise)
    return unit, selected_pin_count * unit


def _validate_inputs(duration_days: int, price_per_pin_paise: int) -> None:
    if duration_days not in SUPPORTED_DURATIONS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="duration_days must be 30 or 60.",
        )
    if (
        not isinstance(price_per_pin_paise, int)
        or isinstance(price_per_pin_paise, bool)
        or price_per_pin_paise < MIN_PRICE_PAISE
        or price_per_pin_paise > MAX_PRICE_PAISE
    ):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"price_per_pin_paise must be between {MIN_PRICE_PAISE} and {MAX_PRICE_PAISE}.",
        )


def _sync_catalogue_plan(
    db: Session, admin_id: int, duration_days: int, price_per_pin_paise: int, now: datetime, note: str | None
) -> None:
    plan_code = PIN_PLAN_CODE_BY_DURATION[duration_days]
    plan_row = db.query(Plan).filter(Plan.code == plan_code).first()
    if plan_row is not None:
        from . import subscriptions as sub_svc

        plan_row.price_paise = price_per_pin_paise
        plan_row.status = "ACTIVE"
        plan_row.archived_at = None
        plan_row.has_draft = False
        plan_row.draft_payload = None
        plan_row.published_at = now
        plan_row.version = int(plan_row.version or 1) + 1
        plan_row.updated_at = now
        plan_row.updated_by_user_id = admin_id
        db.add(
            PlanVersion(
                plan_id=plan_row.id,
                version=plan_row.version,
                snapshot=sub_svc._snapshot(plan_row),
                change_note=(note or "").strip()[:500] or f"Per-PIN pricing updated ({duration_days}d)",
                changed_by_user_id=admin_id,
            )
        )


def save_draft(
    db: Session,
    admin_id: int,
    duration_days: int,
    price_per_pin_paise: int,
    note: str | None = None,
) -> dict:
    """Stage a draft per-PIN price without altering the live published price."""
    _validate_inputs(duration_days, price_per_pin_paise)
    ensure_defaults(db)
    row = (
        db.query(AgentPinPricing)
        .filter(AgentPinPricing.duration_days == duration_days)
        .with_for_update()
        .one()
    )
    now = _now()
    clean_note = (note or "").strip()[:500] or None
    before = _tier_dict(row, include_draft=True)
    row.draft_price_per_pin_paise = price_per_pin_paise
    row.has_draft = True
    row.updated_by_user_id = admin_id
    row.updated_at = now
    db.add(
        AuditLog(
            user_id=admin_id,
            action="AGENT_PIN_PRICING_DRAFT_SAVED",
            entity=f"agent_pin_pricing:{duration_days}",
            before_json={"price_per_pin_paise": before["price_per_pin_paise"], "draft_price_per_pin_paise": before["draft_price_per_pin_paise"]},
            after_json={"duration_days": int(row.duration_days), "draft_price_per_pin_paise": price_per_pin_paise, "note": clean_note},
            created_at=now,
        )
    )
    db.flush()
    return {**_tier_dict(row, include_draft=True), "changed": True}


def publish_price(
    db: Session,
    admin_id: int,
    duration_days: int,
    note: str | None = None,
    *,
    sync_plan: bool = True,
) -> dict:
    """Promote the staged draft per-PIN price to live published pricing."""
    if duration_days not in SUPPORTED_DURATIONS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="duration_days must be 30 or 60.",
        )
    ensure_defaults(db)
    row = (
        db.query(AgentPinPricing)
        .filter(AgentPinPricing.duration_days == duration_days)
        .with_for_update()
        .one()
    )
    if not row.has_draft or row.draft_price_per_pin_paise is None:
        return {**_tier_dict(row, include_draft=True), "changed": False}
    target_paise = int(row.draft_price_per_pin_paise)
    _validate_inputs(duration_days, target_paise)
    now = _now()
    before = {
        "duration_days": int(row.duration_days),
        "price_per_pin_paise": int(row.price_per_pin_paise),
        "version": int(row.version),
    }
    price_changed = int(row.price_per_pin_paise) != target_paise
    row.price_per_pin_paise = target_paise
    row.draft_price_per_pin_paise = None
    row.has_draft = False
    row.published_at = now
    if price_changed:
        row.version = int(row.version) + 1
    row.updated_by_user_id = admin_id
    row.updated_at = now
    if sync_plan and price_changed:
        _sync_catalogue_plan(db, admin_id, duration_days, target_paise, now, note)
    clean_note = (note or "").strip()[:500] or None
    db.add(
        AuditLog(
            user_id=admin_id,
            action="AGENT_PIN_PRICING_PUBLISHED",
            entity=f"agent_pin_pricing:{duration_days}",
            before_json=before,
            after_json={
                "duration_days": int(row.duration_days),
                "price_per_pin_paise": int(row.price_per_pin_paise),
                "version": int(row.version),
                "note": clean_note,
            },
            created_at=now,
        )
    )
    db.flush()
    return {**_tier_dict(row, include_draft=True), "changed": price_changed}


def discard_draft(db: Session, admin_id: int, duration_days: int) -> dict:
    if duration_days not in SUPPORTED_DURATIONS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="duration_days must be 30 or 60.",
        )
    ensure_defaults(db)
    row = (
        db.query(AgentPinPricing)
        .filter(AgentPinPricing.duration_days == duration_days)
        .with_for_update()
        .one()
    )
    if not row.has_draft and row.draft_price_per_pin_paise is None:
        return {**_tier_dict(row, include_draft=True), "changed": False}
    now = _now()
    before = {"draft_price_per_pin_paise": row.draft_price_per_pin_paise}
    row.draft_price_per_pin_paise = None
    row.has_draft = False
    row.updated_by_user_id = admin_id
    row.updated_at = now
    db.add(
        AuditLog(
            user_id=admin_id,
            action="AGENT_PIN_PRICING_DRAFT_DISCARDED",
            entity=f"agent_pin_pricing:{duration_days}",
            before_json=before,
            after_json={"has_draft": False},
            created_at=now,
        )
    )
    db.flush()
    return {**_tier_dict(row, include_draft=True), "changed": True}


def update_price(
    db: Session,
    admin_id: int,
    duration_days: int,
    price_per_pin_paise: int,
    note: str | None = None,
    *,
    publish: bool = True,
    sync_plan: bool = True,
) -> dict:
    if not publish:
        return save_draft(db, admin_id, duration_days, price_per_pin_paise, note=note)
    _validate_inputs(duration_days, price_per_pin_paise)
    ensure_defaults(db)
    row = (
        db.query(AgentPinPricing)
        .filter(AgentPinPricing.duration_days == duration_days)
        .with_for_update()
        .one()
    )
    if int(row.price_per_pin_paise) == price_per_pin_paise and not row.has_draft:
        return {**_tier_dict(row, include_draft=True), "changed": False}

    now = _now()
    before = {
        "duration_days": int(row.duration_days),
        "price_per_pin_paise": int(row.price_per_pin_paise),
        "version": int(row.version),
    }
    price_changed = int(row.price_per_pin_paise) != price_per_pin_paise
    row.price_per_pin_paise = price_per_pin_paise
    row.draft_price_per_pin_paise = None
    row.has_draft = False
    row.published_at = now
    if price_changed:
        row.version = int(row.version) + 1
    row.updated_by_user_id = admin_id
    row.updated_at = now

    if sync_plan and price_changed:
        _sync_catalogue_plan(db, admin_id, duration_days, price_per_pin_paise, now, note)

    clean_note = (note or "").strip()[:500] or None
    db.add(
        AuditLog(
            user_id=admin_id,
            action="AGENT_PIN_PRICING_UPDATED",
            entity=f"agent_pin_pricing:{duration_days}",
            before_json=before,
            after_json={
                "duration_days": int(row.duration_days),
                "price_per_pin_paise": int(row.price_per_pin_paise),
                "version": int(row.version),
                "note": clean_note,
            },
            created_at=now,
        )
    )
    db.flush()
    return {**_tier_dict(row, include_draft=True), "changed": True}
