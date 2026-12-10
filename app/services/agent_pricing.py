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


def _tier_dict(row: AgentPinPricing) -> dict:
    paise = int(row.price_per_pin_paise)
    return {
        "duration_days": int(row.duration_days),
        "price_per_pin_paise": paise,
        "price_per_pin_rupees": paise // 100 if paise % 100 == 0 else paise / 100,
        "currency": "INR",
        "is_active": bool(row.is_active),
        "version": int(row.version),
        "updated_by_user_id": int(row.updated_by_user_id) if row.updated_by_user_id is not None else None,
        "updated_at": row.updated_at,
    }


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
                    is_active=True,
                    version=1,
                )
            )
            added = True
    if added:
        db.flush()


def list_pricing(db: Session) -> list[dict]:
    ensure_defaults(db)
    rows = (
        db.query(AgentPinPricing)
        .filter(AgentPinPricing.duration_days.in_(SUPPORTED_DURATIONS))
        .order_by(AgentPinPricing.duration_days)
        .all()
    )
    return [_tier_dict(r) for r in rows]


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


def update_price(
    db: Session,
    admin_id: int,
    duration_days: int,
    price_per_pin_paise: int,
    note: str | None = None,
) -> dict:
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
    ensure_defaults(db)
    row = (
        db.query(AgentPinPricing)
        .filter(AgentPinPricing.duration_days == duration_days)
        .with_for_update()
        .one()
    )
    if int(row.price_per_pin_paise) == price_per_pin_paise:
        return {**_tier_dict(row), "changed": False}

    now = _now()
    before = {
        "duration_days": int(row.duration_days),
        "price_per_pin_paise": int(row.price_per_pin_paise),
        "version": int(row.version),
    }
    row.price_per_pin_paise = price_per_pin_paise
    row.version = int(row.version) + 1
    row.updated_by_user_id = admin_id
    row.updated_at = now

    # Keep the catalogue Plan row aligned for future display without touching
    # any existing Subscription snapshot.
    plan_code = PIN_PLAN_CODE_BY_DURATION[duration_days]
    plan_row = db.query(Plan).filter(Plan.code == plan_code).first()
    if plan_row is not None:
        from . import subscriptions as sub_svc

        plan_row.price_paise = price_per_pin_paise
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
    return {**_tier_dict(row), "changed": True}
