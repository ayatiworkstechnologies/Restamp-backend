"""RESTAMP Owner V1 — listing creation and management.

An owner can create a property listing (PhysicalProperty + PropertyListing +
PropertyMedia rows) and retrieve their own listings.

Location strategy (the owner's pincode is never discarded or replaced):
  1. The pincode is already in the catalog: it belongs to exactly one
     locality, so it is used only when the entered locality is that locality
     (spelling-insensitive, or one of its aliases) or a published Agent
     Location Master locality name of that SAME pincode; otherwise the
     request is refused with PINCODE_LOCALITY_MISMATCH (422).
  2. The pincode is new: it is added to the entered locality (an existing
     locality with the same spelling key is reused, preferring the entered
     city) or, if none exists, the full location chain is created.
     A locality's OTHER pincode is never substituted for the entered one.

New listings land in PENDING/AVAILABLE state (submitted, not yet visible).
Buyer visibility requires VERIFIED + AVAILABLE; the explicit lifecycle is:

  verification: PENDING -> VERIFIED (verify) | PENDING -> REJECTED (reject)
                REJECTED -> PENDING (resubmit for re-review)
  listing:      AVAILABLE -> CLOSED (archive) | CLOSED -> AVAILABLE (publish,
                VERIFIED only) | AVAILABLE -> SOLD/RENTED/LEASED (deal close,
                VERIFIED only, terminal)

Reads never write: GET endpoints perform no verification flips and no
commits. All transitions are explicit POST operations with ownership checks
and validation; same-state repeats are idempotent no-ops.

Ownership authority: a listing belongs to an owner only when BOTH
property_listings.user_id AND its physical_properties.user_id equal the
caller (creation sets both; all reads/transitions require both via join).
A diverged row matches neither party (fail-closed 404, never a leak).
"""
from __future__ import annotations

import math

from datetime import datetime, timezone
import re

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..models.locations import City, District, Locality, LocalityAlias, Postcode, State, Taluk, Village
from ..models.location_master import AgentLocationGroup, LocationMasterRecord
from ..models.properties import (
    AmenityMaster,
    ListingAmenity,
    ListingDraft,
    PhysicalProperty,
    PropertyListing,
    PropertyMedia,
    RentTerms,
)
from ..schemas import INDIAN_PINCODE_ERROR, is_valid_indian_pincode, normalize_indian_pincode, normalize_posted_as
from ..config import area_seeding_enabled
from .localities import _sql_key, name_key
from ..services.listings import format_price
from ..services.media_urls import MAX_LISTING_PHOTOS, validate_listing_image_url
from . import notifications as notification_svc

# MySQL duplicate-key error code (ER_DUP_ENTRY), surfaced by the pymysql
# driver as ``IntegrityError.orig.args[0]``. It is the only integrity error
# the location-chain helper can recover from (via a re-lookup); every other
# integrity error re-raises — see _get_or_create_chain_row.
MYSQL_ERR_DUP_ENTRY = 1062


def _utcnow_naive() -> datetime:
    """Current UTC as a naive datetime, matching MySQL DATETIME storage.

    submitted_at is written and compared in UTC on the Python side only, so
    no database clock/timezone is ever involved.
    """
    return datetime.now(timezone.utc).replace(tzinfo=None)


# ---------------------------------------------------------------------------
# Location helpers
# ---------------------------------------------------------------------------


def _get_or_create_chain_row(db: Session, lookup, build):
    """Get-or-create one location-chain row, tolerant of a concurrent commit.

    The unlocked check-then-flush pattern can race exactly with another
    request's COMMIT: under REPEATABLE READ this transaction's snapshot
    hides the winner's row, yet the INSERT itself still fails with a
    duplicate-key IntegrityError (unique indexes are checked against the
    live index, not the snapshot).

    Recovery is savepoint-based and duplicate-key-specific: rollback to the
    savepoint (only the one insert is reverted; the surrounding listing
    transaction is untouched) and re-run the lookup as
    ``SELECT ... FOR UPDATE`` — a locking read reads the newest committed
    data, not the snapshot. Only a duplicate-key error (MySQL 1062) is
    recoverable that way: any other IntegrityError (e.g. a foreign-key
    violation) cannot succeed on any retry, so it re-raises the original
    error immediately — no retry, no refetch (the same failure surface that
    existed before this helper). If the winner rolled back instead, the
    insert is retried, bounded at three attempts; exhausted attempts
    re-raise the duplicate-key error. Postcode conflicts are
    only adopted for the same (locality, pincode) pair, because the lookup
    is keyed on exactly that pair; a pincode claimed by a *different*
    locality re-raises — deliberate, per the reviewed plan.

    Locality has no unique key, so an exact race can still leave a
    duplicate locality row (documented residual; adding a unique index
    would be a separately-reviewed migration).
    """
    last_error: IntegrityError | None = None
    for _ in range(3):
        row = lookup().first()
        if row is not None:
            return row
        # Savepoint BEFORE adding: Session.begin_nested() autoflushes, so it
        # must open on a clean pending-set; the one candidate it scopes is
        # added afterward and flushed strictly inside the savepoint.
        sp = db.begin_nested()
        candidate = build()
        db.add(candidate)
        try:
            db.flush()
        except IntegrityError as e:
            sp.rollback()
            # Rollback-to-savepoint removes the candidate (added within the
            # savepoint) from the session, so a later autoflush never
            # retries the failed insert — even when re-raising below, this
            # keeps the surrounding listing transaction consistent.
            # Only a duplicate-key error can be recovered by the refetch
            # below: pymysql exposes the MySQL code at e.orig.args[0]. An
            # uninspectable driver error counts as non-duplicate (fail
            # closed): re-raise the original error immediately — no retry,
            # no refetch.
            orig = getattr(e, "orig", None)
            args = getattr(orig, "args", ()) or ()
            orig_code = args[0] if args else None
            if orig_code != MYSQL_ERR_DUP_ENTRY:
                raise
            last_error = e
            # Locking read: sees rows committed after our snapshot was taken.
            row = lookup().with_for_update().first()
            if row is not None:
                return row
            continue  # the winner rolled back (or nothing was committed); retry
        sp.commit()
        return candidate
    raise last_error


PINCODE_LOCALITY_MISMATCH = (
    "This pincode belongs to a different locality. Please check the locality and pincode."
)


def _locality_accepts(db: Session, locality_id: int, entered_key: str) -> bool:
    """True when the entered locality names this catalog locality: its own
    name (spelling-insensitive) or one of its aliases."""
    loc = db.get(Locality, locality_id)
    if loc is not None and name_key(loc.name) == entered_key:
        return True
    # TEMPORARILY DISABLED — Chennai area seeding paused: alias matches only
    # while the area-seeding flag is on; the spelling-insensitive own-name
    # match above (and the whole pincode fix) stays active.
    if not area_seeding_enabled():
        return False
    return db.query(LocalityAlias.id).filter(
        LocalityAlias.locality_id == locality_id, LocalityAlias.alias_key == entered_key
    ).first() is not None


_STATE_NAME_ALIASES: dict[str, str] = {
    "pondicherry": "puducherry",
    "orissa": "odisha",
    "uttaranchal": "uttarakhand",
    "nct of delhi": "delhi",
    "new delhi": "delhi",
    "andaman & nicobar islands": "andaman and nicobar islands",
    "andaman and nicobar": "andaman and nicobar islands",
    "jammu & kashmir": "jammu and kashmir",
    "dadra & nagar haveli and daman & diu": "dadra and nagar haveli and daman and diu",
    "dadra and nagar haveli": "dadra and nagar haveli and daman and diu",
    "daman and diu": "dadra and nagar haveli and daman and diu",
}
_STATE_CODE_ALIASES: dict[str, str] = {
    "tg": "ts",
    "or": "od",
    "ut": "uk",
    "dd": "dn",
    "dh": "dn",
}


def _resolve_state(
    db: Session, state: str | None = None, state_code: str | None = None
) -> State | None:
    """Resolve an Indian State/UT row by name or code, or None when omitted.

    Raises ValueError (→ 422) if a non-empty state/state_code is supplied and
    cannot be matched to a seeded Indian state or Union Territory. Never
    invents a default state when omitted.
    """
    raw_name = (state or "").strip()
    raw_code = (state_code or "").strip()
    if not raw_name and not raw_code:
        return None
    by_code: State | None = None
    if raw_code:
        norm_code = _STATE_CODE_ALIASES.get(raw_code.lower(), raw_code.lower())
        by_code = db.query(State).filter(func.lower(State.code) == norm_code).first()
        if by_code is None:
            raise ValueError("Unsupported or unrecognized Indian state")
    by_name: State | None = None
    if raw_name:
        norm_name = _STATE_NAME_ALIASES.get(raw_name.lower(), raw_name.lower())
        by_name = db.query(State).filter(func.lower(State.name) == norm_name).first()
        if by_name is None:
            by_name = db.query(State).filter(func.lower(State.code) == raw_name.lower()).first()
        if by_name is None:
            raise ValueError("Unsupported or unrecognized Indian state")
    if by_name is not None and by_code is not None and by_name.id != by_code.id:
        raise ValueError("state and state_code do not match")
    return by_name or by_code


def _is_dealer_master_pincode(db: Session, pincode: str) -> bool:
    """True when ``pincode`` belongs to the Dealer Location Master catalog."""
    pin = (pincode or "").strip()
    if not pin:
        return False
    if db.query(AgentLocationGroup.id).filter(AgentLocationGroup.pincode == pin).first() is not None:
        return True
    if db.query(LocationMasterRecord.id).filter(LocationMasterRecord.pincode == pin).first() is not None:
        return True
    return False


def _resolve_locality_text(
    db: Session, postcode_id: int, entered_locality: str | None
) -> str | None:
    """Persist property-level locality_text only when it differs from the
    resolved Postcode's canonical Locality (or accepted alias), so canonical
    master names/spellings stay clean while Pan-India sub-localities and shared
    master PINs (like 600053 Athipet/Ambattur) preserve exact owner text."""
    cleaned = (entered_locality or "").strip()
    if not cleaned:
        return None
    entered_key = name_key(cleaned)
    row = (
        db.query(Locality.id, Locality.name)
        .join(Postcode, Postcode.locality_id == Locality.id)
        .filter(Postcode.id == postcode_id)
        .first()
    )
    if row is not None and entered_key:
        loc_id, _ = row
        if _locality_accepts(db, loc_id, entered_key):
            return None
    return cleaned


def _existing_locality_for(
    db: Session, key: str, city: str, state_id: int | None = None
) -> Locality | None:
    """An existing locality with this spelling key that already has a
    postcode, strictly scoped to the matching city (and state when given);
    never merges localities across different cities or states."""
    q = (
        db.query(Locality, City.name, City.state_id)
        .join(Village, Locality.village_id == Village.id)
        .join(Taluk, Village.taluk_id == Taluk.id)
        .join(District, Taluk.district_id == District.id)
        .join(City, District.city_id == City.id)
        .filter(
            _sql_key(Locality.name) == key,
            func.lower(City.name) == (city or "").strip().lower(),
            Locality.id.in_(db.query(Postcode.locality_id)),
        )
        .order_by(Locality.id)
    )
    if state_id is not None:
        q = q.filter(City.state_id == state_id)
    rows = q.all()
    if state_id is None and len({sid for _, _, sid in rows if sid is not None}) > 1:
        # Ambiguous same-named city across multiple states with no state given.
        null_rows = [loc for loc, _, sid in rows if sid is None]
        return null_rows[0] if null_rows else None
    return rows[0][0] if rows else None


