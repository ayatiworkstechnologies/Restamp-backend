"""RESTAMP Agent (role BROKER) foundation: profile, coverage, dashboard, browsing.

The Agent role is the existing BROKER role (users_roles.USER_ROLES); there is
no separate agent table. For PIN-code-based Dealer subscriptions, active
coverage is determined strictly by unexpired, unrevoked rows in
`dealer_pin_subscriptions`, matched by normalized 6-digit property PIN code
(so every locality under a purchased PIN is visible, while unpurchased PINs
sharing a locality name are never leaked). Legacy / free-trial accounts without
`dealer_pin_subscriptions` rows continue using `broker_postcode_access_current`.

Invariants:
- Coverage is server data, never client input. Self-switching to BROKER
  (POST /users/me/role, unchanged) grants no coverage, so a new agent sees
  zero locations and zero properties until a grant exists. No endpoint here
  creates, extends or removes grants.
- A grant/subscription counts while unexpired (`expires_at > now` UTC naive;
  legacy null-expiry grants count while unexpired).
- Browsing reuses the buyer search (listings.search_listings) restricted to
  the covered postcodes, so buyer visibility (_visible: VERIFIED + AVAILABLE
  + not deleted) and every existing filter apply unchanged. No covered
  postcodes -> no rows (never "unrestricted").
- Nothing is invented. Facts with no backend source today are named in
  ``unavailable``: the dashboard returns its unsupported metrics (coverage
  limit, subscription, new leads, earnings) as null fields; the profile has
  no fields for verification or subscription at all and only lists them.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from ..models import (
    BrokerPostcodeAccessCurrent,
    City,
    DealerAreaSubscription,
    DealerPinSubscription,
    District,
    Locality,
    Plan,
    Postcode,
    Subscription,
    Taluk,
    Village,
)
from . import listings as listing_svc
from . import users_roles

# Dashboard/profile facts the backend cannot answer yet. Returned verbatim so
# the client can show "not available" instead of a number.
UNAVAILABLE_DASHBOARD = ("coverage_limit", "subscription", "new_leads", "earnings")
UNAVAILABLE_PROFILE = ("verification", "subscription")

_SIX_DIGIT_PIN_RE = re.compile(r"\b(\d{6})\b")
_PIN_PLAN_CODES = ("RESTAMP_AGENT_PIN_30", "RESTAMP_AGENT_PIN_60")


def normalize_pincode(value: str | int | None) -> str | None:
    """Normalize a 6-digit PIN code string, or return None if invalid."""
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    compact = re.sub(r"[\s-]+", "", raw)
    if re.fullmatch(r"\d{6}", compact):
        return compact
    match = _SIX_DIGIT_PIN_RE.search(raw)
    return match.group(1) if match else None


def _normalized_postcode_pincode_expr():
    return func.replace(func.replace(func.trim(Postcode.pincode), " ", ""), "-", "")


def _utcnow_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _grant_is_active(now: datetime | None = None):
    """SQL condition for an unexpired grant: no expiry, or an expiry strictly
    after the current UTC time (a grant expiring exactly now is inactive).
    The single definition every coverage query uses."""
    check_now = now or _utcnow_naive()
    return or_(
        BrokerPostcodeAccessCurrent.expires_at.is_(None),
        BrokerPostcodeAccessCurrent.expires_at > check_now,
    )


def _active_grants(db: Session, broker_id: int):
    return db.query(BrokerPostcodeAccessCurrent).filter(
        BrokerPostcodeAccessCurrent.broker_user_id == broker_id,
        _grant_is_active(),
    )


def active_dealer_pin_subscriptions(
    db: Session, broker_id: int, *, now: datetime | None = None, include_areas: bool = True
) -> dict[str, datetime]:
    """{normalized_pincode: latest_expires_at} for active, unexpired PIN subscriptions.

    q3r4s5t6u7v8: area entitlements (dealer_area_subscriptions) grant access
    at their area's PIN code too, so they are merged in unless
    ``include_areas=False`` (legacy-PIN-only view used for the overlap rule).
    The latest expiry of everything covering a PIN wins."""
    check_now = now or _utcnow_naive()
    rows = (
        db.query(DealerPinSubscription.pincode, DealerPinSubscription.expires_at)
        .join(Subscription, Subscription.id == DealerPinSubscription.subscription_id)
        .filter(
            DealerPinSubscription.user_id == broker_id,
            DealerPinSubscription.revoked_at.is_(None),
            DealerPinSubscription.expires_at > check_now,
            Subscription.user_id == broker_id,
            Subscription.status == "ACTIVE",
            Subscription.suspended_at.is_(None),
        )
        .order_by(DealerPinSubscription.expires_at.desc(), DealerPinSubscription.id.desc())
        .all()
    )
    if include_areas:
        rows = list(rows) + (
            db.query(DealerAreaSubscription.pincode, DealerAreaSubscription.expires_at)
            .join(Subscription, Subscription.id == DealerAreaSubscription.subscription_id)
            .filter(
                DealerAreaSubscription.user_id == broker_id,
                DealerAreaSubscription.revoked_at.is_(None),
                DealerAreaSubscription.expires_at > check_now,
                Subscription.user_id == broker_id,
                Subscription.status == "ACTIVE",
                Subscription.suspended_at.is_(None),
            )
            .all()
        )
    out: dict[str, datetime] = {}
    for raw_pin, expires_at in rows:
        pin = normalize_pincode(raw_pin)
        if pin and (pin not in out or expires_at > out[pin]):
            out[pin] = expires_at
    return out


def uses_pin_subscriptions(
    db: Session, broker_id: int, *, now: datetime | None = None
) -> bool:
    """True when this broker uses the PIN-code subscription system (and has no
    newer active legacy/trial non-PIN subscription)."""
    has_pin_row = (
        db.query(DealerPinSubscription.id)
        .filter(DealerPinSubscription.user_id == broker_id)
        .first()
        is not None
    ) or (
        db.query(DealerAreaSubscription.id)
        .filter(DealerAreaSubscription.user_id == broker_id)
        .first()
        is not None
    )
    if not has_pin_row:
        return False
    check_now = now or _utcnow_naive()
    active_legacy = (
        db.query(Subscription.id)
        .join(Plan, Plan.id == Subscription.plan_id)
        .filter(
            Subscription.user_id == broker_id,
            Subscription.status == "ACTIVE",
            Subscription.suspended_at.is_(None),
            Plan.role == "BROKER",
            ~Plan.code.in_(_PIN_PLAN_CODES),
            or_(Subscription.end_date.is_(None), Subscription.end_date > check_now),
        )
        .first()
    )
    return active_legacy is None


def postcode_ids_for_pincodes(db: Session, pincodes) -> list[int]:
    """Postcode ids whose normalized 6-digit PIN matches any normalized PIN in `pincodes`."""
    norm_pins = sorted({p for raw in (pincodes or []) if (p := normalize_pincode(raw))})
    if not norm_pins:
        return []
    rows = (
        db.query(Postcode.id, Postcode.pincode)
        .filter(
            or_(
                Postcode.pincode.in_(norm_pins),
                _normalized_postcode_pincode_expr().in_(norm_pins),
            )
        )
        .all()
    )
    pin_set = set(norm_pins)
    return sorted(int(pid) for pid, raw_pin in rows if normalize_pincode(raw_pin) in pin_set)


def active_pin_postcode_ids(
    db: Session, broker_id: int, *, now: datetime | None = None
) -> list[int]:
    """Postcode ids matching the broker's actively purchased, unexpired PIN codes."""
    pin_map = active_dealer_pin_subscriptions(db, broker_id, now=now)
    if not pin_map:
        return []
    return postcode_ids_for_pincodes(db, list(pin_map.keys()))


