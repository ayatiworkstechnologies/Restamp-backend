"""RESTAMP Buyer V1 — public listing read queries (Phases 6B-1/6B-2/6B-3).

Visibility (VERIFIED + AVAILABLE) is enforced inside every builder here, never by callers.
Reads use explicit column lists only (no SELECT *); cover media is fetched in ONE batched
query (no N+1); private data (phones, identities, payments, audits) is never selected —
detail responses carry only a phone-sanitized owner display name (or null).
"""
from __future__ import annotations

import math
import re

from sqlalchemy import asc, desc, exists, func, or_
from sqlalchemy.orm import Session

from ..models import (
    AgentLocationGroup,
    AmenityMaster,
    City,
    District,
    DistrictMaster,
    Locality,
    LocalityAlias,
    PhysicalProperty,
    Postcode,
    PropertyListing,
    PropertyMedia,
    State,
    Taluk,
    Village,
)
from .search_query import (
    STANDARD_PROPERTY_TYPES,
    apply_parsed_text_query,
    apply_property_type_condition,
    canonical_property_type_label,
    escape_like_term,
    expand_location_synonyms,
    parse_search_query,
    relevance_score_expr,
)

MAX_PAGE_SIZE = 100
DEFAULT_RECOMMENDATION_RADII_KM: tuple[float, ...] = (5.0, 10.0, 25.0, 50.0, 100.0, 250.0)