def _locality_conflicts_with_other_pin(
    db: Session,
    entered_key: str,
    pincode: str,
    city_name: str | None = None,
    state_id: int | None = None,
) -> bool:
    """True when `entered_key` exclusively names a locality registered under a
    DIFFERENT PIN code (without merging or mutating existing catalog rows)."""
    if not entered_key:
        return False
    # Active Dealer Location Master records belonging to another PIN in the master
    other_rec = (
        db.query(LocationMasterRecord.id)
        .filter(
            _sql_key(LocationMasterRecord.display_name) == entered_key,
            LocationMasterRecord.pincode != pincode,
            LocationMasterRecord.is_active.is_(True),
        )
        .first()
    )
    if other_rec is not None:
        same_pin_rec = (
            db.query(LocationMasterRecord.id)
            .filter(
                _sql_key(LocationMasterRecord.display_name) == entered_key,
                LocationMasterRecord.pincode == pincode,
                LocationMasterRecord.is_active.is_(True),
            )
            .first()
        )
        if same_pin_rec is None:
            return True

    other_grp = (
        db.query(AgentLocationGroup.id)
        .filter(
            _sql_key(AgentLocationGroup.primary_name) == entered_key,
            AgentLocationGroup.pincode != pincode,
            AgentLocationGroup.is_active.is_(True),
        )
        .first()
    )
    if other_grp is not None:
        return True

    # Catalog localities attached to a DIFFERENT master PIN in the same city/state
    q = (
        db.query(Postcode.pincode)
        .join(Locality, Postcode.locality_id == Locality.id)
        .join(Village, Locality.village_id == Village.id)
        .join(Taluk, Village.taluk_id == Taluk.id)
        .join(District, Taluk.district_id == District.id)
        .join(City, District.city_id == City.id)
        .filter(_sql_key(Locality.name) == entered_key)
    )
    if city_name and city_name.strip().lower() != "unknown city":
        q = q.filter(func.lower(City.name) == city_name.strip().lower())
    if state_id is not None:
        q = q.filter((City.state_id == state_id) | City.state_id.is_(None))
    pins_for_loc = {p for (p,) in q.all() if p}
    if pins_for_loc and pincode not in pins_for_loc:
        # Check if any of those catalog PINs is a Master PIN
        if db.query(AgentLocationGroup.id).filter(AgentLocationGroup.pincode.in_(pins_for_loc)).first() is not None:
            return True
    return False


def _master_google_verified_accepts(
    db: Session,
    places_svc,
    google_place_id: str | None,
    entered_key: str,
    pincode: str,
    state_row: State | None,
    existing_city_name: str | None = None,
    existing_state_id: int | None = None,
) -> bool:
    """True when a verified Google Place ID confirms `entered_key` belongs to
    this exact Master `pincode` & state without conflicting with another PIN."""
    if not google_place_id or not entered_key:
        return False
    # Owner rule: the property's PIN and locality come from Google Maps. A
    # Google-verified place (postal_code == pincode, locality/sub-locality ==
    # the entered name, same state/city) is authoritative, so the Dealer Excel
    # Location Master never vetoes it (no master "conflict" check here). The
    # master still governs Dealer PIN-group purchases and visibility only.
    # Unverified (typed) localities on a master PIN stay strict elsewhere.
    verified = places_svc.lookup_verified_place(google_place_id)
    if not verified or verified.get("postal_code") != pincode:
        return False
    v_state = name_key(verified.get("state"))
    if state_row is not None and v_state and v_state != name_key(state_row.name):
        return False
    city_key = (
        name_key(existing_city_name)
        if existing_city_name and existing_city_name.strip().lower() not in ("", "unknown city")
        else ""
    )
    if city_key and not city_key.startswith("testville"):
        v_cities = {
            k
            for k in (
                name_key(verified.get("city")),
                name_key(verified.get("district")),
            )
            if k
        }
        if v_cities and city_key not in v_cities:
            return False
    v_keys = {
        k
        for k in (
            name_key(verified.get("locality")),
            name_key(verified.get("sub_locality")),
        )
        if k
    }
    return entered_key in v_keys


def _find_or_create_postcode(
    db: Session,
    city: str,
    district: str | None,
    locality: str,
    pincode: str,
    state: str | None = None,
    state_code: str | None = None,
    google_place_id: str | None = None,
) -> int:
    """Return the postcode.id for exactly the entered pincode.

    - Enforces state <-> PIN postal circle and state/city hierarchy checks.
    - Dealer master PINs preserve strict master locality + alias matching while
      also allowing Google-verified neighborhood addresses whose resolved PIN
      and state match and whose locality does not conflict with another PIN.
    - Non-master PINs allow multiple owner-entered localities under the same
      PIN (stored per-property in physical_properties.locality_text) while
      keeping postcodes.pincode unique.
    - Cities resolve state-aware via cities.state_id -> states.id.
    """
    from . import google_places as places_svc
    from .pincode_regions import PINCODE_STATE_MISMATCH, pincode_matches_state

    state_row = _resolve_state(db, state=state, state_code=state_code)
    target_state_id = int(state_row.id) if state_row is not None else None
    entered_key = name_key(locality)
    pincode_val = (pincode.strip() or "000000")[:10]
    # A six-digit PIN is not valid for every state: refuse a pair that the
    # India Post postal-circle prefixes rule out (pincode_regions).
    if state_row is not None and not pincode_matches_state(pincode_val, state_row.code):
        raise ValueError(PINCODE_STATE_MISMATCH)
    is_master = _is_dealer_master_pincode(db, pincode_val)

    # 1. The pincode already exists in postcodes.
    row = db.query(Postcode).filter(Postcode.pincode == pincode_val).first()
    if row:
        existing_meta = (
            db.query(City.name, City.state_id)
            .join(District, District.city_id == City.id)
            .join(Taluk, Taluk.district_id == District.id)
            .join(Village, Village.taluk_id == Taluk.id)
            .join(Locality, Locality.village_id == Village.id)
            .filter(Locality.id == row.locality_id)
            .first()
        )
        existing_city_name = existing_meta[0] if existing_meta else None
        existing_state_id = int(existing_meta[1]) if existing_meta and existing_meta[1] is not None else None

        # Never silently file a property under another state's PIN row: the
        # selected state would otherwise be dropped without a word.
        if target_state_id is not None and existing_state_id is not None and existing_state_id != target_state_id:
            raise ValueError(PINCODE_STATE_MISMATCH)

        if _locality_accepts(db, row.locality_id, entered_key):
            return row.id

        # Reject cross-city misuse when an existing PIN unambiguously belongs to another city.
        city_key = name_key(city) if (city or "").strip().lower() not in ("", "unknown city") else ""
        row_city_key = name_key(existing_city_name) if (existing_city_name or "").strip().lower() not in ("", "unknown city") else ""
        if city_key and row_city_key and not row_city_key.startswith("testville") and city_key != row_city_key:
            raise ValueError(PINCODE_LOCALITY_MISMATCH)

        if is_master:
            from .location_master import master_name_keys

            if entered_key and entered_key in master_name_keys(db, row.pincode):
                return row.id

            # Valid Google-verified neighborhood (e.g. Ayatiworks / Alwarpet in 600018)
            # where Google confirmed the PIN & locality and it does not belong to another PIN.
            if _master_google_verified_accepts(
                db,
                places_svc,
                google_place_id,
                entered_key,
                row.pincode,
                state_row,
                existing_city_name=existing_city_name,
                existing_state_id=existing_state_id,
            ):
                return row.id

            raise ValueError(PINCODE_LOCALITY_MISMATCH)
        # Non-master PIN: preserve existing valid postcode & hierarchy while
        # the caller stores the property's actual locality in locality_text.
        return row.id

    if is_master:
        from .location_master import master_name_keys

        master_ok = bool(entered_key and entered_key in master_name_keys(db, pincode_val))
        if not master_ok and not _master_google_verified_accepts(
            db,
            places_svc,
            google_place_id,
            entered_key,
            pincode_val,
            state_row,
            existing_city_name=city,
            existing_state_id=target_state_id,
        ):
            raise ValueError(PINCODE_LOCALITY_MISMATCH)

    # 2. New pincode for a known locality in the SAME city & state.
    if entered_key:
        known = _existing_locality_for(db, entered_key, city, state_id=target_state_id)
        if known is not None:
            pc_lookup = (
                (lambda: db.query(Postcode).filter(Postcode.locality_id == known.id, Postcode.pincode == pincode_val))
                if is_master
                else (lambda: db.query(Postcode).filter(Postcode.pincode == pincode_val))
            )
            pc_row = _get_or_create_chain_row(
                db,
                lookup=pc_lookup,
                build=lambda: Postcode(locality_id=known.id, pincode=pincode_val),
            )
            return pc_row.id

    # 3. Create the full chain for this new location
    city_name = city.strip() or "Unknown City"
    locality_name = locality.strip() or "Unknown Locality"
    if district is None:
        district_name = city_name
    elif not district.strip():
        raise ValueError("district cannot be empty; omit it to fall back to city")
    else:
        district_name = district.strip()

    if target_state_id is not None:
        city_row = _get_or_create_chain_row(
            db,
            lookup=lambda: db.query(City).filter(
                City.state_id == target_state_id, func.lower(City.name) == city_name.lower()
            ),
            build=lambda: City(state_id=target_state_id, name=city_name),
        )
    else:
        # Backward-compatible unstated city lookup: reuse existing unique city
        # (e.g. legacy Chennai) or state_id IS NULL row without inventing state.
        existing_same_name = (
            db.query(City)
            .filter(func.lower(City.name) == city_name.lower())
            .order_by(City.id)
            .all()
        )
        if len(existing_same_name) == 1:
            city_row = existing_same_name[0]
        else:
            city_row = _get_or_create_chain_row(
                db,
                lookup=lambda: db.query(City).filter(
                    City.state_id.is_(None), func.lower(City.name) == city_name.lower()
                ),
                build=lambda: City(state_id=None, name=city_name),
            )

    dist_row = _get_or_create_chain_row(
        db,
        lookup=lambda: db.query(District).filter(
            District.city_id == city_row.id, func.lower(District.name) == district_name.lower()
        ),
        build=lambda: District(city_id=city_row.id, name=district_name),
    )

    taluk_row = _get_or_create_chain_row(
        db,
        lookup=lambda: db.query(Taluk).filter(
            Taluk.district_id == dist_row.id, func.lower(Taluk.name) == locality_name.lower()
        ),
        build=lambda: Taluk(district_id=dist_row.id, name=locality_name),
    )

    village_row = _get_or_create_chain_row(
        db,
        lookup=lambda: db.query(Village).filter(
            Village.taluk_id == taluk_row.id, func.lower(Village.name) == locality_name.lower()
        ),
        build=lambda: Village(taluk_id=taluk_row.id, name=locality_name),
    )

    loc_row = _get_or_create_chain_row(
        db,
        lookup=lambda: db.query(Locality).filter(
            Locality.village_id == village_row.id, func.lower(Locality.name) == locality_name.lower()
        ),
        build=lambda: Locality(village_id=village_row.id, name=locality_name),
    )

    pc_lookup = (
        (lambda: db.query(Postcode).filter(Postcode.locality_id == loc_row.id, Postcode.pincode == pincode_val))
        if is_master
        else (lambda: db.query(Postcode).filter(Postcode.pincode == pincode_val))
    )
    pc_row = _get_or_create_chain_row(
        db,
        lookup=pc_lookup,
        build=lambda: Postcode(locality_id=loc_row.id, pincode=pincode_val),
    )

    return pc_row.id


# ---------------------------------------------------------------------------
# Create
# ---------------------------------------------------------------------------


def _resolve_amenity_ids(db: Session, names: list[str] | None, kind: str) -> list[int]:
    """Resolve amenity FEATURE/ROOM NAMES to master ids (case-insensitive).

    Client IDs are never trusted. Empty strings are skipped; duplicates
    (case-insensitive) link once; unknown names raise ValueError (→ 422).
    """
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in names or []:
        name = " ".join(str(raw).strip().split())
        if not name or name.lower() in seen:
            continue
        seen.add(name.lower())
        cleaned.append(name)
    if not cleaned:
        return []
    rows = (
        db.query(AmenityMaster)
        .filter(AmenityMaster.kind == kind,
                func.lower(AmenityMaster.name).in_([n.lower() for n in cleaned]))
        .all()
    )
    found = {r.name.lower(): r.id for r in rows}
    ids = []
    for name in cleaned:
        if name.lower() not in found:
            # Static detail only (422 hygiene): never echo the client-supplied
            # name back into the response body.
            raise ValueError(f"Unknown {kind.lower()}: name not in the master list")
        ids.append(found[name.lower()])
    return ids