def active_postcode_ids(db: Session, broker_id: int) -> list[int]:
    """Postcode ids the broker currently covers (active PINs or unexpired grants)."""
    if uses_pin_subscriptions(db, broker_id):
        return active_pin_postcode_ids(db, broker_id)
    return sorted(int(g.postcode_id) for g in _active_grants(db, broker_id).all())


def area_postcode_ids(db: Session, broker_id: int) -> list[int]:
    """Postcode ids the broker may browse listings in.

    For PIN-code-subscription dealers (`dealer_pin_subscriptions`), returns ONLY
    postcodes matching the dealer's actively purchased, unexpired 6-digit PINs
    — never expanding across locality names/ids to unpurchased PINs.

    For legacy locality-based / free-trial agents without `dealer_pin_subscriptions`,
    expands via `Postcode.locality_id` from unexpired `broker_postcode_access_current`.
    """
    if uses_pin_subscriptions(db, broker_id):
        return active_pin_postcode_ids(db, broker_id)
    granted_localities = (
        db.query(Postcode.locality_id)
        .join(BrokerPostcodeAccessCurrent, BrokerPostcodeAccessCurrent.postcode_id == Postcode.id)
        .filter(BrokerPostcodeAccessCurrent.broker_user_id == broker_id, _grant_is_active())
    )
    rows = db.query(Postcode.id).filter(Postcode.locality_id.in_(granted_localities.scalar_subquery())).all()
    return sorted(int(pid) for (pid,) in rows)