def _haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Great-circle distance between two WGS84 coordinates in kilometres."""
    r = 6371.0
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2.0 * r * math.asin(min(1.0, math.sqrt(a)))


def format_price(price_paise: int, period: str) -> str:
    """Deterministic INR display: paise -> Cr/L/count + /mo for MONTHLY."""
    rupees = price_paise // 100
    if rupees >= 10_000_000:
        main = f"₹{rupees / 10_000_000:.2f} Cr"
    elif rupees >= 100_000:
        main = f"₹{rupees / 100_000:.2f} L"
    else:
        main = f"₹{rupees:,}"
    return f"{main}/mo" if period == "MONTHLY" else main


def _effective_locality_expr():
    return func.coalesce(
        func.nullif(func.trim(PhysicalProperty.locality_text), ""),
        Locality.name,
    )


def _location_joins(q):
    return (
        q.join(PhysicalProperty, PropertyListing.physical_property_id == PhysicalProperty.id)
        .join(Postcode, PhysicalProperty.postcode_id == Postcode.id)
        .join(Locality, Postcode.locality_id == Locality.id)
        .join(Village, Locality.village_id == Village.id)
        .join(Taluk, Village.taluk_id == Taluk.id)
        .join(District, Taluk.district_id == District.id)
        .join(City, District.city_id == City.id)
        .outerjoin(State, City.state_id == State.id)
    )


def _visible(q):
    return q.filter(
        PropertyListing.verification_status == "VERIFIED",
        PropertyListing.listing_status == "AVAILABLE",
        PropertyListing.deleted_at.is_(None),
    )


def apply_listing_filters(
    q,
    deal: str | None = None,
    property_type: str | None = None,
    state: str | None = None,
    district: str | None = None,
    locality: str | None = None,
    city: str | None = None,
    pincode: str | None = None,
    state_id: int | None = None,
    district_id: int | None = None,
    city_id: int | None = None,
    locality_id: int | None = None,
    bedrooms: int | None = None,
    bedrooms_min: int | None = None,
    min_price_paise: int | None = None,
    max_price_paise: int | None = None,
    query: str | None = None,
    construction_status: str | None = None,
    furnishing: str | None = None,
):
    effective_loc = _effective_locality_expr()
    if deal is not None:
        q = q.filter(PropertyListing.transaction_type == deal)
    if property_type is not None:
        q = apply_property_type_condition(q, property_type)
    if construction_status is not None:
        q = q.filter(PropertyListing.construction_status == construction_status)
    if furnishing is not None:
        q = q.filter(PhysicalProperty.furnishing == furnishing)
    if state_id is not None:
        q = q.filter(State.id == state_id)
    elif state is not None and state.strip():
        st = state.strip()
        st_conds = []
        for syn in expand_location_synonyms(st):
            like_state = f"%{escape_like_term(syn)}%"
            st_conds.append(State.name.ilike(like_state, escape="\\"))
            st_conds.append(func.lower(State.code) == syn.lower())
        if st.upper() in {"TS", "TG"}:
            st_conds.append(func.upper(State.code).in_(("TS", "TG")))
        q = q.filter(or_(*st_conds))
    if district_id is not None:
        q = q.filter(District.id == district_id)
    elif district is not None and district.strip():
        dist_conds = [
            District.name.ilike(f"%{escape_like_term(syn)}%", escape="\\")
            for syn in expand_location_synonyms(district.strip())
        ]
        q = q.filter(or_(*dist_conds))
    if locality_id is not None:
        q = q.filter(Locality.id == locality_id)
    elif locality is not None and locality.strip():
        loc_raw = locality.strip()
        loc_conds = []
        for syn in expand_location_synonyms(loc_raw):
            like_loc = f"%{escape_like_term(syn)}%"
            alias_key = re.sub(r"[^a-z0-9]", "", syn.lower())
            loc_conds.extend([
                effective_loc.ilike(like_loc, escape="\\"),
                Locality.name.ilike(like_loc, escape="\\"),
                PhysicalProperty.sub_locality.ilike(like_loc, escape="\\"),
                Village.name.ilike(like_loc, escape="\\"),
                Taluk.name.ilike(like_loc, escape="\\"),
            ])
            if alias_key:
                loc_conds.append(
                    exists().where(
                        LocalityAlias.locality_id == Locality.id,
                        LocalityAlias.alias_key == alias_key,
                    )
                )
        q = q.filter(or_(*loc_conds))
    if city_id is not None:
        q = q.filter(City.id == city_id)
    elif city is not None and city.strip():
        city_conds = [
            City.name.ilike(f"%{escape_like_term(syn)}%", escape="\\")
            for syn in expand_location_synonyms(city.strip())
        ]
        q = q.filter(or_(*city_conds))
    if pincode is not None and pincode.strip():
        q = q.filter(Postcode.pincode == pincode.strip())
    if bedrooms is not None:
        q = q.filter(PhysicalProperty.bedrooms == bedrooms)
    if bedrooms_min is not None:
        q = q.filter(PhysicalProperty.bedrooms >= bedrooms_min)
    if min_price_paise is not None:
        q = q.filter(PropertyListing.price_paise >= min_price_paise)
    if max_price_paise is not None:
        q = q.filter(PropertyListing.price_paise <= max_price_paise)
    if query is not None:
        q, _ = apply_parsed_text_query(
            q,
            query,
            effective_loc,
            has_explicit_property_type=property_type is not None,
            has_explicit_bedrooms=bedrooms is not None or bedrooms_min is not None,
            has_explicit_furnishing=furnishing is not None,
            has_explicit_construction_status=construction_status is not None,
        )
    return q


def _card_row(row) -> dict:
    (
        listing,
        address_line,
        area_value,
        area_unit,
        bedrooms,
        bathrooms,
        locality,
        city,
        pincode,
        locality_text,
        sub_locality,
        district,
        state,
        state_code,
    ) = row
    effective_locality = (locality_text or "").strip() or (locality or "")
    place_parts = [p for p in (effective_locality, city, state) if p]
    loc_label = f"{', '.join(place_parts)} {pincode}".strip() if pincode else ", ".join(place_parts)
    return {
        "listing_id": listing.id,
        "title": listing.title,
        "price_paise": listing.price_paise,
        "price_period": listing.price_period,
        "price_display": format_price(listing.price_paise, listing.price_period),
        "transaction_type": listing.transaction_type,
        "property_type": listing.property_type,
        "property_subtype": listing.property_subtype,
        "property_type_label": canonical_property_type_label(listing.property_type, listing.property_subtype),
        "posted_as": (listing.posted_as or "OWNER"),
        "construction_status": listing.construction_status,
        "description": listing.description,
        "area_value": area_value,
        "area_unit": area_unit,
        "bedrooms": bedrooms,
        "bathrooms": bathrooms,
        "address_line": address_line,
        "locality": effective_locality,
        "sub_locality": (sub_locality or "").strip() or None,
        "city": city,
        "district": (district or "").strip() or None,
        "state": (state or "").strip() or None,
        "state_code": (state_code or "").strip() or None,
        "pincode": pincode,
        "location_label": loc_label,
        "cover_image_url": None,  # filled by attach_covers()
        "photo_count": 0,         # filled by attach_covers() / attach_media_metadata()
    }


_CARD_COLUMNS = (
    PropertyListing,
    PhysicalProperty.address_line,
    PhysicalProperty.area_value,
    PhysicalProperty.area_unit,
    PhysicalProperty.bedrooms,
    PhysicalProperty.bathrooms,
    Locality.name,
    City.name,
    Postcode.pincode,
    PhysicalProperty.locality_text,
    PhysicalProperty.sub_locality,
    District.name,
    State.name,
    State.code,
)


def fetch_cover_map(db: Session, listing_ids: list[int]) -> dict[int, str]:
    """One batched query: first valid media (order_index, id) per listing."""
    if not listing_ids:
        return {}
    rows = (
        db.query(PropertyMedia.property_listing_id, PropertyMedia.url)
        .filter(
            PropertyMedia.property_listing_id.in_(listing_ids),
            PropertyMedia.moderation_status == "APPROVED",
        )
        .order_by(PropertyMedia.order_index, PropertyMedia.id)
        .all()
    )
    covers: dict[int, str] = {}
    for listing_id, url in rows:
        clean = str(url or "").strip()
        if not clean:
            continue
        covers.setdefault(listing_id, clean)
    return covers


def fetch_photo_count_map(db: Session, listing_ids: list[int]) -> dict[int, int]:
    """One batched query: exact valid photo count per listing."""
    if not listing_ids:
        return {}
    rows = (
        db.query(PropertyMedia.property_listing_id, PropertyMedia.url)
        .filter(
            PropertyMedia.property_listing_id.in_(listing_ids),
            PropertyMedia.moderation_status == "APPROVED",
        )
        .all()
    )
    counts: dict[int, int] = {}
    for listing_id, url in rows:
        if not str(url or "").strip():
            continue
        counts[listing_id] = counts.get(listing_id, 0) + 1
    return counts


def attach_covers(
    cards: list[dict],
    covers: dict[int, str],
    photo_counts: dict[int, int] | None = None,
) -> list[dict]:
    for card in cards:
        lid = card["listing_id"]
        card["cover_image_url"] = covers.get(lid)
        if photo_counts is not None:
            card["photo_count"] = int(photo_counts.get(lid, 0))
    return cards


def attach_media_metadata(db: Session, cards: list[dict]) -> list[dict]:
    """Attach cover_image_url and photo_count to each listing card."""
    if not cards:
        return cards
    ids = [c["listing_id"] for c in cards]
    return attach_covers(cards, fetch_cover_map(db, ids), fetch_photo_count_map(db, ids))


def attach_own_listing_flags(
    db: Session, cards: list[dict], *, viewer_user_id: int | None
) -> list[dict]:
    """Annotate listing cards with ``own_listing`` from authoritative DB owner IDs.

    Never exposes raw owner user IDs; guests and missing/diverged rows get ``False``.
    Does not alter visibility or ranking.
    """
    if not cards or viewer_user_id is None:
        return cards
    ids = [int(c["listing_id"]) for c in cards]
    own_ids = {
        int(lid)
        for (lid,) in db.query(PropertyListing.id)
        .join(PhysicalProperty, PhysicalProperty.id == PropertyListing.physical_property_id)
        .filter(
            PropertyListing.id.in_(ids),
            PropertyListing.user_id == viewer_user_id,
            PhysicalProperty.user_id == viewer_user_id,
        )
        .all()
    }
    for card in cards:
        card["own_listing"] = int(card["listing_id"]) in own_ids
    return cards


def attach_own_listing_flag_to_detail(
    db: Session, detail: dict, listing_id: int, *, viewer_user_id: int | None
) -> dict:
    """Annotate a listing detail dict with ``own_listing`` from authoritative DB owner IDs."""
    if viewer_user_id is None:
        detail["own_listing"] = False
        return detail
    row = (
        db.query(PropertyListing.user_id, PhysicalProperty.user_id)
        .join(PhysicalProperty, PhysicalProperty.id == PropertyListing.physical_property_id)
        .filter(PropertyListing.id == listing_id)
        .first()
    )
    detail["own_listing"] = bool(
        row is not None
        and int(row[0]) == int(viewer_user_id)
        and int(row[1]) == int(viewer_user_id)
    )
    return detail


def attach_dealer_contact_access(
    db: Session, cards: list[dict], *, broker_id: int | None
) -> list[dict]:
    """Annotate cards with dealer PIN-group contact access without restricting visibility."""
    if not cards or broker_id is None:
        return cards
    from . import brokers as broker_svc

    allowed = set(broker_svc.area_postcode_ids(db, broker_id))
    ids = [c["listing_id"] for c in cards]
    postcode_by_listing = {
        int(lid): int(pid)
        for lid, pid in db.query(PropertyListing.id, PhysicalProperty.postcode_id)
        .join(PhysicalProperty, PhysicalProperty.id == PropertyListing.physical_property_id)
        .filter(PropertyListing.id.in_(ids))
        .all()
    }
    for card in cards:
        pid = postcode_by_listing.get(int(card["listing_id"]))
        accessible = pid is not None and pid in allowed
        card["contact_accessible"] = accessible
        card["contact_access_reason"] = None if accessible else "AREA_NOT_PURCHASED"
    return cards


def attach_dealer_contact_access_to_detail(
    db: Session, detail: dict, listing_id: int, *, broker_id: int | None
) -> dict:
    """Annotate listing detail with dealer PIN-group contact access."""
    if broker_id is None:
        return detail
    from . import brokers as broker_svc

    allowed = set(broker_svc.area_postcode_ids(db, broker_id))
    row = (
        db.query(PhysicalProperty.postcode_id)
        .join(PropertyListing, PropertyListing.physical_property_id == PhysicalProperty.id)
        .filter(PropertyListing.id == listing_id)
        .first()
    )
    accessible = row is not None and int(row[0]) in allowed
    detail["contact_accessible"] = accessible
    detail["contact_access_reason"] = None if accessible else "AREA_NOT_PURCHASED"
    return detail


def apply_sort(q, sort: str, parsed_query=None):
    if sort == "price_asc":
        return q.order_by(asc(PropertyListing.price_paise), desc(PropertyListing.id))
    if sort == "price_desc":
        return q.order_by(desc(PropertyListing.price_paise), desc(PropertyListing.id))
    if sort == "area_asc":
        return q.order_by(asc(PhysicalProperty.area_value), desc(PropertyListing.id))
    if sort == "area_desc":
        return q.order_by(desc(PhysicalProperty.area_value), desc(PropertyListing.id))
    if parsed_query is not None and parsed_query.raw:
        score = relevance_score_expr(parsed_query, _effective_locality_expr())
        if score is not None:
            return q.order_by(desc(score), desc(PropertyListing.id))
    return q.order_by(desc(PropertyListing.id))  # relevance: newest first, deterministic


def search_listings(
    db: Session, page: int, page_size: int, postcode_ids: list[int] | None = None, **filters
) -> tuple[list[dict], int]:
    """Paged cards + total. Returns (cards_without_covers, total).

    ``postcode_ids`` (None = no restriction, the buyer search) limits results
    to listings in those postcodes, e.g. a broker's covered locations. An
    empty list means "covers nothing" and returns no rows without querying,
    never "unrestricted". Buyer visibility (_visible) applies either way.
    """
    if postcode_ids is not None and not postcode_ids:
        return [], 0
    sort = filters.pop("sort", "relevance")
    parsed_query = parse_search_query(filters.get("query"))
    base = _visible(_location_joins(db.query(*_CARD_COLUMNS)))
    if postcode_ids is not None:
        base = base.filter(PhysicalProperty.postcode_id.in_(postcode_ids))
    base = apply_listing_filters(base, **filters)
    total = base.with_entities(func.count(func.distinct(PropertyListing.id))).scalar() or 0
    rows = (
        apply_sort(base, sort, parsed_query=parsed_query)
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    return [_card_row(r) for r in rows], total


def search_nearby_recommendations(
    db: Session,
    *,
    near_lat: float,
    near_lng: float,
    page: int = 1,
    page_size: int = 20,
    radius_km: float | None = None,
    expand_radius: bool = False,
    min_results: int | None = None,
    postcode_ids: list[int] | None = None,
    **filters,
) -> tuple[list[dict], int]:
    """Location-prioritised recommendations using existing visibility rules.

    - Strictly enforces ``_visible`` (VERIFIED + AVAILABLE + not deleted).
    - Reads ``PhysicalProperty.latitude/longitude`` internally for ranking ONLY
      and never attaches exact coordinates to the returned cards.
    - When ``expand_radius`` is True (or ``radius_km`` is None), progressively
      expands across 5 -> 10 -> 25 -> 50 -> 100 -> 250 km, deduplicating by
      ``listing_id``, closest first, and falls back to general eligible India
      listings if fewer than ``min_results`` match within all radii.
    - Does not persist user coordinates anywhere.
    """
    if postcode_ids is not None and not postcode_ids:
        return [], 0
    filters.pop("sort", None)
    target_count = max(1, min(MAX_PAGE_SIZE, int(min_results or page_size or 12)))

    base = _visible(_location_joins(db.query(*_CARD_COLUMNS, PhysicalProperty.latitude, PhysicalProperty.longitude)))
    if postcode_ids is not None:
        base = base.filter(PhysicalProperty.postcode_id.in_(postcode_ids))
    base = apply_listing_filters(base, **filters)
    rows = base.order_by(desc(PropertyListing.id)).all()

    with_distance: list[tuple[float, int, dict]] = []
    without_coords: list[tuple[int, dict]] = []
    for full_row in rows:
        card_vals = full_row[:-2]
        prop_lat, prop_lng = full_row[-2], full_row[-1]
        card = _card_row(card_vals)
        if prop_lat is not None and prop_lng is not None:
            try:
                dist = _haversine_km(float(near_lat), float(near_lng), float(prop_lat), float(prop_lng))
                card["distance_km"] = round(dist, 1)
                with_distance.append((dist, int(card["listing_id"]), card))
                continue
            except (TypeError, ValueError):
                pass
        card["distance_km"] = None
        without_coords.append((int(card["listing_id"]), card))

    # Closest first; tie-break deterministically by newest listing id.
    with_distance.sort(key=lambda item: (item[0], -item[1]))

    if radius_km is not None and not expand_radius:
        matched = [card for dist, _lid, card in with_distance if dist <= float(radius_km)]
        total = len(matched)
        start = (page - 1) * page_size
        return matched[start : start + page_size], total

    # Progressive radius expansion: 5 -> 10 -> 25 -> 50 -> 100 -> 250 km.
    radii = (
        tuple(sorted({float(radius_km), *DEFAULT_RECOMMENDATION_RADII_KM}))
        if radius_km is not None
        else DEFAULT_RECOMMENDATION_RADII_KM
    )
    selected: list[dict] = []
    seen_ids: set[int] = set()
    for r in radii:
        for dist, lid, card in with_distance:
            if lid in seen_ids or dist > r:
                continue
            seen_ids.add(lid)
            selected.append(card)
        if len(selected) >= target_count:
            break

    # Append remaining distance-ordered properties (beyond max radius), then
    # general India listings without coordinates so recommendations stay populated.
    if len(selected) < target_count or page > 1:
        for _dist, lid, card in with_distance:
            if lid not in seen_ids:
                seen_ids.add(lid)
                selected.append(card)
        for lid, card in without_coords:
            if lid not in seen_ids:
                seen_ids.add(lid)
                selected.append(card)

    total = len(selected)
    start = (page - 1) * page_size
    return selected[start : start + page_size], total


def search_suggestions(
    db: Session,
    query: str,
    *,
    deal: str | None = None,
    state: str | None = None,
    district: str | None = None,
    limit: int = 10,
) -> list[dict]:
    """Live pan-India autocomplete combining property types, BHK, amenities, locations, and matching listings."""
    cleaned = " ".join(str(query or "").split()).strip()
    if not cleaned:
        return []
    low = cleaned.lower()
    suggestions: list[dict] = []
    seen_keys: set[tuple[str, str]] = set()

    def _push(item: dict) -> None:
        if len(suggestions) >= limit:
            return
        k = (item["kind"], item["label"].lower())
        if k in seen_keys:
            return
        seen_keys.add(k)
        suggestions.append(item)

    # 1. Property type suggestions (including synonyms like Flat -> Apartment, Villa -> Home / Villa).
    type_aliases: list[tuple[str, str, str, tuple[str, ...]]] = [
        ("Apartment", "APARTMENT", "Property Type", ("apartment", "flat", "penthouse")),
        ("Home / Villa", "HOME_VILLA", "Property Type (Home & Villa)", ("home", "villa", "house", "independent house")),
        ("Builder Floor", "BUILDER_FLOOR", "Property Type", ("builder floor", "builder")),
        ("Plot", "PLOT", "Property Type", ("plot", "residential plot")),
        ("Land", "AGRICULTURAL_LAND", "Property Type", ("land", "agricultural land", "farmland")),
        ("Studio Apartment", "STUDIO_APARTMENT", "Property Type", ("studio", "studio apartment")),
        ("Commercial", "COMMERCIAL", "Property Type", ("commercial", "office", "shop", "showroom", "warehouse")),
    ]
    for label, code, subtitle, keys in type_aliases:
        if any(low in kw or kw.startswith(low) for kw in keys):
            _push({
                "kind": "PROPERTY_TYPE",
                "label": label,
                "subtitle": subtitle,
                "query": label,
                "property_type": code,
            })

    # 2. BHK / configuration suggestions.
    m_bhk = re.match(r"^([1-9])\s*(?:b|bh|bhk)?$", low)
    if m_bhk:
        n = int(m_bhk.group(1))
        _push({
            "kind": "BHK",
            "label": f"{n} BHK Properties",
            "subtitle": "BHK Configuration",
            "query": f"{n} BHK",
            "bedrooms": n,
        })
        _push({
            "kind": "BHK",
            "label": f"{n} BHK Apartment",
            "subtitle": "Configuration & Type",
            "query": f"{n} BHK Apartment",
            "property_type": "APARTMENT",
            "bedrooms": n,
        })
        _push({
            "kind": "BHK",
            "label": f"{n} BHK Home / Villa",
            "subtitle": "Configuration & Type",
            "query": f"{n} BHK Villa",
            "property_type": "HOME_VILLA",
            "bedrooms": n,
        })

    # 3. Amenity suggestions from AmenityMaster (plus standard amenities).
    esc = escape_like_term(low)
    amenity_rows = (
        db.query(AmenityMaster.name)
        .filter(func.lower(AmenityMaster.name).like(f"%{esc}%", escape="\\"))
        .order_by(AmenityMaster.name)
        .limit(3)
        .all()
    )
    for (am_name,) in amenity_rows:
        _push({
            "kind": "AMENITY",
            "label": am_name,
            "subtitle": "Feature / Amenity",
            "query": am_name,
        })
    if "swimming" in low or "pool" in low:
        _push({
            "kind": "AMENITY",
            "label": "Swimming Pool",
            "subtitle": "Feature / Amenity",
            "query": "Swimming Pool",
        })

    # 4. Pan-India locations: States, Districts, Cities & Localities from live listings + location masters.
    state_rows = (
        db.query(State.name)
        .filter(
            or_(
                func.lower(State.name).like(f"%{esc}%", escape="\\"),
                func.lower(State.code) == low,
            )
        )
        .order_by(State.name)
        .limit(3)
        .all()
    )
    for (st_name,) in state_rows:
        _push({
            "kind": "LOCATION",
            "label": st_name,
            "subtitle": "State / UT",
            "query": st_name,
            "state": st_name,
        })

    syns = expand_location_synonyms(cleaned)
    dist_syn_conds = [
        func.lower(DistrictMaster.name).like(f"%{escape_like_term(s.lower())}%", escape="\\")
        for s in syns
    ]
    dist_q = (
        db.query(DistrictMaster.name, State.name)
        .join(State, DistrictMaster.state_id == State.id)
        .filter(DistrictMaster.is_active.is_(True), or_(*dist_syn_conds))
    )
    if state and state.strip():
        dist_q = dist_q.filter(func.lower(State.name) == state.strip().lower())
    for dist_name, st_name in dist_q.order_by(DistrictMaster.name).limit(4).all():
        _push({
            "kind": "LOCATION",
            "label": f"{dist_name}, {st_name}",
            "subtitle": "District",
            "query": dist_name,
            "state": st_name,
            "district": dist_name,
        })

    # Master PIN/locality groups so suburbs (e.g. Tambaram, Medavakkam, Whitefield)
    # and PIN codes appear even when there are zero live listings yet.
    alg_syn_conds = [
        or_(
            func.lower(AgentLocationGroup.primary_name).like(f"%{escape_like_term(s.lower())}%", escape="\\"),
            AgentLocationGroup.pincode.like(f"{escape_like_term(s)}%", escape="\\"),
        )
        for s in syns
    ]
    alg_q = db.query(AgentLocationGroup).filter(
        AgentLocationGroup.is_active.is_(True),
        or_(*alg_syn_conds),
    )
    if state and state.strip():
        alg_q = alg_q.filter(func.lower(AgentLocationGroup.state) == state.strip().lower())
    if district and district.strip():
        alg_q = alg_q.filter(func.lower(AgentLocationGroup.district) == district.strip().lower())
    for grp in alg_q.order_by(AgentLocationGroup.primary_name.asc()).limit(4).all():
        loc_label = ", ".join(p for p in (grp.primary_name, grp.district, grp.state) if p)
        _push({
            "kind": "LOCATION",
            "label": loc_label or grp.pincode,
            "subtitle": f"Location · {grp.pincode}" if grp.pincode else "Location",
            "query": grp.primary_name or grp.pincode,
            "state": grp.state,
            "district": grp.district,
            "city": grp.city,
            "locality": grp.primary_name,
            "pincode": grp.pincode,
        })

    effective_loc = _effective_locality_expr()
    loc_conds = []
    for s in syns:
        se = escape_like_term(s)
        loc_conds.extend([
            effective_loc.ilike(f"%{se}%", escape="\\"),
            Locality.name.ilike(f"%{se}%", escape="\\"),
            PhysicalProperty.sub_locality.ilike(f"%{se}%", escape="\\"),
            City.name.ilike(f"%{se}%", escape="\\"),
            District.name.ilike(f"%{se}%", escape="\\"),
            Postcode.pincode.like(f"{se}%", escape="\\"),
        ])
    loc_q = (
        _visible(_location_joins(
            db.query(
                effective_loc.label("locality"),
                City.name.label("city"),
                District.name.label("district"),
                State.name.label("state"),
                Postcode.pincode.label("pincode"),
            ).select_from(PropertyListing)
        ))
        .filter(or_(*loc_conds))
    )
    if state and state.strip():
        loc_q = loc_q.filter(func.lower(State.name) == state.strip().lower())
    if district and district.strip():
        loc_q = loc_q.filter(func.lower(District.name) == district.strip().lower())
    for row in loc_q.distinct().limit(4).all():
        loc_label = ", ".join(p for p in (row.locality, row.city, row.state) if p)
        _push({
            "kind": "LOCATION",
            "label": loc_label or row.pincode,
            "subtitle": f"Location · {row.pincode}" if row.pincode else "Location",
            "query": row.locality or row.city or row.pincode,
            "state": row.state,
            "district": row.district,
            "city": row.city,
            "locality": row.locality,
            "pincode": row.pincode,
        })

    # 5. Top matching verified listings across India.
    remaining = max(0, limit - len(suggestions))
    listing_limit = max(3, remaining)
    cards, _ = search_listings(
        db,
        page=1,
        page_size=listing_limit,
        deal=deal,
        state=state,
        district=district,
        query=cleaned,
        sort="relevance",
    )
    cards = attach_media_metadata(db, cards)
    for c in cards:
        if len(suggestions) >= limit:
            break
        _push({
            "kind": "LISTING",
            "label": c["title"],
            "subtitle": f"{c['price_display']} · {c['location_label']}",
            "query": c["title"],
            "property_type": c["property_type"],
            "state": c.get("state"),
            "district": c.get("district"),
            "city": c.get("city"),
            "locality": c.get("locality"),
            "pincode": c.get("pincode"),
            "listing_id": c["listing_id"],
            "price_display": c["price_display"],
            "cover_image_url": c.get("cover_image_url"),
        })

    return suggestions[:limit]


def _safe_owner_name(db: Session, user_id: int) -> str | None:
    """Public-safe owner display name, or None when there is no safe name.

    The name source is users.display_name (set at OTP registration to the
    phone number, later replaceable via PATCH /users/me). A display name is
    safe only when it is neither phone-shaped nor equal to one of the
    owner's own phone identities — otherwise returning it would leak the
    phone number through a public response. No other user columns are read.
    """
    from ..models import AuthIdentity, User

    user = db.get(User, user_id)
    if user is None:
        return None
    phone_ids = {
        r[0]
        for r in db.query(AuthIdentity.provider_identifier)
        .filter(AuthIdentity.user_id == user_id, AuthIdentity.provider == "phone")
        .all()
    }
    return safe_display_name(user.display_name, phone_ids)


def safe_display_name(display_name: str | None, phone_identifiers: set[str]) -> str | None:
    """The phone-leak rule behind _safe_owner_name, without the DB reads.

    Returns the stripped name, or None when it is empty, phone-shaped,
    contains a phone-length digit run, or equals one of the user's phone
    identities. Shared so batch readers (owner leads) apply the exact same
    rule without a per-row query.
    """
    name = (display_name or "").strip()
    if not name:
        return None
    digits = re.sub(r"[\s\-()]", "", name)
    if re.fullmatch(r"\+?[0-9]{6,15}", digits):
        return None
    # Reject phone numbers hidden inside a longer display name, not just
    # names that consist entirely of a number.
    if re.search(r"(?:\d[\s\-().]*){6,}", name):
        return None
    if name in phone_identifiers:
        return None
    return name


def get_listing_detail(db: Session, listing_id: int) -> dict | None:
    """Full public detail + ordered gallery, or None when not publicly visible."""
    row = (
        _visible(_location_joins(db.query(*_CARD_COLUMNS)))
        .filter(PropertyListing.id == listing_id)
        .first()
    )
    if row is None:
        return None
    (listing, *_rest) = row
    media_rows = (
        db.query(PropertyMedia.id, PropertyMedia.url, PropertyMedia.category, PropertyMedia.order_index)
        .filter(
            PropertyMedia.property_listing_id == listing_id,
            PropertyMedia.moderation_status == "APPROVED",
        )
        .order_by(PropertyMedia.order_index, PropertyMedia.id)
        .all()
    )
    gallery = []
    photos = []
    for media_id, raw_url, category, _order_index in media_rows:
        clean_url = str(raw_url or "").strip()
        if not clean_url:
            continue
        idx = len(gallery)
        gallery.append(clean_url)
        photos.append(
            {
                "id": media_id,
                "url": clean_url,
                "category": category,
                "order_index": idx,
                "is_cover": idx == 0,
            }
        )
    card = _card_row(row)
    card["gallery"] = gallery
    card["photos"] = photos
    card["photo_count"] = len(gallery)
    card["verification_status"] = listing.verification_status
    card["listing_status"] = listing.listing_status
    # Owner-declared RERA registration (format-checked only). RERA numbers
    # are meant to be shown on property advertisements, so they are public
    # detail information like the price; never presented as "verified".
    card["has_rera"] = (
        True if listing.rera_status == "YES" else False if listing.rera_status == "NO" else None
    )
    card["rera_number"] = listing.rera_number if listing.rera_status == "YES" else None
    # Both ownership records must agree before exposing a public name. A
    # mismatch means we cannot establish who the seller is.
    phys = (
        db.query(
            PhysicalProperty.user_id,
            PhysicalProperty.furnishing,
            PhysicalProperty.facing,
            PhysicalProperty.floor_on,
            PhysicalProperty.total_floors,
        )
        .filter(PhysicalProperty.id == listing.physical_property_id)
        .first()
    )
    physical_owner_id = phys.user_id if phys else None
    card["furnishing"] = phys.furnishing if phys else None
    card["facing"] = phys.facing if phys else None
    card["floor_on"] = phys.floor_on if phys else None
    card["total_floors"] = phys.total_floors if phys else None
    card["owner_name"] = (
        _safe_owner_name(db, listing.user_id)
        if physical_owner_id == listing.user_id
        else None
    )
    return card


# Exact-location fields of a listing detail. get_listing_detail never fills
# them (it is shared by guest and authenticated callers); routers call
# attach_exact_location only after deciding the caller may see them.
EXACT_LOCATION_FIELDS = ("latitude", "longitude", "google_place_id", "formatted_address")


def attach_exact_location(db: Session, detail: dict, listing_id: int) -> dict:
    """Fill the exact map location into an already-authorised detail dict.

    Call ONLY after the caller's access is established (signed-in buyer, or a
    dealer whose plan covers the listing). Legacy listings without a saved
    pin get nulls. Pure read.
    """
    row = (
        db.query(
            PhysicalProperty.latitude,
            PhysicalProperty.longitude,
            PhysicalProperty.google_place_id,
            PhysicalProperty.formatted_address,
        )
        .join(PropertyListing, PropertyListing.physical_property_id == PhysicalProperty.id)
        .filter(PropertyListing.id == listing_id)
        .first()
    )
    lat, lng, place_id, formatted = row if row else (None, None, None, None)
    detail["latitude"] = float(lat) if lat is not None else None
    detail["longitude"] = float(lng) if lng is not None else None
    detail["google_place_id"] = place_id
    detail["formatted_address"] = formatted
    return detail


def strip_exact_location(detail: dict) -> dict:
    """Force the exact-location fields to null (guest / unauthorised view)."""
    for key in EXACT_LOCATION_FIELDS:
        detail[key] = None
    return detail


def find_similar(db: Session, listing_id: int, limit: int = 5) -> list[dict] | None:
    """Deterministic similarity over authoritative fields only (no ML/AI).

    Candidate pool: VERIFIED + AVAILABLE listings sharing the source's
    property_type and transaction_type. Ranking: relative price proximity,
    then area proximity, then id — fully deterministic (stable sort over a
    total key order). Locality is NOT a ranking factor (pool membership is
    type+deal only). Returns None when the source is not publicly visible.
    """
    source = get_listing_detail(db, listing_id)
    if source is None:
        return None
    price, area = source["price_paise"], source["area_value"]

    def base_pool():
        pt = source["property_type"]
        pt_filter = (
            PropertyListing.property_type.in_(("HOUSE", "VILLA"))
            if pt in ("HOUSE", "VILLA")
            else (PropertyListing.property_type == pt)
        )
        return (
            _visible(_location_joins(db.query(*_CARD_COLUMNS)))
            .filter(
                PropertyListing.id != listing_id,
                pt_filter,
                PropertyListing.transaction_type == source["transaction_type"],
            )
        )

    effective_loc = _effective_locality_expr()
    pool = base_pool().filter(effective_loc == source["locality"]).all()
    pool += base_pool().filter(effective_loc != source["locality"]).all()

    def proximity(row) -> tuple:
        listing = row[0]
        dp = abs(listing.price_paise - price) / max(price, 1)
        da = 0.0 if area is None else abs((row[2] or 0) - area) / max(area, 1)
        return (dp, da, listing.id)

    pool.sort(key=proximity)
    chosen = pool[:limit]
    cards = [_card_row(r) for r in chosen]
    return attach_media_metadata(db, cards)