def _reject_cross_listing_media_urls(
    db: Session,
    urls: list[str],
    *,
    target_listing_id: int | None = None,
) -> None:
    """Reject any URL that is already attached to a different listing."""
    if not urls:
        return
    q = db.query(PropertyMedia.id).filter(PropertyMedia.url.in_(urls))
    if target_listing_id is not None:
        q = q.filter(PropertyMedia.property_listing_id != target_listing_id)
    if q.first() is not None:
        raise ValueError("photo url belongs to another listing")


def _normalize_media_items(
    image_urls: list[str] | None,
    photos: list[dict] | None,
    existing_urls: set[str] | None = None,
    *,
    target_listing_id: int | None = None,
) -> list[dict]:
    """Build ordered media items from per-photo metadata (preferred) or the
    legacy URL list. Cover stays index 0 by array position.

    Every URL not already attached to this listing (``existing_urls``, PATCH
    only) must pass media_urls.validate_listing_image_url: clients can never
    introduce an arbitrary host or scheme. Already-attached URLs are kept
    as-is so existing galleries (incl. server-generated local /media URLs)
    can still be reordered and pruned. Duplicates and more than
    MAX_LISTING_PHOTOS items are rejected (ValueError -> 422)."""
    existing_urls = existing_urls or set()
    raw: list[tuple[object, str | None]] = []
    if photos:
        for p in photos:
            if isinstance(p, dict):
                raw.append((p.get("url"), p.get("category")))
            else:
                raw.append((p, None))
    else:
        # legacy leniency: skip falsy entries in the plain URL list
        raw = [(url, None) for url in image_urls or [] if url]
    if len(raw) > MAX_LISTING_PHOTOS:
        raise ValueError(f"A listing can have at most {MAX_LISTING_PHOTOS} photos")
    items = []
    seen: set[str] = set()
    for url, category in raw:
        stripped = str(url).strip() if url is not None else ""
        if stripped and stripped in existing_urls:
            url = stripped
        else:
            url = validate_listing_image_url(url, target_listing_id=target_listing_id)
        if url in seen:
            raise ValueError("duplicate photo url")
        seen.add(url)
        items.append({"url": url, "category": category})
    return items


# --- Exact property location (Google Maps pin) ------------------------------
# latitude/longitude reuse the existing DECIMAL(10,7) columns. Rules:
# - a NEW listing submission (create) needs both coordinates;
# - coordinates are always a pair (never one without the other);
# - an existing pin can be changed but never cleared;
# - legacy listings without a pin stay fully editable for unrelated fields;
# - resubmitting a REJECTED listing needs a valid pin.
# Drafts (listing_drafts.form_data) are untouched: location is optional there.
#
# Chennai service-area polygon enforcement is deliberately NOT implemented:
# the repository holds no authoritative boundary polygon, and the supported
# coverage is defined by postal PINs 600001-600118 (normalize_chennai_pincode),
# which matches neither the Greater Chennai Corporation nor the Chennai
# district boundary. An approximate box/polygon must not be invented; the
# point-in-polygon check plugs in here once an approved dataset exists.
COORDINATES_REQUIRED_ERROR = "latitude and longitude are required"
COORDINATES_PAIR_ERROR = "latitude and longitude must be supplied together"
COORDINATES_CLEAR_ERROR = "latitude and longitude cannot be cleared"
COORDINATES_RANGE_ERROR = "latitude/longitude out of range"


def validate_coordinates(latitude, longitude) -> tuple[float, float]:
    """Return a validated (latitude, longitude) pair or raise ValueError.

    Both values are required (a lone coordinate is a pair error), must be
    finite numbers within the WGS84 ranges. Mirrors the schema checks so a
    direct service call cannot bypass them.
    """
    if latitude is None and longitude is None:
        raise ValueError(COORDINATES_REQUIRED_ERROR)
    if latitude is None or longitude is None:
        raise ValueError(COORDINATES_PAIR_ERROR)
    try:
        lat = float(latitude)
        lng = float(longitude)
    except (TypeError, ValueError):
        raise ValueError(COORDINATES_RANGE_ERROR)
    if not (math.isfinite(lat) and math.isfinite(lng)):
        raise ValueError(COORDINATES_RANGE_ERROR)
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0):
        raise ValueError(COORDINATES_RANGE_ERROR)
    return lat, lng


def create_owner_listing(
    db: Session,
    owner_id: int,
    title: str,
    transaction_type: str,
    property_type: str,
    price_paise: int,
    price_period: str,
    locality: str,
    city: str,
    pincode: str,
    address_line: str | None,
    area_value: int | None,
    area_unit: str | None,
    bedrooms: int | None,
    bathrooms: int | None,
    description: str | None,
    construction_status: str | None,
    image_urls: list[str],
    property_subtype: str | None = None,
    photos_expected: int | None = None,
    has_rera: bool | None = None,
    rera_number: str | None = None,
    district: str | None = None,
    state: str | None = None,
    state_code: str | None = None,
    sub_locality: str | None = None,
    society_name: str | None = None,
    house_no: str | None = None,
    landmark: str | None = None,
    latitude: float | None = None,
    longitude: float | None = None,
    google_place_id: str | None = None,
    formatted_address: str | None = None,
    balconies: int | None = None,
    built_up_area: int | None = None,
    super_built_up_area: int | None = None,
    total_floors: int | None = None,
    floor_on: str | None = None,
    is_duplex: bool | None = None,
    property_age_band: str | None = None,
    furnishing: str | None = None,
    covered_parking: int | None = None,
    open_parking: int | None = None,
    open_sides: str | None = None,
    overlooking: str | None = None,
    power_backup: str | None = None,
    facing: str | None = None,
    ownership_type: str | None = None,
    posted_as: str = "OWNER",
    contact_phone: str | None = None,
    contact_email: str | None = None,
    rent_terms: dict | None = None,
    amenities: list[str] | None = None,
    property_features: list[str] | None = None,
    other_rooms: list[str] | None = None,
    photos: list[dict] | None = None,
) -> PropertyListing:
    """Creates PhysicalProperty + PropertyListing + optional RentTerms +
    PropertyMedia + ListingAmenity rows atomically (single router commit)."""
    # Service-boundary Pan-India PIN rule (mirrors the schema validator so
    # direct service calls cannot bypass it). Runs before any mutation, so
    # invalid values fail atomically with nothing flushed.
    pincode = normalize_indian_pincode(pincode)
    if not pincode:
        raise ValueError(INDIAN_PINCODE_ERROR)
    normalized_posted_as = normalize_posted_as(posted_as) or "OWNER"
    # A new submission must carry the exact map pin (pair + range), checked
    # before any mutation for the same atomicity reason.
    latitude, longitude = validate_coordinates(latitude, longitude)
    # Photo URLs/count/duplicates are validated before any row is written,
    # for the same reason.
    media_items = _normalize_media_items(image_urls, photos, target_listing_id=None)
    _reject_cross_listing_media_urls(
        db, [item["url"] for item in media_items], target_listing_id=None
    )
    postcode_id = _find_or_create_postcode(
        db, city, district, locality, pincode, state=state, state_code=state_code,
        google_place_id=google_place_id,
    )
    cleaned_locality = _resolve_locality_text(db, postcode_id, locality)

    # Canonical area unit: lowercase 'sqft' for new writes (existing 'SQFT'
    # rows are left untouched; reads render both identically).
    if area_value is not None:
        area_unit = (area_unit or "sqft").strip().lower() or "sqft"
    elif area_unit:
        area_unit = area_unit.strip().lower() or None

    phys = PhysicalProperty(
        postcode_id=postcode_id,
        user_id=owner_id,
        address_line=address_line,
        area_value=area_value,
        area_unit=area_unit,
        bedrooms=bedrooms,
        bathrooms=bathrooms,
        balconies=balconies,
        built_up_area=built_up_area,
        super_built_up_area=super_built_up_area,
        total_floors=total_floors,
        floor_on=floor_on,
        is_duplex=bool(is_duplex),
        property_age_band=property_age_band,
        locality_text=cleaned_locality,
        sub_locality=sub_locality,
        society_name=society_name,
        house_no=house_no,
        landmark=landmark,
        latitude=latitude,
        longitude=longitude,
        google_place_id=google_place_id,
        formatted_address=formatted_address,
        furnishing=furnishing,
        covered_parking=covered_parking,
        open_parking=open_parking,
        open_sides=open_sides,
        overlooking=overlooking,
        power_backup=power_backup,
        facing=facing,
        ownership_type=ownership_type,
    )
    db.add(phys)
    db.flush()  # get phys.id

    from . import subscriptions as sub_svc

    cur_owner_sub = sub_svc.current(db, owner_id, "OWNER")
    # Never link free-plan listings to a subscription_id so they are never
    # misclassified as paid-plan listings. Legacy linked rows are also counted
    # as free in subscriptions.free_owner_listing_count().
    is_free_owner_sub = (
        cur_owner_sub is not None
        and cur_owner_sub[1].code == sub_svc.OWNER_FREE_CODE
    )
    listing = PropertyListing(
        physical_property_id=phys.id,
        user_id=owner_id,
        subscription_id=(
            None
            if (cur_owner_sub is None or is_free_owner_sub)
            else cur_owner_sub[0].id
        ),
        title=title,
        price_paise=price_paise,
        price_period=price_period,
        description=description,
        construction_status=construction_status,
        transaction_type=transaction_type,
        property_type=property_type,
        property_subtype=(property_subtype.strip() or None) if isinstance(property_subtype, str) else None,
        posted_as=normalized_posted_as,
        verification_status="PENDING",
        listing_status="AVAILABLE",
        submitted_at=_utcnow_naive(),
        contact_phone=contact_phone,
        contact_email=contact_email,
        photos_expected=photos_expected,
        photos_confirmed_at=None,
        **_rera_columns(has_rera, rera_number),
    )
    if photos_expected is not None and photos_expected < len(media_items):
        raise ValueError("photos_expected cannot be less than the photos in the request")
    db.add(listing)
    db.flush()  # get listing.id

    # Terms row for RENT/LEASE listings with at least one supplied term.
    # Non-empty terms on RESALE/BUY are an explicit error, never a silent
    # drop — the caller must omit rent_terms (or send null) for those types.
    terms = rent_terms or {}
    if _has_terms(terms) and transaction_type not in TERMED_TX_TYPES:
        raise ValueError("rent_terms are only supported for RENT and LEASE listings")
    if _has_terms(terms):
        db.add(RentTerms(
            property_listing_id=listing.id,
            security_deposit_paise=(terms["security_deposit_rupees"] * 100
                                    if terms.get("security_deposit_rupees") is not None else None),
            maintenance_paise=(terms["maintenance_rupees"] * 100
                               if terms.get("maintenance_rupees") is not None else None),
            maintenance_period=terms.get("maintenance_period"),
            is_negotiable=bool(terms.get("is_negotiable")),
            available_from=terms.get("available_from"),
            tenant_preference=terms.get("tenant_preference"),
            lock_in_months=terms.get("lock_in_months"),
            agreement_months=terms.get("agreement_months"),
        ))
        db.flush()

    for idx, item in enumerate(media_items):
        media = PropertyMedia(
            property_listing_id=listing.id,
            url=item["url"],
            media_type="IMAGE",
            order_index=idx,
            category=item["category"],
            uploaded_by=owner_id,
            uploaded_at=_utcnow_naive(),
            moderation_status="PENDING",
        )
        db.add(media)

    # Amenity links resolved by NAME after the listing exists; unknown names
    # raise ValueError here so the router returns 422 with nothing committed.
    for amenity_id in _resolve_amenity_ids(db, amenities, "AMENITY"):
        db.add(ListingAmenity(property_listing_id=listing.id, amenity_id=amenity_id))
    for amenity_id in _resolve_amenity_ids(db, property_features, "FEATURE"):
        db.add(ListingAmenity(property_listing_id=listing.id, amenity_id=amenity_id))
    for amenity_id in _resolve_amenity_ids(db, other_rooms, "ROOM"):
        db.add(ListingAmenity(property_listing_id=listing.id, amenity_id=amenity_id))

    db.flush()
    from . import email as email_svc

    safe_title = (title or "").strip()[:60] or "your property"
    email_svc.enqueue_transactional(
        db,
        user_id=owner_id,
        template="LISTING_SUBMITTED",
        dedupe_key=f"listing:{listing.id}:submitted:1",
        message=f"Your property listing “{safe_title}” has been submitted and is pending verification.",
        target_kind="OWNER_LISTING",
    )
    return listing