def filtered_area_postcode_ids(
    db: Session, broker_id: int, pincodes: list[str] | None = None
) -> list[int]:
    """Covered postcode ids, optionally narrowed to the intersection with requested PINs.

    When ``pincodes`` is None or empty, returns ALL covered postcodes (All Locations).
    Uncovered or expired PIN codes are never included even if requested by the client.
    """
    allowed = area_postcode_ids(db, broker_id)
    if not allowed or not pincodes:
        return allowed
    raw_tokens = [str(p).strip() for p in pincodes if str(p).strip()]
    if not raw_tokens:
        return allowed
    clean_pins = {normalize_pincode(tok) or tok for tok in raw_tokens}
    rows = (
        db.query(Postcode.id, Postcode.pincode)
        .filter(Postcode.id.in_(allowed))
        .all()
    )
    return sorted(
        int(pid)
        for pid, raw_pin in rows
        if (normalize_pincode(raw_pin) or str(raw_pin).strip()) in clean_pins
    )


def list_covered_locations(db: Session, broker_id: int) -> list[dict]:
    """The broker's own active, unexpired covered postcodes, ordered by pincode.
    Only the caller's rows are ever read."""
    if uses_pin_subscriptions(db, broker_id):
        pin_map = active_dealer_pin_subscriptions(db, broker_id)
        pids = postcode_ids_for_pincodes(db, list(pin_map.keys()))
        if not pids:
            return []
        rows = (
            db.query(
                Postcode.id.label("postcode_id"),
                Postcode.pincode,
                Locality.name.label("locality"),
                City.name.label("city"),
            )
            .join(Locality, Postcode.locality_id == Locality.id)
            .join(Village, Locality.village_id == Village.id)
            .join(Taluk, Village.taluk_id == Taluk.id)
            .join(District, Taluk.district_id == District.id)
            .join(City, District.city_id == City.id)
            .filter(Postcode.id.in_(pids))
            .order_by(Postcode.pincode)
            .all()
        )
        out = []
        for r in rows:
            norm = normalize_pincode(r.pincode)
            exp = pin_map.get(norm) if norm else None
            out.append(
                {
                    "postcode_id": int(r.postcode_id),
                    "pincode": norm or r.pincode,
                    "locality": r.locality,
                    "city": r.city,
                    "expires_at": exp.replace(tzinfo=timezone.utc) if exp else None,
                }
            )
        return out

    rows = (
        db.query(
            BrokerPostcodeAccessCurrent.postcode_id,
            BrokerPostcodeAccessCurrent.expires_at,
            Postcode.pincode,
            Locality.name.label("locality"),
            City.name.label("city"),
        )
        .join(Postcode, BrokerPostcodeAccessCurrent.postcode_id == Postcode.id)
        .join(Locality, Postcode.locality_id == Locality.id)
        .join(Village, Locality.village_id == Village.id)
        .join(Taluk, Village.taluk_id == Taluk.id)
        .join(District, Taluk.district_id == District.id)
        .join(City, District.city_id == City.id)
        .filter(
            BrokerPostcodeAccessCurrent.broker_user_id == broker_id,
            _grant_is_active(),
        )
        .order_by(Postcode.pincode)
        .all()
    )
    return [
        {
            "postcode_id": int(r.postcode_id),
            "pincode": r.pincode,
            "locality": r.locality,
            "city": r.city,
            # Naive UTC in the DB (the same rule _active_grants compares
            # with); returned as explicit UTC. granted_at is deliberately not
            # returned: it is a MySQL-server-clock default, not app-set UTC.
            "expires_at": r.expires_at.replace(tzinfo=timezone.utc) if r.expires_at else None,
        }
        for r in rows
    ]


def get_profile(db: Session, broker_id: int) -> dict:
    user = users_roles.get_user(db, broker_id)
    return {
        "user_id": user.id,
        "display_name": user.display_name,
        "role": "BROKER",
        "covered_location_count": len(active_postcode_ids(db, broker_id)),
        "unavailable": list(UNAVAILABLE_PROFILE),
    }


def get_dashboard(db: Session, broker_id: int) -> dict:
    ids = active_postcode_ids(db, broker_id)
    available = 0 if not ids else listing_svc.search_listings(db, page=1, page_size=0, postcode_ids=ids)[1]
    return {
        "available_property_count": available,
        "covered_location_count": len(ids),
        "coverage_limit": None,
        "subscription": None,
        "new_lead_count": None,
        "earnings": None,
        "unavailable": list(UNAVAILABLE_DASHBOARD),
    }