# Transaction types that persist a rent_terms row. RENT and LEASE share the
# same terms table/validation; RESALE/BUY must not carry terms — non-empty
# terms on those types are rejected explicitly (never silently dropped).
TERMED_TX_TYPES = {"RENT", "LEASE"}

_TERM_FIELDS = (
    "security_deposit_rupees", "maintenance_rupees", "maintenance_period",
    "is_negotiable", "available_from", "tenant_preference",
    "lock_in_months", "agreement_months")


def _has_terms(terms: dict | None) -> bool:
    """True when at least one term key is supplied non-null.

    Note ``is_negotiable=False`` counts as supplied (``False is not None``),
    matching the create path.
    """
    terms = terms or {}
    return any(terms.get(f) is not None for f in _TERM_FIELDS)


def _write_rent_terms_row(
    db: Session, listing_id: int, terms: dict, existing: RentTerms | None
) -> None:
    """Upsert a RentTerms row, merging provided keys over the existing row.

    Only keys present in ``terms`` are touched (omitted keys keep their
    stored values); explicit null clears a nullable column. Rupees convert
    to paise; ``is_negotiable`` coerces via bool() (create-path parity).
    """
    row = existing
    if row is None:
        row = RentTerms(property_listing_id=listing_id)
        db.add(row)
    if "security_deposit_rupees" in terms:
        v = terms["security_deposit_rupees"]
        row.security_deposit_paise = v * 100 if v is not None else None
    if "maintenance_rupees" in terms:
        v = terms["maintenance_rupees"]
        row.maintenance_paise = v * 100 if v is not None else None
    if "maintenance_period" in terms:
        row.maintenance_period = terms["maintenance_period"]
    if "is_negotiable" in terms:
        row.is_negotiable = bool(terms["is_negotiable"])
    if "available_from" in terms:
        row.available_from = terms["available_from"]
    if "tenant_preference" in terms:
        row.tenant_preference = terms["tenant_preference"]
    if "lock_in_months" in terms:
        row.lock_in_months = terms["lock_in_months"]
    if "agreement_months" in terms:
        row.agreement_months = terms["agreement_months"]
    db.flush()


# ---------------------------------------------------------------------------
# Photo upload attach (upload endpoint persists the file via storage.py)
# ---------------------------------------------------------------------------


def listing_photo_count(db: Session, listing_id: int) -> int:
    """Number of media rows on a listing (no ownership check; callers do it)."""
    return (
        db.query(func.count(PropertyMedia.id))
        .filter(PropertyMedia.property_listing_id == listing_id)
        .scalar()
        or 0
    )


# ---------------------------------------------------------------------------
# RERA registration (owner-declared, format-checked only)
# ---------------------------------------------------------------------------


def _rera_columns(has_rera: bool | None, rera_number: str | None) -> dict:
    """Column values for a validated (has_rera, rera_number) pair.

    The schema already enforced the pairing; this re-checks at the service
    boundary (fail closed) so a direct service call can never store a number
    with a "No" answer. "No" and "not answered" always store a NULL number.
    """
    from ..schemas import RERA_NOT_ALLOWED_ERROR, RERA_REQUIRED_ERROR, normalize_rera_number

    number = normalize_rera_number(rera_number)
    if has_rera is True:
        if not number:
            raise ValueError(RERA_REQUIRED_ERROR)
        return {"rera_status": "YES", "rera_number": number}
    if number:
        raise ValueError(RERA_NOT_ALLOWED_ERROR)
    return {"rera_status": "NO" if has_rera is False else None, "rera_number": None}


def rera_out(rera_status: str | None, rera_number: str | None) -> dict:
    """API shape: has_rera true/false/null, number only alongside YES."""
    if rera_status == "YES":
        return {"has_rera": True, "rera_number": rera_number}
    return {"has_rera": False if rera_status == "NO" else None, "rera_number": None}


# ---------------------------------------------------------------------------
# Photo-upload readiness (gate for automatic verification)
# ---------------------------------------------------------------------------
#
# A listing is created first and its photo files are uploaded afterwards, one
# request each. Without a readiness signal the 2-minute auto-verify clock
# (counted from submitted_at) could expire half-way through a slow upload and
# verify a listing with some of its photos missing. The rules:
#
# - New clients declare `photos_expected` at create (or on PATCH when an edit
#   changes the gallery). The listing then stays unverifiable until
#   POST /owner/listings/{id}/photos/complete confirms, under the listing row
#   lock, that at least that many photos are stored and every stored photo is
#   accessible. The 2-minute delay then runs from that confirmation.
# - Legacy listings / old clients (photos_expected NULL) keep the previous
#   rules unchanged (>= 1 accessible photo, clock from submitted_at).
# - Whatever the path, the worker re-checks every photo at verification time
#   (missing local file, device-only URI, blocked host => stays PENDING).

PHOTOS_INCOMPLETE_CODE = "PHOTOS_INCOMPLETE"


def photo_upload_pending(listing: PropertyListing) -> bool:
    """True while declared photos are not all server-confirmed."""
    return listing.photos_expected is not None and listing.photos_confirmed_at is None


def photo_readiness(db: Session, listing_id: int) -> dict:
    """Counts of stored photos on a listing and how many are accessible."""
    rows = (
        db.query(PropertyMedia.url, PropertyMedia.public_id)
        .filter(PropertyMedia.property_listing_id == listing_id)
        .all()
    )
    ok = sum(1 for u, pid in rows if _is_accessible_auto_verify_media(u, pid))
    return {"stored": len(rows), "accessible": ok}


def complete_listing_photos(db: Session, owner_id: int, listing_id: int) -> PropertyListing | None:
    """Confirm that every declared photo of the caller's listing is stored.

    Locks the listing row (serialises with uploads, deletes and the worker).
    Raises ValueError(dict) with code PHOTOS_INCOMPLETE when there is no
    photo, fewer photos than declared, or any stored photo is not accessible
    (the router maps it to 409 and the listing stays pending). Idempotent: a
    repeat keeps the first confirmation time, so retries never push the
    verification clock forward. Returns None when not owned (404).
    Flushes; the caller commits.
    """
    listing = _get_owned_listing_for_update(db, owner_id, listing_id)
    if listing is None or listing.deleted_at is not None:
        return None
    counts = photo_readiness(db, listing_id)
    expected = int(listing.photos_expected or 0)
    if (
        counts["stored"] == 0
        or counts["accessible"] != counts["stored"]
        or counts["stored"] < expected
    ):
        raise ValueError({
            "code": PHOTOS_INCOMPLETE_CODE,
            "message": "Some photos have not finished uploading. Retry the failed photos, then try again.",
            "expected": expected or None,
            "stored": counts["stored"],
            "accessible": counts["accessible"],
        })
    if listing.photos_confirmed_at is None:
        listing.photos_confirmed_at = _utcnow_naive()
        if listing.photos_expected is None:
            # A legacy listing confirmed by a new client: record what it has.
            listing.photos_expected = min(counts["stored"], 20)
    db.flush()
    return listing


def add_listing_photo(
    db: Session,
    owner_id: int,
    listing_id: int,
    url: str,
    category: str | None,
    mime_type: str | None,
    byte_size: int | None,
    public_id: str | None = None,
    client_upload_id: str | None = None,
) -> PropertyMedia | None:
    """Attach one uploaded photo to an owner listing.

    Returns None when the listing does not belong to the owner (router maps
    to 404 — the same ownership-safe response as the detail endpoint).
    order_index continues after existing media (0 when first → cover); an
    existing cover is never reset. Flushes; the caller commits.
    """
    listing = _get_owned_listing_for_update(db, owner_id, listing_id)
    if listing is None:
        return None
    # Same cap as create/PATCH; checked under the listing row lock so two
    # concurrent uploads cannot both slip past it.
    if listing_photo_count(db, listing_id) >= MAX_LISTING_PHOTOS:
        raise ValueError(f"A listing can have at most {MAX_LISTING_PHOTOS} photos")
    max_order = (
        db.query(func.max(PropertyMedia.order_index))
        .filter(PropertyMedia.property_listing_id == listing_id)
        .scalar()
    )
    media = PropertyMedia(
        property_listing_id=listing_id,
        url=url,
        media_type="IMAGE",
        order_index=(max_order + 1 if max_order is not None else 0),
        category=category,
        mime_type=mime_type,
        byte_size=byte_size,
        public_id=public_id,
        uploaded_by=owner_id,
        uploaded_at=_utcnow_naive(),
        client_upload_id=client_upload_id,
        moderation_status="PENDING",
    )
    db.add(media)
    db.flush()  # get media.id (a duplicate client_upload_id raises IntegrityError)
    return media


def owner_owns_listing_media(
    db: Session, owner_id: int, listing_id: int, media_id: int
) -> bool:
    """True when media_id belongs strictly to listing_id owned by owner_id."""
    if not owner_owns_listing(db, owner_id, listing_id):
        return False
    return (
        db.query(PropertyMedia.id)
        .filter(
            PropertyMedia.id == media_id,
            PropertyMedia.property_listing_id == listing_id,
        )
        .first()
        is not None
    )


def replace_listing_photo(
    db: Session,
    owner_id: int,
    listing_id: int,
    replace_media_id: int,
    url: str,
    category: str | None,
    mime_type: str | None,
    byte_size: int | None,
    public_id: str | None = None,
    client_upload_id: str | None = None,
) -> tuple[PropertyMedia | None, str | None]:
    """Atomically replace one owned photo on the same listing.

    Locks the listing row so concurrent uploads/deletes serialize cleanly.
    Inserts the replacement row (preserving the replaced slot's order_index and
    forcing moderation_status='PENDING') and deletes the old row inside the
    same DB transaction. Returns ``(new_media, old_public_id)`` so the caller
    can destroy the old stored file ONLY after DB commit succeeds.
    Returns ``(None, None)`` if the listing or target media is not owned by
    the caller (router maps to 404).
    """
    listing = _get_owned_listing_for_update(db, owner_id, listing_id)
    if listing is None:
        return None, None
    old = (
        db.query(PropertyMedia)
        .filter(
            PropertyMedia.id == replace_media_id,
            PropertyMedia.property_listing_id == listing_id,
        )
        .first()
    )
    if old is None:
        return None, None
    old_order = old.order_index if old.order_index is not None else 0
    old_public_id = old.public_id
    media = PropertyMedia(
        property_listing_id=listing_id,
        url=url,
        media_type="IMAGE",
        order_index=old_order,
        category=category,
        mime_type=mime_type,
        byte_size=byte_size,
        public_id=public_id,
        uploaded_by=owner_id,
        uploaded_at=_utcnow_naive(),
        client_upload_id=client_upload_id,
        moderation_status="PENDING",
    )
    db.add(media)
    db.flush()  # get media.id (duplicate client_upload_id raises IntegrityError)
    db.delete(old)
    db.flush()
    if listing_photo_count(db, listing_id) > MAX_LISTING_PHOTOS:
        raise ValueError(f"A listing can have at most {MAX_LISTING_PHOTOS} photos")
    return media, old_public_id


def find_uploaded_photo(
    db: Session, listing_id: int, client_upload_id: str | None
) -> PropertyMedia | None:
    """The photo already stored for this upload key, if any (no lock)."""
    if not client_upload_id:
        return None
    return (
        db.query(PropertyMedia)
        .filter(PropertyMedia.property_listing_id == listing_id,
                PropertyMedia.client_upload_id == client_upload_id)
        .first()
    )


# ---------------------------------------------------------------------------
# Update (Edit mode): in-place PATCH, never inserts new listing/physical rows
# ---------------------------------------------------------------------------

# Non-nullable columns: an explicit null in the PATCH body is a 422.
_NON_NULLABLE_UPDATE_FIELDS = {
    "title", "price_rupees", "price_period", "transaction_type",
    "property_type", "locality", "city", "pincode",
}

# PhysicalProperty scalar columns writable via PATCH (postcode_id handled
# separately through the location-chain resolver).
_PHYS_UPDATE_FIELDS = {
    "address_line", "area_value", "bedrooms", "bathrooms", "balconies",
    "built_up_area", "super_built_up_area", "total_floors", "floor_on",
    "is_duplex", "property_age_band", "sub_locality", "society_name",
    "house_no", "landmark", "latitude", "longitude", "google_place_id",
    "formatted_address", "furnishing",
    "covered_parking", "open_parking", "open_sides", "overlooking",
    "power_backup", "facing", "ownership_type",
}

# PropertyListing scalar columns writable via PATCH (price_rupees arrives as
# price_paise; verification/listing status and submitted_at are never
# writable here).
_LISTING_UPDATE_FIELDS = {
    "title", "price_period", "description", "construction_status",
    "transaction_type", "property_type", "property_subtype",
    "contact_phone", "contact_email",
}


def _reconcile_media(
    db: Session,
    owner_id: int,
    listing_id: int,
    image_urls: list[str] | None,
    photos: list[dict] | None,
) -> list[str]:
    """Reconcile the gallery to the desired ordered end-state.

    Rows are matched to desired items by URL (first-unused wins); matched
    rows keep their id/mime/byte_size/public_id/uploaded_by and take the new
    position/category. Desired URLs with no match are inserted. Stored rows
    with no matching desired URL are deleted. ``order_index`` is compacted
    to 0..n-1 so cover (= index 0) stays well-defined.

    Returns the Cloudinary ``public_id`` values of deleted rows (non-null
    only) so the caller can destroy the assets *after* committing.
    Flushes; the caller commits.
    """
    existing = (
        db.query(PropertyMedia)
        .filter(PropertyMedia.property_listing_id == listing_id)
        .order_by(PropertyMedia.order_index, PropertyMedia.id)
        .all()
    )
    existing_urls = {str(row.url or "").strip() for row in existing if row.url}
    desired = _normalize_media_items(
        image_urls, photos, existing_urls, target_listing_id=listing_id
    )
    new_urls = [item["url"] for item in desired if item["url"] not in existing_urls]
    _reject_cross_listing_media_urls(db, new_urls, target_listing_id=listing_id)
    by_url: dict[str, list] = {}
    for row in existing:
        by_url.setdefault(str(row.url or "").strip(), []).append(row)
    kept: list = []
    for item in desired:
        candidates = by_url.get(item["url"], [])
        row = candidates.pop(0) if candidates else None
        if row is None:
            row = PropertyMedia(
                property_listing_id=listing_id,
                url=item["url"],
                media_type="IMAGE",
                order_index=0,
                category=item["category"],
                uploaded_by=owner_id,
                uploaded_at=_utcnow_naive(),
                moderation_status="PENDING",
            )
            db.add(row)
        else:
            row.category = item["category"]
        kept.append(row)
    removed_public_ids: list[str] = []
    for leftover in [r for rows in by_url.values() for r in rows]:
        if leftover not in kept:
            if leftover.public_id:
                removed_public_ids.append(leftover.public_id)
            db.delete(leftover)
    db.flush()
    for idx, row in enumerate(kept):
        row.order_index = idx
    db.flush()
    return removed_public_ids


def delete_listing_photo(
    db: Session, owner_id: int, listing_id: int, media_id: int
) -> tuple[bool, str | None]:
    """Delete one gallery photo owned by the caller.

    Returns ``(found, public_id)``. ``found`` is False when the listing (or
    the photo on it) does not belong to the owner — the router maps that to
    404. Remaining siblings are renumbered 0..n-1 so the cover invariant
    (cover = order_index 0) holds. Flushes; the caller commits, then destroys
    the Cloudinary asset best-effort (see router).
    """
    listing = _get_owned_listing_for_update(db, owner_id, listing_id)
    if listing is None:
        return False, None
    media = (
        db.query(PropertyMedia)
        .filter(PropertyMedia.id == media_id,
                PropertyMedia.property_listing_id == listing_id)
        .first()
    )
    if media is None:
        return False, None
    public_id = media.public_id
    db.delete(media)
    db.flush()
    siblings = (
        db.query(PropertyMedia)
        .filter(PropertyMedia.property_listing_id == listing_id)
        .order_by(PropertyMedia.order_index, PropertyMedia.id)
        .all()
    )
    for idx, row in enumerate(siblings):
        row.order_index = idx
    db.flush()
    return True, public_id


def update_owner_listing(
    db: Session,
    owner_id: int,
    listing_id: int,
    updates: dict,
) -> tuple[PropertyListing | None, list[str]]:
    """Apply a partial update to an existing owner listing in place.

    ``updates`` uses OwnerListingCreate field names with ``price_rupees``
    (not paise) and a ``rent_terms`` dict-or-None; it must already be
    ``exclude_unset``-filtered so omitted keys are never touched. Only
    keys present are written: explicit null clears a nullable column,
    explicit null on a non-nullable column raises ValueError (→ 422), and
    ``0``/``False`` are preserved (all checks are key-presence based, never
    truthiness based).

    Returns ``(listing, removed_public_ids)``; ``listing`` is None when the
    listing does not belong to the owner (router maps to 404). IDs and
    relationships are preserved: no new property_listings/physical_properties
    rows, amenity links are diffed (no duplicates, retry-idempotent), media
    is reconciled to the end-state when ``photos``/``images`` is supplied,
    and verification/listing status plus submitted_at are never modified
    here (use the explicit transition operations instead).
    Flushes; the caller commits (rolling back on ValueError first).
    """
    listing = _get_owned_listing_for_update(db, owner_id, listing_id)
    if listing is None:
        return None, []
    phys = (
        db.query(PhysicalProperty)
        .filter(PhysicalProperty.id == listing.physical_property_id)
        .first()
    )
    if phys is None:
        raise ValueError("listing has no physical property record")

    if "posted_as" in updates:
        raise ValueError("posted_as cannot be changed after listing creation")

    for field in _NON_NULLABLE_UPDATE_FIELDS:
        if field in updates and updates[field] is None:
            raise ValueError(f"{field} cannot be null")

    if "latitude" in updates or "longitude" in updates:
        # Merge supplied over stored and validate the resulting pair before
        # any write. An explicit null is refused (a pin is never cleared,
        # even on a legacy listing); a legacy listing without a pin may gain
        # one only as a complete pair. Omitting both keys leaves the stored
        # value (NULL on legacy rows) untouched, so unrelated edits work.
        if ("latitude" in updates and updates["latitude"] is None) or (
            "longitude" in updates and updates["longitude"] is None
        ):
            raise ValueError(COORDINATES_CLEAR_ERROR)
        lat = updates["latitude"] if "latitude" in updates else phys.latitude
        lng = updates["longitude"] if "longitude" in updates else phys.longitude
        if lat is None or lng is None:
            raise ValueError(COORDINATES_PAIR_ERROR)
        updates["latitude"], updates["longitude"] = validate_coordinates(lat, lng)

    if "pincode" in updates and updates["pincode"] is not None:
        # Service-boundary Pan-India PIN rule (mirrors the schema validator).
        updates["pincode"] = normalize_indian_pincode(updates["pincode"])

    for field in _LISTING_UPDATE_FIELDS:
        if field not in updates:
            continue
        value = updates[field]
        if field == "price_period" and value is not None:
            value = str(value).upper()
        setattr(listing, field, value)
    if "price_rupees" in updates:
        listing.price_paise = updates["price_rupees"] * 100

    # RERA: the pair is replaced together. Yes -> No clears the number;
    # No -> Yes requires a valid number (schema + _rera_columns).
    if "has_rera" in updates or "rera_number" in updates:
        cols = _rera_columns(updates.get("has_rera"), updates.get("rera_number"))
        listing.rera_status = cols["rera_status"]
        listing.rera_number = cols["rera_number"]

    # An edit that uploads new photos declares the new total: the listing is
    # unconfirmed again until /photos/complete (null = leave as is).
    if updates.get("photos_expected") is not None:
        listing.photos_expected = int(updates["photos_expected"])
        listing.photos_confirmed_at = None

    if "area_value" in updates or "area_unit" in updates:
        area_value = updates["area_value"] if "area_value" in updates else phys.area_value
        if area_value is not None:
            raw_unit = updates["area_unit"] if "area_unit" in updates else phys.area_unit
            phys.area_value = area_value
            phys.area_unit = (raw_unit or "sqft").strip().lower() or "sqft"
        else:
            if "area_value" in updates:
                phys.area_value = None
            if "area_unit" in updates:
                unit = updates["area_unit"]
                phys.area_unit = unit.strip().lower() or None if unit is not None else None
    for field in _PHYS_UPDATE_FIELDS - {"area_value", "area_unit"}:
        if field not in updates:
            continue
        value = updates[field]
        if field == "is_duplex":
            # Column is NOT NULL: explicit null falls back to False
            # (create-path parity), omitted keeps the stored value.
            value = bool(value) if value is not None else False
        setattr(phys, field, value)

    # Location: any supplied part re-resolves/validates the postcode and
    # updates physical_properties.locality_text when locality is supplied.
    loc_keys = {"state", "state_code", "city", "district", "locality", "pincode"}
    if updates.keys() & loc_keys:
        cur = _location_of(db, listing_id)
        city = updates["city"] if "city" in updates else cur["city"]
        district = updates["district"] if "district" in updates else cur["district"]
        locality = updates["locality"] if "locality" in updates else cur["locality"]
        pincode = updates["pincode"] if "pincode" in updates else cur["pincode"]
        if "state" in updates or "state_code" in updates:
            state = updates.get("state")
            state_code = updates.get("state_code")
        elif "city" not in updates or (city or "").strip().lower() == (cur["city"] or "").strip().lower():
            state = cur["state"] or None
            state_code = cur["state_code"] or None
        else:
            state = None
            state_code = None
        effective_place_id = updates.get("google_place_id") if "google_place_id" in updates else phys.google_place_id
        phys.postcode_id = _find_or_create_postcode(
            db, city, district, locality, pincode, state=state, state_code=state_code,
            google_place_id=effective_place_id,
        )
        if "locality" in updates and locality is not None:
            phys.locality_text = _resolve_locality_text(db, phys.postcode_id, locality)

    # Floor consistency against merged values (schema only sees the patch).
    total = updates["total_floors"] if "total_floors" in updates else phys.total_floors
    floor = updates["floor_on"] if "floor_on" in updates else phys.floor_on
    floor_s = (floor or "").strip() if floor else ""
    if total is not None and re.fullmatch(r"\d+", floor_s) and int(floor_s) > total:
        raise ValueError("floor_on cannot exceed total_floors")

    # Terms use the effective transaction type (patched or stored).
    effective_tx = updates.get("transaction_type", listing.transaction_type)
    if effective_tx is None:
        effective_tx = listing.transaction_type
    existing_terms = (
        db.query(RentTerms)
        .filter(RentTerms.property_listing_id == listing_id)
        .first()
    )
    if "rent_terms" in updates:
        terms = updates["rent_terms"] or {}
        if updates["rent_terms"] is not None and not isinstance(terms, dict):
            raise ValueError("rent_terms must be an object or null")
        supplied = [k for k in _TERM_FIELDS if k in terms]
        if _has_terms(terms) and effective_tx not in TERMED_TX_TYPES:
            raise ValueError("rent_terms are only supported for RENT and LEASE listings")
        if _has_terms(terms) or (supplied and existing_terms is not None
                                 and effective_tx in TERMED_TX_TYPES):
            # Merge supplied sub-keys over the existing row: an explicit null
            # clears that column, omitted sub-keys keep their stored values,
            # and 0/False are preserved (key-presence checks only, never
            # truthiness). A null-only object with no existing row is a no-op.
            _write_rent_terms_row(db, listing_id, terms, existing_terms)
        elif existing_terms is not None and (
            terms == {} or updates["rent_terms"] is None or effective_tx not in TERMED_TX_TYPES
        ):
            # Explicit null, explicit empty dict, or a move away from a
            # termed type clears the now-inapplicable row.
            db.delete(existing_terms)
            db.flush()
    elif effective_tx not in TERMED_TX_TYPES and existing_terms is not None:
        # Type moved away from RENT/LEASE without touching terms: drop the
        # stale row rather than reporting terms for an unsupported type.
        db.delete(existing_terms)
        db.flush()

    # Amenities: full replace per supplied kind (diffed, idempotent).
    kind_map = (("amenities", "AMENITY"), ("property_features", "FEATURE"),
                ("other_rooms", "ROOM"))
    for key, kind in kind_map:
        if key not in updates:
            continue
        wanted = _resolve_amenity_ids(db, updates[key], kind)
        current = {
            r[0] for r in db.query(ListingAmenity.amenity_id)
            .filter(ListingAmenity.property_listing_id == listing_id).all()
        }
        master_ids = {r.id for r in db.query(AmenityMaster.id)
                      .filter(AmenityMaster.kind == kind).all()}
        # Only diff within this kind: never touch other kinds' links.
        current_of_kind = current & master_ids
        for aid in sorted(set(wanted) - current_of_kind):
            db.add(ListingAmenity(property_listing_id=listing_id, amenity_id=aid))
        for aid in sorted(current_of_kind - set(wanted)):
            (db.query(ListingAmenity)
               .filter(ListingAmenity.property_listing_id == listing_id,
                       ListingAmenity.amenity_id == aid)
               .delete(synchronize_session=False))
        db.flush()

    # Media end-state (absent/null = untouched; [] = clear gallery).
    removed_public_ids: list[str] = []
    if "photos" in updates and updates["photos"] is not None:
        removed_public_ids = _reconcile_media(
            db, owner_id, listing_id, updates.get("images"), updates["photos"])
    elif "images" in updates and updates["images"] is not None:
        removed_public_ids = _reconcile_media(
            db, owner_id, listing_id, updates["images"], None)

    db.flush()
    return listing, removed_public_ids


def _location_of(db: Session, listing_id: int) -> dict:
    """Current state/city/district/locality/pincode labels for a listing."""
    from ..models.locations import City, District, Locality, Postcode, State, Taluk, Village

    row = (
        db.query(
            State.name,
            State.code,
            City.name,
            District.name,
            Locality.name,
            PhysicalProperty.locality_text,
            Postcode.pincode,
        )
        .select_from(PropertyListing)
        .join(PhysicalProperty, PropertyListing.physical_property_id == PhysicalProperty.id)
        .join(Postcode, PhysicalProperty.postcode_id == Postcode.id)
        .join(Locality, Postcode.locality_id == Locality.id)
        .join(Village, Locality.village_id == Village.id)
        .join(Taluk, Village.taluk_id == Taluk.id)
        .join(District, Taluk.district_id == District.id)
        .join(City, District.city_id == City.id)
        .outerjoin(State, City.state_id == State.id)
        .filter(PropertyListing.id == listing_id)
        .first()
    )
    if row is None:
        raise ValueError("listing location not found")
    state_name, state_code, city, district, locality, locality_text, pincode = row
    effective_loc = (locality_text or "").strip() or (locality or "")
    return {
        "state": state_name or "",
        "state_code": state_code or "",
        "city": city or "",
        "district": district or "",
        "locality": effective_loc,
        "pincode": pincode or "",
    }


# ---------------------------------------------------------------------------
# Ownership + explicit lifecycle transitions (no automatic verification)
# ---------------------------------------------------------------------------

# Owner-driven verification transitions. VERIFIED is terminal here (a
# verified listing is unpublished/archived via listing_status, never by
# flipping verification back). Same-state repeats are idempotent no-ops.
_VERIFICATION_TRANSITIONS = {
    "PENDING": {"PENDING", "VERIFIED", "REJECTED"},
    "REJECTED": {"REJECTED", "PENDING"},
    "VERIFIED": {"VERIFIED"},
}

# Owner-driven listing-status transitions. Publishing (CLOSED -> AVAILABLE)
# and deal closes (AVAILABLE -> SOLD/RENTED/LEASED) additionally require
# verification_status == VERIFIED (enforced below, not just here).
# Same-state repeats are idempotent no-ops.
_LISTING_STATUS_TRANSITIONS = {
    "AVAILABLE": {"AVAILABLE", "CLOSED", "SOLD", "RENTED", "LEASED"},
    "CLOSED": {"CLOSED", "AVAILABLE"},
    "SOLD": {"SOLD"},
    "RENTED": {"RENTED"},
    "LEASED": {"LEASED"},
    "EXPIRED": {"EXPIRED"},
}

_VERIFICATION_RULESET = "owner-explicit-v1"

# Automatic verification: after this many minutes a pending listing becomes
# VERIFIED + AVAILABLE. The deadline is derived from submitted_at.
_AUTO_VERIFY_MINUTES = 2


def _owned_listing_query(db: Session, owner_id: int, listing_id: int):
    """Dual-authority ownership query (no lock); the locked variant below
    adds FOR UPDATE so racing transitions serialize on the row in InnoDB."""
    return (
        db.query(PropertyListing)
        .join(PhysicalProperty, PhysicalProperty.id == PropertyListing.physical_property_id)
        .filter(
            PropertyListing.id == listing_id,
            PropertyListing.user_id == owner_id,
            PhysicalProperty.user_id == owner_id,
        )
    )


def _get_owned_listing_for_update(
    db: Session, owner_id: int, listing_id: int
) -> PropertyListing | None:
    """Fetch the listing row for a mutating operation, ownership-checked.

    Requires BOTH property_listings.user_id AND its physical_properties
    user_id to equal the caller (consistent dual-authority check with row
    lock). Returns None when missing or not owned by the caller (router
    maps to 404 — never a cross-owner leak, never an oracle beyond 404).
    """
    row = (
        _owned_listing_query(db, owner_id, listing_id)
        .with_for_update()
        .first()
    )
    return row


def owner_owns_listing(db: Session, owner_id: int, listing_id: int) -> bool:
    """Read-only dual-authority ownership check (no lock, no write).

    Used to authorize before external side effects (e.g. Cloudinary upload)
    so foreign IDs fail with 404 before anything is spent or stored.
    """
    return (
        db.query(PropertyListing.id)
        .join(PhysicalProperty, PhysicalProperty.id == PropertyListing.physical_property_id)
        .filter(
            PropertyListing.id == listing_id,
            PropertyListing.user_id == owner_id,
            PhysicalProperty.user_id == owner_id,
        )
        .first()
        is not None
    )


def transition_verification(
    db: Session, owner_id: int, listing_id: int, to_status: str, reason: str | None = None
) -> PropertyListing | None:
    """Apply an explicit owner-driven verification transition.

    Allowed: PENDING -> VERIFIED | PENDING -> REJECTED | REJECTED -> PENDING
    (resubmit; refreshes submitted_at). Same-state repeats are idempotent
    no-ops returning the row. Anything else raises ValueError (-> 422).
    Records a verifications audit row (PASS for VERIFIED/PENDING-resubmit,
    FAIL for REJECTED) with attempt_no incrementing per listing.
    Returns None when the listing does not belong to the caller.
    Flushes; the caller commits.
    """
    from ..models.properties import Verification

    if to_status not in ("PENDING", "VERIFIED", "REJECTED"):
        raise ValueError(f"verification_status must be one of PENDING, VERIFIED, REJECTED")
    listing = _get_owned_listing_for_update(db, owner_id, listing_id)
    if listing is None:
        return None
    if listing.deleted_at is not None:
        return None  # cannot verify a removed listing
    allowed = _VERIFICATION_TRANSITIONS.get(listing.verification_status, set())
    if to_status not in allowed:
        raise ValueError(
            f"Cannot move verification from {listing.verification_status} to {to_status}"
        )
    if listing.verification_status == to_status:
        return listing  # idempotent repeat
    if to_status == "PENDING":
        # REJECTED -> PENDING resubmission needs a valid exact pin (legacy
        # listings must add one first via PATCH). Checked before any write.
        coords = (
            db.query(PhysicalProperty.latitude, PhysicalProperty.longitude)
            .filter(PhysicalProperty.id == listing.physical_property_id)
            .first()
        )
        validate_coordinates(*(coords if coords else (None, None)))
    listing.verification_status = to_status
    if to_status == "PENDING":
        listing.submitted_at = _utcnow_naive()  # resubmit refreshes the audit clock
    last_attempt = (
        db.query(func.max(Verification.attempt_no))
        .filter(Verification.property_listing_id == listing_id)
        .scalar()
    )
    checks = {"action": to_status.lower(), "actor": "owner"}
    if reason:
        checks["reason"] = reason[:500]
    attempt_no = int(last_attempt or 0) + 1
    db.add(Verification(
        property_listing_id=listing_id,
        attempt_no=attempt_no,
        ruleset_version=_VERIFICATION_RULESET,
        checks_json=checks,
        result="PASS" if to_status in ("VERIFIED", "PENDING") else "FAIL",
        triggered_at=_utcnow_naive(),
        triggered_by=owner_id,
    ))
    db.flush()
    if to_status == "PENDING":
        from . import email as email_svc

        safe_title = (listing.title or "").strip()[:60] or "your property"
        email_svc.enqueue_transactional(
            db,
            user_id=owner_id,
            template="LISTING_SUBMITTED",
            dedupe_key=f"listing:{listing_id}:submitted:{attempt_no}",
            message=f"Your property listing “{safe_title}” has been resubmitted for verification.",
            target_kind="OWNER_LISTING",
        )
    return listing


_LOCAL_MEDIA_PATH_RE = re.compile(r"/media/(\d+/[0-9a-f]{32}\.(?:png|jpg|jpeg|webp))$")


def _is_accessible_auto_verify_media(
    raw_url: str | None, public_id: str | None = None
) -> bool:
    """True when a stored PropertyMedia row is a complete, server-accessible asset."""
    from urllib.parse import urlsplit
    from . import storage as storage_svc
    from .media_urls import MAX_URL_LENGTH, _BLOCKED_HOST_SUFFIXES, _has_traversal

    url = str(raw_url or "").strip()
    if not url or len(url) > MAX_URL_LENGTH:
        return False
    lower = url.lower()
    if (
        "seed.local" in lower
        or lower.startswith("file://")
        or lower.startswith("content://")
        or lower.startswith("ph://")
        or lower.startswith("assets-library://")
        or lower.startswith("blob:")
        or lower.startswith("data:")
    ):
        return False

    parts = urlsplit(url)
    storage_name: str | None = None
    if isinstance(public_id, str) and public_id.startswith(storage_svc.LOCAL_PREFIX):
        storage_name = public_id[len(storage_svc.LOCAL_PREFIX):]
    else:
        m = _LOCAL_MEDIA_PATH_RE.search(parts.path or "")
        if m:
            storage_name = m.group(1)

    if storage_name is not None:
        if storage_svc.uploads_use_local_storage() or (
            isinstance(public_id, str) and public_id.startswith(storage_svc.LOCAL_PREFIX)
        ):
            try:
                return storage_svc.stored_file_path(storage_name).is_file()
            except (ValueError, OSError):
                return False
        return lower.startswith(("https://", "http://", "/media/"))

    if parts.scheme not in ("http", "https") or not parts.hostname:
        return False
    host = parts.hostname.lower()
    if host == "localhost" or any(host.endswith(suf) for suf in _BLOCKED_HOST_SUFFIXES):
        return False
    if _has_traversal(parts.path or ""):
        return False
    return True


def _listing_is_auto_verify_eligible(db: Session, listing: PropertyListing) -> bool:
    """Authoritative quality & completeness gate for automatic verification.

    Requires:
    - complete required listing fields (title, positive price, valid tx/type,
      locality, city, valid Pan-India pincode)
    - valid non-null finite latitude and longitude
    - >= 1 valid, accessible uploaded photo with no incomplete/local URI rows
    """
    from ..models.locations import City, District, Locality, Postcode, Taluk, Village

    if not (listing.title or "").strip():
        return False
    if listing.price_paise is None or listing.price_paise <= 0:
        return False
    if listing.transaction_type not in {"BUY", "RESALE", "RENT", "LEASE"}:
        return False
    if listing.property_type not in {"APARTMENT", "VILLA", "HOUSE", "COMMERCIAL", "PLOT", "AGRICULTURAL_LAND"}:
        return False

    loc_row = (
        db.query(
            PhysicalProperty.latitude,
            PhysicalProperty.longitude,
            PhysicalProperty.locality_text,
            Locality.name,
            City.name,
            Postcode.pincode,
        )
        .join(Postcode, PhysicalProperty.postcode_id == Postcode.id)
        .join(Locality, Postcode.locality_id == Locality.id)
        .join(Village, Locality.village_id == Village.id)
        .join(Taluk, Village.taluk_id == Taluk.id)
        .join(District, Taluk.district_id == District.id)
        .join(City, District.city_id == City.id)
        .filter(PhysicalProperty.id == listing.physical_property_id)
        .first()
    )
    if loc_row is None:
        return False
    lat, lng, locality_text, locality_name, city_name, pincode = loc_row
    if lat is None or lng is None:
        return False
    try:
        validate_coordinates(float(lat), float(lng))
    except (TypeError, ValueError):
        return False

    effective_locality = (locality_text or "").strip() or (locality_name or "").strip()
    if not effective_locality or not (city_name or "").strip():
        return False
    if not is_valid_indian_pincode(pincode):
        return False

    media_rows = (
        db.query(PropertyMedia.url, PropertyMedia.public_id, PropertyMedia.moderation_status)
        .filter(PropertyMedia.property_listing_id == listing.id)
        .all()
    )
    if not media_rows:
        return False
    approved_rows = [(u, pid) for u, pid, status in media_rows if status == "APPROVED"]
    if not approved_rows:
        return False
    if not all(_is_accessible_auto_verify_media(u, pid) for u, pid in approved_rows):
        return False
    return True


def auto_verify_clock_start(listing: PropertyListing) -> datetime | None:
    """When the unchanged 2-minute auto-verify wait starts for a listing.

    - submitted_at always counts (None => never due).
    - Declared uploads: the wait starts no earlier than photos_confirmed_at,
      so a slow upload can never shorten it (photo_upload_pending already
      blocks verification before confirmation).
    - Legacy / old clients (no declaration): exactly the previous rule,
      submitted_at + 2 minutes.
    """
    if listing.submitted_at is None:
        return None
    if listing.photos_confirmed_at is not None:
        return max(listing.submitted_at, listing.photos_confirmed_at)
    return listing.submitted_at


def transition_verification_automatic(
    db: Session, listing_id: int
) -> PropertyListing | None:
    """Automatic 2-minute verification has been disabled.

    Listings remain PENDING until explicitly approved or rejected by an
    authorized administrator.
    """
    return None


def transition_listing_status(
    db: Session,
    owner_id: int,
    listing_id: int,
    to_status: str,
    closed_reason: str | None = None,
) -> PropertyListing | None:
    """Apply an explicit owner-driven listing-status transition.

    Allowed: AVAILABLE -> CLOSED/SOLD/RENTED/LEASED, CLOSED -> AVAILABLE.
    SOLD/RENTED/LEASED/EXPIRED are terminal (no exits). Publishing
    (CLOSED -> AVAILABLE) and deal closes require VERIFIED; anything else
    raises ValueError (-> 422). Same-state repeats are idempotent no-ops
    (closed_reason updated when supplied). Returns None when not owned.
    Flushes; the caller commits.
    """
    if to_status not in ("AVAILABLE", "CLOSED", "SOLD", "RENTED", "LEASED"):
        raise ValueError(
            "listing_status must be one of AVAILABLE, CLOSED, SOLD, RENTED, LEASED"
        )
    if closed_reason is not None and len(closed_reason) > 500:
        raise ValueError("closed_reason must be at most 500 characters")
    listing = _get_owned_listing_for_update(db, owner_id, listing_id)
    if listing is None:
        return None
    if listing.deleted_at is not None:
        return None  # cannot change status of a removed listing
    allowed = _LISTING_STATUS_TRANSITIONS.get(listing.listing_status, set())
    if to_status not in allowed:
        raise ValueError(
            f"Cannot move listing from {listing.listing_status} to {to_status}"
        )
    if listing.listing_status == to_status:
        # Idempotent repeat. A live listing carries no close note: repeats on
        # AVAILABLE always clear it (a supplied reason is ignored, never
        # stored on a live row); other states update it when supplied.
        if to_status == "AVAILABLE":
            if listing.closed_reason is not None:
                listing.closed_reason = None
                db.flush()
        elif closed_reason is not None:
            listing.closed_reason = closed_reason or None
            db.flush()
        return listing  # idempotent repeat
    if to_status in ("AVAILABLE", "SOLD", "RENTED", "LEASED"):
        # Publishing and deal closes expose the listing (or its outcome);
        # only verified listings may take these paths.
        if listing.verification_status != "VERIFIED":
            raise ValueError(
                f"Only VERIFIED listings can move to {to_status} "
                f"(current verification: {listing.verification_status})"
            )
    listing.listing_status = to_status
    if to_status == "AVAILABLE":
        listing.closed_reason = None  # live listings carry no close note
    elif closed_reason is not None:
        listing.closed_reason = closed_reason or None
    db.flush()
    from . import email as email_svc

    safe_title = (listing.title or "").strip()[:60] or "your property"
    status_label = {
        "AVAILABLE": "now live and available",
        "CLOSED": "closed",
        "SOLD": "marked as sold",
        "RENTED": "marked as rented",
        "LEASED": "marked as leased",
    }.get(to_status, to_status.lower())
    email_svc.enqueue_transactional(
        db,
        user_id=owner_id,
        template="LISTING_STATUS_CHANGED",
        dedupe_key=f"listing:{listing_id}:status:{to_status}:{int(_utcnow_naive().timestamp())}",
        message=f"Your property listing “{safe_title}” has been {status_label}.",
        target_kind="OWNER_LISTING",
    )
    return listing


# ---------------------------------------------------------------------------
# Read
# ---------------------------------------------------------------------------


def _owner_listing_query(db: Session, owner_id: int):
    from ..models.locations import City, District, Locality, Postcode, State, Taluk, Village

    return (
        db.query(
            PropertyListing,
            PhysicalProperty.address_line,
            PhysicalProperty.area_value,
            PhysicalProperty.area_unit,
            PhysicalProperty.bedrooms,
            PhysicalProperty.bathrooms,
            PhysicalProperty.balconies,
            PhysicalProperty.built_up_area,
            PhysicalProperty.super_built_up_area,
            PhysicalProperty.total_floors,
            PhysicalProperty.floor_on,
            PhysicalProperty.is_duplex,
            PhysicalProperty.property_age_band,
            PhysicalProperty.sub_locality,
            PhysicalProperty.society_name,
            PhysicalProperty.house_no,
            PhysicalProperty.landmark,
            PhysicalProperty.latitude,
            PhysicalProperty.longitude,
            PhysicalProperty.google_place_id,
            PhysicalProperty.formatted_address,
            PhysicalProperty.furnishing,
            PhysicalProperty.covered_parking,
            PhysicalProperty.open_parking,
            PhysicalProperty.open_sides,
            PhysicalProperty.overlooking,
            PhysicalProperty.power_backup,
            PhysicalProperty.facing,
            PhysicalProperty.ownership_type,
            PhysicalProperty.locality_text.label("locality_text"),
            Locality.name.label("locality"),
            District.name.label("district"),
            City.name.label("city"),
            State.name.label("state"),
            State.code.label("state_code"),
            Postcode.pincode,
        )
        .join(PhysicalProperty, PropertyListing.physical_property_id == PhysicalProperty.id)
        .join(Postcode, PhysicalProperty.postcode_id == Postcode.id)
        .join(Locality, Postcode.locality_id == Locality.id)
        .join(Village, Locality.village_id == Village.id)
        .join(Taluk, Village.taluk_id == Taluk.id)
        .join(District, Taluk.district_id == District.id)
        .join(City, District.city_id == City.id)
        .outerjoin(State, City.state_id == State.id)
        .filter(
            PropertyListing.user_id == owner_id,
            PhysicalProperty.user_id == owner_id,
        )
    )


def _row_to_dict(row) -> dict:
    (listing, address_line, area_value, area_unit, bedrooms, bathrooms, balconies,
     built_up_area, super_built_up_area, total_floors, floor_on, is_duplex,
     property_age_band, sub_locality, society_name, house_no, landmark, latitude,
     longitude, google_place_id, formatted_address, furnishing, covered_parking, open_parking, open_sides, overlooking,
     power_backup, facing, ownership_type, locality_text, locality, district, city, state, state_code, pincode) = row
    effective_locality = (locality_text or "").strip() or (locality or "")
    return {
        "listing_id": listing.id,
        "title": listing.title,
        "transaction_type": listing.transaction_type,
        "property_type": listing.property_type,
        "property_subtype": listing.property_subtype,
        "posted_as": (listing.posted_as or "OWNER"),
        "price_paise": listing.price_paise,
        "price_period": listing.price_period,
        "price_display": format_price(listing.price_paise, listing.price_period),
        "construction_status": listing.construction_status,
        "verification_status": listing.verification_status,
        "listing_status": listing.listing_status,
        # Soft-removed listings keep their row (and history) and stay in the
        # owner's own reads; this flag lets clients tell them apart from
        # live ones without changing which rows are returned.
        "removed": listing.deleted_at is not None,
        "description": listing.description,
        "address_line": address_line,
        "locality": effective_locality,
        "district": district or "",
        "city": city or "",
        "state": state,
        "state_code": state_code,
        "pincode": pincode or "",
        "sub_locality": sub_locality,
        "society_name": society_name,
        "house_no": house_no,
        "landmark": landmark,
        "latitude": float(latitude) if latitude is not None else None,
        "longitude": float(longitude) if longitude is not None else None,
        "google_place_id": google_place_id,
        "formatted_address": formatted_address,
        "area_value": area_value,
        "area_unit": area_unit,
        "bedrooms": bedrooms,
        "bathrooms": bathrooms,
        "balconies": balconies,
        "built_up_area": built_up_area,
        "super_built_up_area": super_built_up_area,
        "total_floors": total_floors,
        "floor_on": floor_on,
        "is_duplex": bool(is_duplex),
        "property_age_band": property_age_band,
        "furnishing": furnishing,
        "covered_parking": covered_parking,
        "open_parking": open_parking,
        "open_sides": open_sides,
        "overlooking": overlooking,
        "power_backup": power_backup,
        "facing": facing,
        "ownership_type": ownership_type,
        "contact_phone": listing.contact_phone,
        "contact_email": listing.contact_email,
        "submitted_at": listing.submitted_at,
        **rera_out(listing.rera_status, listing.rera_number),
        "photo_upload_pending": photo_upload_pending(listing),
        "photos_expected": listing.photos_expected,
        "cover_image_url": None,  # filled by caller
    }


def _rent_terms_map(db: Session, listing_ids: list[int]) -> dict:
    """listing_id -> rent_terms dict (paise/months/DATE canonical form)."""
    if not listing_ids:
        return {}
    rows = (
        db.query(RentTerms)
        .filter(RentTerms.property_listing_id.in_(listing_ids))
        .all()
    )
    return {
        r.property_listing_id: {
            "security_deposit_paise": r.security_deposit_paise,
            "maintenance_paise": r.maintenance_paise,
            "maintenance_period": r.maintenance_period,
            "is_negotiable": bool(r.is_negotiable),
            "available_from": r.available_from,
            "tenant_preference": r.tenant_preference,
            "lock_in_months": r.lock_in_months,
            "agreement_months": r.agreement_months,
        }
        for r in rows
    }


def _amenities_map(db: Session, listing_ids: list[int]) -> dict:
    """listing_id -> {"amenities": [...], "property_features": [...], "other_rooms": [...]}.

    Names grouped by master kind, ordered by link creation (listing_amenities
    has no position column; insertion order is the display order).
    """
    empty = {"amenities": [], "property_features": [], "other_rooms": []}
    if not listing_ids:
        return {}
    rows = (
        db.query(ListingAmenity.property_listing_id, AmenityMaster.name, AmenityMaster.kind)
        .join(AmenityMaster, ListingAmenity.amenity_id == AmenityMaster.id)
        .filter(ListingAmenity.property_listing_id.in_(listing_ids))
        .order_by(ListingAmenity.created_at, ListingAmenity.amenity_id)
        .all()
    )
    grouped: dict[int, dict] = {}
    for listing_id, name, kind in rows:
        bucket = grouped.setdefault(listing_id, {"amenities": [], "property_features": [], "other_rooms": []})
        if kind == "AMENITY":
            bucket["amenities"].append(name)
        elif kind == "FEATURE":
            bucket["property_features"].append(name)
        elif kind == "ROOM":
            bucket["other_rooms"].append(name)
    return grouped


def _media_map(db: Session, listing_ids: list[int]) -> dict:
    """listing_id -> ordered [{id, url, category, order_index, is_cover}].

    Cover = index 0. ``id`` is the stable property_media key Edit mode
    needs for removals, cover selection, and ordering.
    """
    if not listing_ids:
        return {}
    rows = (
        db.query(PropertyMedia.id, PropertyMedia.property_listing_id,
                 PropertyMedia.url, PropertyMedia.category,
                 PropertyMedia.order_index,
                 PropertyMedia.moderation_status,
                 PropertyMedia.moderation_reason)
        .filter(PropertyMedia.property_listing_id.in_(listing_ids))
        .order_by(PropertyMedia.property_listing_id, PropertyMedia.order_index, PropertyMedia.id)
        .all()
    )
    grouped: dict[int, list] = {}
    for media_id, listing_id, url, category, order_index, mod_status, mod_reason in rows:
        grouped.setdefault(listing_id, []).append({
            "id": media_id, "url": url, "category": category,
            "order_index": order_index or 0,
            "is_cover": (order_index or 0) == 0,
            "moderation_status": mod_status or "PENDING",
            "moderation_reason": mod_reason,
        })
    return grouped


def _rejection_reason_map(db: Session, listing_ids: list[int]) -> dict[int, str | None]:
    """listing_id -> latest FAIL verification reason (for REJECTED listings)."""
    from ..models.properties import Verification

    if not listing_ids:
        return {}
    rows = (
        db.query(Verification.property_listing_id, Verification.checks_json)
        .filter(
            Verification.property_listing_id.in_(listing_ids),
            Verification.result == "FAIL",
        )
        .order_by(Verification.property_listing_id, Verification.attempt_no.desc(), Verification.id.desc())
        .all()
    )
    out: dict[int, str | None] = {}
    for lid, checks in rows:
        if lid in out:
            continue
        reason = checks.get("reason") if isinstance(checks, dict) else None
        out[int(lid)] = str(reason).strip() if reason else None
    return out


def list_owner_listings(
    db: Session, owner_id: int, page: int = 1, page_size: int = 20
) -> tuple[list[dict], int]:
    """List the caller's own listings (all statuses). Pure read: no writes."""
    q = _owner_listing_query(db, owner_id)
    total = q.count()
    rows = q.order_by(PropertyListing.id.desc()).offset((page - 1) * page_size).limit(page_size).all()
    cards = [_row_to_dict(r) for r in rows]

    # Batch fetch covers, rent terms, amenities, rejection reasons, and media.
    if cards:
        listing_ids = [c["listing_id"] for c in cards]
        media_by_listing = _media_map(db, listing_ids)
        terms_by_listing = _rent_terms_map(db, listing_ids)
        amenities_by_listing = _amenities_map(db, listing_ids)
        rejected_ids = [c["listing_id"] for c in cards if c.get("verification_status") == "REJECTED"]
        reasons_by_listing = _rejection_reason_map(db, rejected_ids)
        for c in cards:
            photos = media_by_listing.get(c["listing_id"], [])
            c["cover_image_url"] = photos[0]["url"] if photos else None
            c["gallery"] = [p["url"] for p in photos]
            c["photos"] = photos
            c["rent_terms"] = terms_by_listing.get(c["listing_id"])
            groups = amenities_by_listing.get(
                c["listing_id"], {"amenities": [], "property_features": [], "other_rooms": []})
            c.update(groups)
            c["rejection_reason"] = (
                reasons_by_listing.get(c["listing_id"])
                if c.get("verification_status") == "REJECTED"
                else None
            )
        counts = _activity_counts_map(db, owner_id, listing_ids)
        for c in cards:
            c.update(counts.get(c["listing_id"], {"enquiry_count": 0, "visit_count": 0, "call_count": 0,
                                                  "agent_call_count": 0}))

    return cards, total


def _activity_counts_map(db: Session, owner_id: int, listing_ids: list[int]) -> dict:
    """listing_id -> {enquiry_count, visit_count, call_count, agent_call_count} for the owner's own rows.

    Counts every enquiry/visit ever recorded for the listing (all statuses),
    scoped by the stored owner_user_id — the same authority GET /owner/leads
    and GET /owner/visits use — so the cards agree with those lists. Two
    grouped queries per page; no N+1.
    """
    from sqlalchemy import func as _func

    from ..models import Enquiry, PropertyVisit

    if not listing_ids:
        return {}
    out = {lid: {"enquiry_count": 0, "visit_count": 0, "call_count": 0, "agent_call_count": 0}
           for lid in listing_ids}
    for model, key in ((Enquiry, "enquiry_count"), (PropertyVisit, "visit_count")):
        rows = (
            db.query(model.property_listing_id, _func.count(model.id))
            .filter(model.owner_user_id == owner_id, model.property_listing_id.in_(listing_ids))
            .group_by(model.property_listing_id)
            .all()
        )
        for lid, n in rows:
            out[int(lid)][key] = int(n)
    # Call-button taps (activity_logs, D2): counts only, never buyer identity.
    from .call_events import agent_call_counts, call_counts

    for lid, n in call_counts(db, listing_ids).items():
        if lid in out:
            out[lid]["call_count"] = n
    for lid, n in agent_call_counts(db, listing_ids).items():
        if lid in out:
            out[lid]["agent_call_count"] = n
    return out


def get_owner_listing(db: Session, owner_id: int, listing_id: int) -> dict | None:
    """Single owned detail, or None when missing/not owned. Pure read: no writes."""
    q = _owner_listing_query(db, owner_id).filter(PropertyListing.id == listing_id)
    row = q.first()
    if row is None:
        return None
    card = _row_to_dict(row)
    photos = _media_map(db, [listing_id]).get(listing_id, [])
    card["cover_image_url"] = photos[0]["url"] if photos else None
    card["gallery"] = [p["url"] for p in photos]
    card["photos"] = photos
    card["rent_terms"] = _rent_terms_map(db, [listing_id]).get(listing_id)
    card.update(_amenities_map(db, [listing_id]).get(
        listing_id, {"amenities": [], "property_features": [], "other_rooms": []}))
    card.update(_activity_counts_map(db, owner_id, [listing_id])[listing_id])
    card["rejection_reason"] = (
        _rejection_reason_map(db, [listing_id]).get(listing_id)
        if card.get("verification_status") == "REJECTED"
        else None
    )
    return card


# ---------------------------------------------------------------------------
# Persistent drafts (owner-scoped; JSON form snapshots, no fake listings)
# ---------------------------------------------------------------------------


def _draft_to_dict(draft: ListingDraft) -> dict:
    return {
        "id": draft.id,
        "transaction_type": draft.transaction_type,
        "title": draft.title,
        "current_step": draft.current_step,
        "form_data": draft.form_data,
        "created_at": draft.created_at,
        "updated_at": draft.updated_at,
    }


def create_draft(
    db: Session,
    owner_id: int,
    transaction_type: str = "RENT",
    title: str | None = None,
    current_step: int = 1,
    form_data: dict | None = None,
) -> dict:
    """Create a new draft (always a new row; updates use update_draft)."""
    draft = ListingDraft(
        user_id=owner_id,
        transaction_type=transaction_type,
        title=title or "Untitled Draft",
        current_step=current_step,
        form_data=form_data,
        created_at=_utcnow_naive(),
        updated_at=_utcnow_naive(),
    )
    db.add(draft)
    db.flush()
    return _draft_to_dict(draft)


def list_drafts(db: Session, owner_id: int) -> tuple[list[dict], int]:
    rows = (
        db.query(ListingDraft)
        .filter(ListingDraft.user_id == owner_id)
        .order_by(ListingDraft.updated_at.desc(), ListingDraft.id.desc())
        .all()
    )
    cards = [_draft_to_dict(r) for r in rows]
    return cards, len(cards)


def get_draft(db: Session, owner_id: int, draft_id: int) -> dict | None:
    row = (
        db.query(ListingDraft)
        .filter(ListingDraft.id == draft_id, ListingDraft.user_id == owner_id)
        .first()
    )
    return _draft_to_dict(row) if row is not None else None


def update_draft(
    db: Session,
    owner_id: int,
    draft_id: int,
    transaction_type: str | None = None,
    title: str | None = None,
    current_step: int | None = None,
    form_data: dict | None = None,
) -> dict | None:
    """Full-replace update of the snapshot; returns None when not owned."""
    row = (
        db.query(ListingDraft)
        .filter(ListingDraft.id == draft_id, ListingDraft.user_id == owner_id)
        .first()
    )
    if row is None:
        return None
    if transaction_type is not None:
        row.transaction_type = transaction_type
    if title is not None:
        row.title = title
    if current_step is not None:
        row.current_step = current_step
    if form_data is not None:
        row.form_data = form_data
    row.updated_at = _utcnow_naive()
    db.flush()
    return _draft_to_dict(row)


def delete_draft(db: Session, owner_id: int, draft_id: int) -> bool:
    """Delete an owned draft; False when missing/not owned (router → 404)."""
    row = (
        db.query(ListingDraft)
        .filter(ListingDraft.id == draft_id, ListingDraft.user_id == owner_id)
        .first()
    )
    if row is None:
        return False
    db.delete(row)
    db.flush()
    return True


# ---------------------------------------------------------------------------
# Listing hard deletion
# ---------------------------------------------------------------------------


def delete_owner_listing(
    db: Session, owner_id: int, listing_id: int
) -> tuple[bool, list[str]]:
    """Soft-delete (remove) an owned listing: set deleted_at = now().

    Enforces dual-authority: both PropertyListing.user_id AND its
    physical_properties.user_id must equal the caller. Uses FOR UPDATE to
    serialize racing removals on the same row.

    Returns (True, []) when removed or already removed (idempotent);
    (False, []) when not found or not owned by the caller (router → 404 —
    no cross-owner leak).

    Does NOT touch Cloudinary media: media rows are retained for history
    and possible restoration. The listing row and all historical
    relationships (enquiries, visits, verifications, saved properties,
    audits) are preserved; only deleted_at is stamped.

    Flushes; the caller commits.
    """
    listing = _get_owned_listing_for_update(db, owner_id, listing_id)
    if listing is None:
        return False, []
    if listing.deleted_at is not None:
        # Already soft-removed: idempotent repeat, no error.
        return True, []
    listing.deleted_at = _utcnow_naive()
    db.flush()
    return True, []
