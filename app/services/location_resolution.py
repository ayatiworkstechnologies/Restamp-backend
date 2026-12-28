"""Centralized Pan-India location autocomplete & resolution service.

Shared by BOTH Restamp-Website and Restamp-App so every search surface follows
one identical rule set:
1. Autocomplete dynamically merges Google Places API (New) (India-only, server
   key stays private) with Restamp's own location masters (State, DistrictMaster,
   City, Locality, LocalityAlias, Postcode, AgentLocationGroup, LocationMasterRecord).
   Degrades gracefully to DB results if Google Places is unconfigured or errors.
2. Resolution validates/normalizes Google Place details OR structured/free-text
   inputs against Restamp's DB hierarchy without inventing districts or writing
   duplicate rows. Never equates city = district blindly.
3. Canonical database IDs (state_id, district_id, city_id, locality_id) are
   returned alongside normalized names and coordinates whenever available.
"""
from __future__ import annotations

import logging
import re
from typing import Any

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from ..models import (
    AgentLocationGroup,
    City,
    District,
    DistrictMaster,
    Locality,
    LocalityAlias,
    LocationMasterRecord,
    Postcode,
    State,
    Taluk,
    Village,
)
from . import google_places as places_svc
from . import pincode_regions
from .search_query import escape_like_term, expand_location_synonyms

log = logging.getLogger("restamp.location_resolution")

_PIN_RE = re.compile(r"^\d{6}$")
_INLINE_PIN_RE = re.compile(r"(?<!\d)(\d{6})(?!\d)")
_STATE_CODE_ALIASES = {"TG": "TS"}  # Telangana may arrive as TG or TS
_ADMIN_SUFFIX_RE = re.compile(
    r"\s+(?:district|division|taluk|tehsil|mandal|metropolitan\s+region)$",
    re.IGNORECASE,
)


def _norm_text(value: str | None) -> str:
    return " ".join(str(value or "").split()).strip()


def _clean_key(value: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", _norm_text(value).lower())


def _strip_admin_suffix(value: str | None) -> str:
    s = _norm_text(value)
    return _ADMIN_SUFFIX_RE.sub("", s).strip()


def _extract_pincode(value: str | None) -> str | None:
    if not value:
        return None
    m = _INLINE_PIN_RE.search(str(value))
    return m.group(1) if m else None


def _strip_india(value: str | None) -> str:
    s = _norm_text(value)
    if s.lower().endswith(", india"):
        s = s[:-7].strip()
    return s


def _candidate_terms(raw: str | None) -> list[str]:
    text = _strip_admin_suffix(raw)
    if not text:
        return []
    expanded = expand_location_synonyms(text)
    base = _norm_text(raw)
    if base and base.lower() not in {t.lower() for t in expanded}:
        expanded.insert(0, base)
    return expanded


def _resolve_state_row(db: Session, state_name: str | None, state_code: str | None = None) -> State | None:
    code_candidates: list[str] = []
    if state_code and state_code.strip():
        c = state_code.strip().upper()
        code_candidates.append(c)
        if c in _STATE_CODE_ALIASES:
            code_candidates.append(_STATE_CODE_ALIASES[c])
        for k, v in _STATE_CODE_ALIASES.items():
            if v == c and k not in code_candidates:
                code_candidates.append(k)
    for code in code_candidates:
        row = db.query(State).filter(func.upper(State.code) == code).first()
        if row is not None:
            return row

    if state_name and state_name.strip():
        for term in _candidate_terms(state_name):
            low = term.lower()
            row = (
                db.query(State)
                .filter(or_(func.lower(State.name) == low, func.lower(State.code) == low))
                .first()
            )
            if row is not None:
                return row
            esc = escape_like_term(low)
            row = (
                db.query(State)
                .filter(func.lower(State.name).like(f"{esc}%", escape="\\"))
                .order_by(func.length(State.name).asc())
                .first()
            )
            if row is not None:
                return row
    return None


def _resolve_district_in_state(
    db: Session, state_id: int | None, raw_district: str | None
) -> tuple[int | None, str | None, str]:
    """Match a district name/alias against DB District / DistrictMaster inside `state_id`.

    Returns (district_id, canonical_district_name, source). Never invents a district.
    Note: `district_id` is returned when present in `districts` table (used for
    canonical listing filtering); `district` name always prefers the canonical
    `DistrictMaster`/`District` spelling.
    """
    if not raw_district or not raw_district.strip():
        return None, None, "UNRESOLVED"

    candidates = _candidate_terms(raw_district)
    if not candidates:
        return None, None, "UNRESOLVED"

    # 1. Exact/synonym match against location-chain District (gives canonical district_id).
    for cand in candidates:
        low = cand.lower()
        dq = db.query(District).join(City, District.city_id == City.id)
        if state_id is not None:
            dq = dq.filter(City.state_id == state_id)
        row = dq.filter(func.lower(District.name) == low).order_by(District.id.asc()).first()
        if row is not None:
            return int(row.id), row.name, "POSTCODE"

    # 2. Exact/synonym match against DistrictMaster (all ~763 Indian districts).
    for cand in candidates:
        low = cand.lower()
        dmq = db.query(DistrictMaster).filter(DistrictMaster.is_active.is_(True))
        if state_id is not None:
            dmq = dmq.filter(DistrictMaster.state_id == state_id)
        dm = dmq.filter(func.lower(DistrictMaster.name) == low).order_by(DistrictMaster.id.asc()).first()
        if dm is not None:
            # Link to District.id if a matching location-chain row exists.
            chain_q = db.query(District).join(City, District.city_id == City.id).filter(
                func.lower(District.name) == dm.name.lower()
            )
            if state_id is not None:
                chain_q = chain_q.filter(City.state_id == state_id)
            chain = chain_q.order_by(District.id.asc()).first()
            return (int(chain.id) if chain else None), dm.name, "DISTRICT_MASTER"

    # 3. Prefix match only within a known state (e.g. "Bengaluru" -> "Bengaluru Urban",
    #    never broad substring across unrelated names like "North" -> "North Goa").
    if state_id is not None:
        for cand in candidates:
            key = _clean_key(cand)
            if len(key) < 4:
                continue
            esc = escape_like_term(cand.lower())
            # Prefer exact Urban/Rural/City district naming when a city name matches district prefix.
            dm = (
                db.query(DistrictMaster)
                .filter(
                    DistrictMaster.state_id == state_id,
                    DistrictMaster.is_active.is_(True),
                    func.lower(DistrictMaster.name).like(f"{esc}%", escape="\\"),
                )
                .order_by(
                    func.length(DistrictMaster.name).asc(),
                    DistrictMaster.name.asc(),
                )
                .first()
            )
            if dm is not None:
                # Avoid conflating unrelated districts that happen to share a short prefix
                dm_low = dm.name.lower()
                if dm_low == cand.lower() or dm_low.startswith(cand.lower() + " "):
                    chain = (
                        db.query(District)
                        .join(City, District.city_id == City.id)
                        .filter(City.state_id == state_id, func.lower(District.name) == dm_low)
                        .order_by(District.id.asc())
                        .first()
                    )
                    return (int(chain.id) if chain else None), dm.name, "DISTRICT_MASTER"

            chain = (
                db.query(District)
                .join(City, District.city_id == City.id)
                .filter(
                    City.state_id == state_id,
                    func.lower(District.name).like(f"{esc}%", escape="\\"),
                )
                .order_by(func.length(District.name).asc(), District.id.asc())
                .first()
            )
            if chain is not None and (
                chain.name.lower() == cand.lower() or chain.name.lower().startswith(cand.lower() + " ")
            ):
                return int(chain.id), chain.name, "POSTCODE"

    return None, None, "UNRESOLVED"


def _resolve_by_pincode(db: Session, pincode: str) -> dict[str, Any] | None:
    """Resolve an Indian 6-digit PIN via AgentLocationGroup, LocationMasterRecord, or Postcode."""
    pin = _norm_text(pincode)
    if not _PIN_RE.fullmatch(pin):
        return None

    # 1. Published/verified AgentLocationGroup (authoritative PIN -> State/District/City/Coords).
    grp = (
        db.query(AgentLocationGroup)
        .filter(AgentLocationGroup.pincode == pin, AgentLocationGroup.is_active.is_(True))
        .first()
    )
    if grp is not None:
        return {
            "state": grp.state,
            "district": grp.district,
            "district_source": "MASTER" if grp.district else "UNRESOLVED",
            "city": grp.city,
            "locality": grp.primary_name,
            "pincode": grp.pincode,
            "latitude": float(grp.latitude) if grp.latitude is not None else None,
            "longitude": float(grp.longitude) if grp.longitude is not None else None,
            "postcode_id": int(grp.postcode_id) if grp.postcode_id is not None else None,
        }

    # 2. LocationMasterRecord.
    lmr = (
        db.query(LocationMasterRecord)
        .filter(
            LocationMasterRecord.pincode == pin,
            LocationMasterRecord.is_active.is_(True),
            LocationMasterRecord.archived_at.is_(None),
        )
        .order_by(LocationMasterRecord.verification_status.desc(), LocationMasterRecord.id.asc())
        .first()
    )
    if lmr is not None:
        return {
            "state": lmr.state,
            "district": lmr.district,
            "district_source": "MASTER" if lmr.district else "UNRESOLVED",
            "city": lmr.city,
            "locality": lmr.display_name or lmr.raw_name,
            "pincode": lmr.pincode,
        }

    # 3. Normalized Postcode -> Locality -> Village -> Taluk -> District -> City -> State.
    row = (
        db.query(
            Postcode.id,
            Postcode.pincode,
            Locality.id,
            Locality.name,
            District.id,
            District.name,
            City.id,
            City.name,
            State.id,
            State.name,
            State.code,
        )
        .join(Locality, Postcode.locality_id == Locality.id)
        .join(Village, Locality.village_id == Village.id)
        .join(Taluk, Village.taluk_id == Taluk.id)
        .join(District, Taluk.district_id == District.id)
        .join(City, District.city_id == City.id)
        .outerjoin(State, City.state_id == State.id)
        .filter(Postcode.pincode == pin)
        .first()
    )
    if row is not None:
        return {
            "state_id": int(row[8]) if row[8] is not None else None,
            "state": row[9],
            "state_code": row[10],
            "district_id": int(row[4]),
            "district": row[5],
            "district_source": "POSTCODE",
            "city_id": int(row[6]),
            "city": row[7],
            "locality_id": int(row[2]),
            "locality": row[3],
            "pincode": row[1],
        }

    return None


def _resolve_by_name(db: Session, query: str, state_id_hint: int | None = None) -> dict[str, Any] | None:
    """Resolve a free-text Indian location name against Restamp's DB tables."""
    term = _strip_india(query)
    if not term:
        return None
    low = term.lower()
    candidates = _candidate_terms(term)

    # 1. Exact State / UT match.
    st_row = _resolve_state_row(db, term, None)
    if st_row is not None and (
        st_row.name.lower() == low
        or (st_row.code and st_row.code.lower() == low)
        or any(st_row.name.lower() == c.lower() for c in candidates)
    ):
        return {
            "location_level": "STATE",
            "state_id": int(st_row.id),
            "state": st_row.name,
            "state_code": st_row.code,
            "label": st_row.name,
        }

    # 2. Exact Locality / Alias / Master locality match (prioritize locality before city/district
    #    so suburbs like Tambaram/Medavakkam/Whitefield retain their true administrative district).
    for cand in candidates:
        clow = cand.lower()
        # 2a. LocationMasterRecord exact display_name / raw_name
        lmr_q = db.query(LocationMasterRecord).filter(
            LocationMasterRecord.is_active.is_(True),
            LocationMasterRecord.archived_at.is_(None),
            or_(
                func.lower(LocationMasterRecord.display_name) == clow,
                func.lower(LocationMasterRecord.raw_name) == clow,
            ),
        )
        if state_id_hint is not None:
            st_name_row = db.get(State, state_id_hint)
            if st_name_row is not None:
                lmr_q = lmr_q.filter(func.lower(LocationMasterRecord.state) == st_name_row.name.lower())
        lmr = lmr_q.first()
        if lmr is not None:
            return {
                "location_level": "LOCALITY",
                "state": lmr.state,
                "district": lmr.district,
                "district_source": "MASTER" if lmr.district else "UNRESOLVED",
                "city": lmr.city,
                "locality": lmr.display_name or lmr.raw_name,
                "pincode": lmr.pincode,
                "label": lmr.display_name or lmr.raw_name,
            }

        # 2b. AgentLocationGroup exact primary_name
        grp_q = db.query(AgentLocationGroup).filter(
            AgentLocationGroup.is_active.is_(True),
            func.lower(AgentLocationGroup.primary_name) == clow,
        )
        if state_id_hint is not None:
            st_name_row = db.get(State, state_id_hint)
            if st_name_row is not None:
                grp_q = grp_q.filter(func.lower(AgentLocationGroup.state) == st_name_row.name.lower())
        grp = grp_q.first()
        if grp is not None:
            return {
                "location_level": "LOCALITY",
                "state": grp.state,
                "district": grp.district,
                "district_source": "MASTER" if grp.district else "UNRESOLVED",
                "city": grp.city,
                "locality": grp.primary_name,
                "pincode": grp.pincode,
                "latitude": float(grp.latitude) if grp.latitude is not None else None,
                "longitude": float(grp.longitude) if grp.longitude is not None else None,
                "label": grp.primary_name,
            }

        # 2c. LocalityAlias exact match
        alias_key = _clean_key(cand)
        if alias_key:
            alias_row = (
                db.query(
                    Locality.id,
                    Locality.name,
                    District.id,
                    District.name,
                    City.id,
                    City.name,
                    State.id,
                    State.name,
                    State.code,
                )
                .select_from(LocalityAlias)
                .join(Locality, LocalityAlias.locality_id == Locality.id)
                .join(Village, Locality.village_id == Village.id)
                .join(Taluk, Village.taluk_id == Taluk.id)
                .join(District, Taluk.district_id == District.id)
                .join(City, District.city_id == City.id)
                .outerjoin(State, City.state_id == State.id)
                .filter(LocalityAlias.alias_key == alias_key)
            )
            if state_id_hint is not None:
                alias_row = alias_row.filter(City.state_id == state_id_hint)
            ar = alias_row.first()
            if ar is not None:
                return {
                    "location_level": "LOCALITY",
                    "locality_id": int(ar[0]),
                    "locality": ar[1],
                    "district_id": int(ar[2]),
                    "district": ar[3],
                    "district_source": "POSTCODE",
                    "city_id": int(ar[4]),
                    "city": ar[5],
                    "state_id": int(ar[6]) if ar[6] is not None else None,
                    "state": ar[7],
                    "state_code": ar[8],
                    "label": ar[1],
                }

        # 2d. Exact Locality.name match (when district/city name doesn't override it identically).
        loc_q = (
            db.query(
                Locality.id,
                Locality.name,
                District.id,
                District.name,
                City.id,
                City.name,
                State.id,
                State.name,
                State.code,
            )
            .join(Village, Locality.village_id == Village.id)
            .join(Taluk, Village.taluk_id == Taluk.id)
            .join(District, Taluk.district_id == District.id)
            .join(City, District.city_id == City.id)
            .outerjoin(State, City.state_id == State.id)
            .filter(func.lower(Locality.name) == clow)
        )
        if state_id_hint is not None:
            loc_q = loc_q.filter(City.state_id == state_id_hint)
        loc_rows = loc_q.limit(2).all()
        if len(loc_rows) == 1:
            lr = loc_rows[0]
            # Only treat as locality if the name isn't identical to the city itself
            is_city_name = lr[5] and lr[5].lower() == clow
            if not is_city_name:
                return {
                    "location_level": "LOCALITY",
                    "locality_id": int(lr[0]),
                    "locality": lr[1],
                    "district_id": int(lr[2]),
                    "district": lr[3],
                    "district_source": "POSTCODE",
                    "city_id": int(lr[4]),
                    "city": lr[5],
                    "state_id": int(lr[6]) if lr[6] is not None else None,
                    "state": lr[7],
                    "state_code": lr[8],
                    "label": lr[1],
                }

    # 3. Exact / synonym City match.
    for cand in candidates:
        clow = cand.lower()
        cq = db.query(City, State).outerjoin(State, City.state_id == State.id).filter(
            func.lower(City.name) == clow
        )
        if state_id_hint is not None:
            cq = cq.filter(City.state_id == state_id_hint)
        city_matches = cq.limit(2).all()
        if len(city_matches) == 1:
            city_obj, st_obj = city_matches[0]
            st_id = int(st_obj.id) if st_obj is not None else None
            dist_id, dist_name, dist_src = _resolve_district_in_state(db, st_id, city_obj.name)
            return {
                "location_level": "CITY",
                "city_id": int(city_obj.id),
                "city": city_obj.name,
                "state_id": st_id,
                "state": st_obj.name if st_obj else None,
                "state_code": st_obj.code if st_obj else None,
                "district_id": dist_id,
                "district": dist_name,
                "district_source": dist_src,
                "label": city_obj.name,
            }

    # 4. Exact / synonym DistrictMaster match (only unambiguous single match unless state_id_hint given).
    for cand in candidates:
        clow = cand.lower()
        dmq = (
            db.query(DistrictMaster, State)
            .join(State, DistrictMaster.state_id == State.id)
            .filter(
                DistrictMaster.is_active.is_(True),
                or_(
                    func.lower(DistrictMaster.name) == clow,
                    func.lower(DistrictMaster.name) == f"{clow} urban",
                ),
            )
        )
        if state_id_hint is not None:
            dmq = dmq.filter(DistrictMaster.state_id == state_id_hint)
        dm_matches = dmq.limit(2).all()
        if len(dm_matches) == 1:
            dm, st_obj = dm_matches[0]
            chain = (
                db.query(District)
                .join(City, District.city_id == City.id)
                .filter(City.state_id == st_obj.id, func.lower(District.name) == dm.name.lower())
                .order_by(District.id.asc())
                .first()
            )
            return {
                "location_level": "DISTRICT",
                "state_id": int(st_obj.id),
                "state": st_obj.name,
                "state_code": st_obj.code,
                "district_id": int(chain.id) if chain else None,
                "district": dm.name,
                "district_source": "DISTRICT_MASTER",
                "city": cand if dm.name.lower() == f"{clow} urban" else None,
                "label": dm.name,
            }

    return None


def _location_level(
    *,
    locality: str | None,
    pincode: str | None,
    city: str | None,
    district: str | None,
    state: str | None,
    google_types: list[str] | None = None,
) -> str:
    types = set(google_types or [])
    if pincode and not locality:
        return "PINCODE"
    if types & {"premise", "establishment", "point_of_interest"} and locality:
        return "PROJECT"
    if locality:
        return "LOCALITY"
    if city:
        return "CITY"
    if district:
        return "DISTRICT"
    if state:
        return "STATE"
    return "UNRESOLVED"


def resolve_location(
    db: Session,
    *,
    place_id: str | None = None,
    session_token: str | None = None,
    query: str | None = None,
    state: str | None = None,
    district: str | None = None,
    city: str | None = None,
    locality: str | None = None,
    sub_locality: str | None = None,
    pincode: str | None = None,
    label: str | None = None,
    formatted_address: str | None = None,
    latitude: float | None = None,
    longitude: float | None = None,
    use_google_for_query: bool = False,
) -> dict[str, Any]:
    """Resolve any location input into canonical Restamp identifiers & names.

    Never writes duplicate location records and never invents a district.
    """
    used_google = False
    used_db = False
    g_types: list[str] = []

    resolved_place_id = _norm_text(place_id) or None
    resolved_formatted = _norm_text(formatted_address) or None
    resolved_label = _norm_text(label) or None
    resolved_state = _norm_text(state) or None
    resolved_state_code: str | None = None
    resolved_district = _norm_text(district) or None
    resolved_city = _norm_text(city) or None
    resolved_locality = _norm_text(locality) or None
    resolved_sub_locality = _norm_text(sub_locality) or None
    resolved_pin = _extract_pincode(pincode) or _extract_pincode(query) or None
    resolved_lat = latitude
    resolved_lng = longitude

    state_id: int | None = None
    district_id: int | None = None
    district_source = "UNRESOLVED"
    city_id: int | None = None
    locality_id: int | None = None

    # 1. Fetch verified Google Place details when a place_id is provided.
    if resolved_place_id:
        try:
            g = places_svc.place_location(resolved_place_id, session_token)
        except (ValueError, places_svc.PlacesUnavailable, places_svc.PlacesUpstreamError) as exc:
            log.info("location_resolve google place_details unavailable: %s", type(exc).__name__)
            g = None
        if g:
            used_google = True
            resolved_place_id = g.get("google_place_id") or resolved_place_id
            resolved_formatted = g.get("formatted_address") or resolved_formatted
            resolved_lat = g.get("latitude") if g.get("latitude") is not None else resolved_lat
            resolved_lng = g.get("longitude") if g.get("longitude") is not None else resolved_lng
            resolved_state = g.get("state") or resolved_state
            resolved_state_code = g.get("state_code") or resolved_state_code
            resolved_district = g.get("district") or resolved_district
            resolved_city = g.get("city") or resolved_city
            resolved_locality = g.get("locality") or g.get("sub_locality") or resolved_locality
            resolved_sub_locality = g.get("sub_locality") or resolved_sub_locality
            resolved_pin = _extract_pincode(g.get("postal_code")) or resolved_pin
            if not resolved_label:
                resolved_label = (
                    g.get("establishment_name")
                    or g.get("sub_locality")
                    or g.get("locality")
                    or g.get("city")
                    or g.get("district")
                    or g.get("state")
                    or resolved_formatted
                )

    # 2. Match PIN code against Restamp's authoritative master tables first.
    if resolved_pin:
        pin_hit = _resolve_by_pincode(db, resolved_pin)
        if pin_hit:
            used_db = True
            if pin_hit.get("state"):
                resolved_state = pin_hit["state"]
                state_id = pin_hit.get("state_id") or state_id
                resolved_state_code = pin_hit.get("state_code") or resolved_state_code
            # Master PIN district ALWAYS beats ambiguous Google district claims!
            if pin_hit.get("district"):
                resolved_district = pin_hit["district"]
                district_id = pin_hit.get("district_id") or district_id
                district_source = pin_hit.get("district_source") or "MASTER"
            if not resolved_city and pin_hit.get("city"):
                resolved_city = pin_hit["city"]
                city_id = pin_hit.get("city_id") or city_id
            if not resolved_locality and pin_hit.get("locality"):
                resolved_locality = pin_hit["locality"]
                locality_id = pin_hit.get("locality_id") or locality_id
            if resolved_lat is None and pin_hit.get("latitude") is not None:
                resolved_lat = pin_hit["latitude"]
            if resolved_lng is None and pin_hit.get("longitude") is not None:
                resolved_lng = pin_hit["longitude"]

    # 3. Resolve state row early so subsequent lookups stay strictly scoped.
    state_row = _resolve_state_row(db, resolved_state, resolved_state_code)
    if state_row is not None:
        used_db = True
        state_id = int(state_row.id)
        resolved_state = state_row.name
        resolved_state_code = state_row.code

    # 4. If we have a free-text query or locality/sub_locality name, match against DB masters
    #    (helps resolve suburbs like Tambaram/Medavakkam/Whitefield when Google omits district,
    #    and resolves direct URLs like /buy?q=Chennai or /buy?q=Hyderabad).
    lookup_name = _norm_text(query) or resolved_locality or resolved_sub_locality or resolved_city
    if lookup_name and not _PIN_RE.fullmatch(lookup_name):
        name_hit = _resolve_by_name(db, lookup_name, state_id_hint=state_id)
        # If locality wasn't found directly, also try city as a fallback for district resolution.
        if name_hit is None and resolved_locality and resolved_city and resolved_city.lower() != lookup_name.lower():
            name_hit = _resolve_by_name(db, resolved_city, state_id_hint=state_id)
        if name_hit:
            used_db = True
            if name_hit.get("state") and (not resolved_state or not used_google):
                resolved_state = name_hit["state"]
                resolved_state_code = name_hit.get("state_code") or resolved_state_code
                state_id = name_hit.get("state_id") or state_id
            # Only fill/refine district from DB master when we don't already have a MASTER hit.
            if name_hit.get("district") and district_source not in {"MASTER", "POSTCODE"}:
                resolved_district = name_hit["district"]
                district_id = name_hit.get("district_id") or district_id
                district_source = name_hit.get("district_source") or "DISTRICT_MASTER"
            if name_hit.get("city") and not resolved_city:
                resolved_city = name_hit["city"]
                city_id = name_hit.get("city_id") or city_id
            if name_hit.get("locality") and not resolved_locality and name_hit.get("location_level") == "LOCALITY":
                resolved_locality = name_hit["locality"]
                locality_id = name_hit.get("locality_id") or locality_id
            if name_hit.get("pincode") and not resolved_pin:
                resolved_pin = name_hit["pincode"]
            if resolved_lat is None and name_hit.get("latitude") is not None:
                resolved_lat = name_hit["latitude"]
            if resolved_lng is None and name_hit.get("longitude") is not None:
                resolved_lng = name_hit["longitude"]
            if not resolved_label:
                resolved_label = name_hit.get("label")

    # 5. Optional Google fallback for bare direct-URL queries (e.g. /buy?q=Whitefield)
    #    when DB didn't resolve a state/district and caller explicitly opted in.
    if use_google_for_query and not resolved_state and lookup_name and len(lookup_name) >= 2 and not used_google:
        try:
            preds = places_svc.autocomplete(lookup_name, session_token)
        except (ValueError, places_svc.PlacesUnavailable, places_svc.PlacesUpstreamError):
            preds = []
        if preds:
            top = preds[0]
            g_types = top.get("types") or []
            try:
                g = places_svc.place_location(top["place_id"], session_token)
            except (ValueError, places_svc.PlacesUnavailable, places_svc.PlacesUpstreamError):
                g = None
            if g:
                used_google = True
                resolved_place_id = g.get("google_place_id") or top["place_id"]
                resolved_formatted = g.get("formatted_address") or top.get("full_text")
                resolved_lat = g.get("latitude")
                resolved_lng = g.get("longitude")
                resolved_state = g.get("state") or resolved_state
                resolved_state_code = g.get("state_code") or resolved_state_code
                resolved_district = g.get("district") or resolved_district
                resolved_city = g.get("city") or resolved_city
                resolved_locality = g.get("locality") or g.get("sub_locality") or resolved_locality
                resolved_sub_locality = g.get("sub_locality") or resolved_sub_locality
                resolved_pin = _extract_pincode(g.get("postal_code")) or resolved_pin
                if not resolved_label:
                    resolved_label = top.get("primary_text") or lookup_name

    # 6. PIN-prefix state plausibility fallback (never invents district).
    if not resolved_state and resolved_pin:
        codes = pincode_regions.state_codes_for_pincode(resolved_pin)
        if len(codes) == 1:
            st_row = _resolve_state_row(db, None, codes[0])
            if st_row is not None:
                used_db = True
                state_id = int(st_row.id)
                resolved_state = st_row.name
                resolved_state_code = st_row.code

    # 7. Final canonical State ID resolution.
    if state_id is None and (resolved_state or resolved_state_code):
        st_row = _resolve_state_row(db, resolved_state, resolved_state_code)
        if st_row is not None:
            used_db = True
            state_id = int(st_row.id)
            resolved_state = st_row.name
            resolved_state_code = st_row.code

    # 8. Final canonical District validation/normalization inside resolved state.
    if resolved_district and district_source not in {"MASTER", "POSTCODE"}:
        d_id, d_name, d_src = _resolve_district_in_state(db, state_id, resolved_district)
        if d_name:
            used_db = True
            district_id = d_id
            resolved_district = d_name
            district_source = d_src
        elif used_google:
            # Keep Google's verified administrative_area_level_2 name without inventing an ID.
            district_source = "GOOGLE"
        else:
            # Do not keep unverified free-text district claims.
            resolved_district = None
            district_source = "UNRESOLVED"

    # 9. Resolve canonical City ID if state is known.
    if city_id is None and resolved_city:
        for cand in _candidate_terms(resolved_city):
            cq = db.query(City).filter(func.lower(City.name) == cand.lower())
            if state_id is not None:
                cq = cq.filter(City.state_id == state_id)
            c_row = cq.first()
            if c_row is not None:
                city_id = int(c_row.id)
                resolved_city = c_row.name
                break

    # 10. Resolve canonical Locality ID if still unknown and locality text is set.
    if locality_id is None and resolved_locality:
        lq = (
            db.query(Locality.id, Locality.name)
            .join(Village, Locality.village_id == Village.id)
            .join(Taluk, Village.taluk_id == Taluk.id)
            .join(District, Taluk.district_id == District.id)
            .join(City, District.city_id == City.id)
            .filter(func.lower(Locality.name) == resolved_locality.lower())
        )
        if state_id is not None:
            lq = lq.filter(City.state_id == state_id)
        if district_id is not None:
            lq = lq.filter(District.id == district_id)
        l_rows = lq.limit(2).all()
        if len(l_rows) == 1:
            locality_id = int(l_rows[0][0])
            resolved_locality = l_rows[0][1]

    if not resolved_label:
        resolved_label = (
            resolved_locality
            or resolved_sub_locality
            or resolved_city
            or resolved_district
            or resolved_pin
            or resolved_state
            or _norm_text(query)
        )

    level = _location_level(
        locality=resolved_locality,
        pincode=resolved_pin,
        city=resolved_city,
        district=resolved_district,
        state=resolved_state,
        google_types=g_types,
    )
    if used_google and used_db:
        source = "HYBRID"
    elif used_google:
        source = "GOOGLE_PLACES"
    elif used_db:
        source = "DATABASE"
    else:
        source = "UNRESOLVED"

    return {
        "place_id": resolved_place_id,
        "label": resolved_label or "",
        "formatted_address": resolved_formatted,
        "location_level": level,
        "state_id": state_id,
        "state": resolved_state,
        "state_code": resolved_state_code,
        "district_id": district_id,
        "district": resolved_district,
        "district_source": district_source,
        "city_id": city_id,
        "city": resolved_city,
        "locality_id": locality_id,
        "locality": resolved_locality,
        "sub_locality": resolved_sub_locality,
        "pincode": resolved_pin,
        "latitude": resolved_lat,
        "longitude": resolved_lng,
        "source": source,
    }


def autocomplete_locations(
    db: Session,
    q: str,
    *,
    session_token: str | None = None,
    state: str | None = None,
    district: str | None = None,
    limit: int = 8,
) -> dict[str, Any]:
    """Unified Pan-India location autocomplete (DB masters + Google Places API (New)).

    Returns {"items": [...], "google_status": "OK" | "UNAVAILABLE" | "ERROR"}.
    Deduplicates cleanly across DB and Google suggestions and works without
    requiring device GPS or authentication.
    """
    cleaned = _norm_text(q)
    if len(cleaned) < places_svc.QUERY_MIN:
        return {"items": [], "google_status": "OK"}

    items: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _push(item: dict[str, Any]) -> None:
        if len(items) >= limit:
            return
        dedupe = _clean_key(f"{item.get('primary_text','')}|{item.get('secondary_text','')}")
        pin_key = f"pin:{item['pincode']}" if item.get("pincode") and not item.get("locality") else None
        key = pin_key or dedupe
        if not key or key in seen:
            return
        # Also prevent near-identical primary+state duplicates between DB and Google
        st_key = _clean_key(item.get("state") or "")
        primary_key = _clean_key(item.get("primary_text") or "")
        soft_key = f"{primary_key}:{st_key}" if st_key else ""
        if soft_key and soft_key in seen:
            return
        seen.add(key)
        if soft_key:
            seen.add(soft_key)
        items.append(item)

    low = cleaned.lower()
    esc = escape_like_term(low)
    state_filter = _norm_text(state) or None
    dist_filter = _norm_text(district) or None
    state_id_filter = None
    if state_filter:
        sr = _resolve_state_row(db, state_filter)
        state_id_filter = int(sr.id) if sr else None

    # 1. Google Places API (New) — dynamic Pan-India coverage (states, districts, cities,
    #    towns, localities, neighbourhoods, PIN codes, apartment communities & projects).
    google_status = "OK"
    google_query = cleaned
    if state_filter and state_filter.lower() not in low:
        google_query = f"{cleaned} {state_filter}"
    try:
        g_preds = places_svc.autocomplete(google_query, session_token)
    except places_svc.PlacesUnavailable:
        google_status = "UNAVAILABLE"
        g_preds = []
    except (ValueError, places_svc.PlacesUpstreamError) as exc:
        google_status = "ERROR"
        log.info("locations_search_autocomplete google error: %s", type(exc).__name__)
        g_preds = []

    for pred in g_preds:
        primary = _strip_india(pred.get("primary_text"))
        secondary = _strip_india(pred.get("secondary_text"))
        full = _strip_india(pred.get("full_text")) or ", ".join(p for p in (primary, secondary) if p)
        if not primary:
            continue
        pin = _extract_pincode(primary) or _extract_pincode(secondary) or _extract_pincode(full)
        types = pred.get("types") or []
        tset = set(types)
        if "administrative_area_level_1" in tset:
            kind = "STATE"
        elif "administrative_area_level_2" in tset:
            kind = "DISTRICT"
        elif "postal_code" in tset:
            kind = "PINCODE"
        elif tset & {"sublocality", "sublocality_level_1", "sublocality_level_2", "neighborhood"}:
            kind = "LOCALITY"
        elif tset & {"establishment", "point_of_interest", "premise"}:
            kind = "PROJECT"
        elif "locality" in tset:
            kind = "CITY"
        else:
            kind = "LOCATION"
        _push({
            "source": "GOOGLE_PLACES",
            "place_id": pred.get("place_id"),
            "primary_text": primary,
            "secondary_text": secondary,
            "full_text": full,
            "location_level": kind,
            "state": None,
            "district": None,
            "city": None,
            "locality": None,
            "pincode": pin,
            "types": types,
        })

    # 2. Restamp DB location masters (covers offline/unconfigured Google AND enriches with canonical names).
    # 2a. PIN prefix match (AgentLocationGroup + Postcode)
    if re.fullmatch(r"\d{2,6}", cleaned):
        grp_rows = (
            db.query(AgentLocationGroup)
            .filter(AgentLocationGroup.is_active.is_(True), AgentLocationGroup.pincode.like(f"{esc}%", escape="\\"))
            .order_by(AgentLocationGroup.pincode.asc())
            .limit(4)
            .all()
        )
        for g in grp_rows:
            sec = ", ".join(p for p in (g.district, g.state) if p)
            _push({
                "source": "DATABASE",
                "place_id": None,
                "primary_text": f"{g.primary_name} ({g.pincode})" if g.primary_name else g.pincode,
                "secondary_text": sec,
                "full_text": ", ".join(p for p in (g.primary_name, g.pincode, g.district, g.state) if p),
                "location_level": "PINCODE",
                "state": g.state,
                "district": g.district,
                "city": g.city,
                "locality": g.primary_name,
                "pincode": g.pincode,
                "types": ["postal_code"],
            })

    # 2b. States & UTs
    for st in db.query(State).filter(
        or_(
            func.lower(State.name).like(f"%{esc}%", escape="\\"),
            func.lower(State.code) == low,
        )
    ).order_by(State.name.asc()).limit(3).all():
        _push({
            "source": "DATABASE",
            "place_id": None,
            "primary_text": st.name,
            "secondary_text": "State / UT, India",
            "full_text": f"{st.name}, India",
            "location_level": "STATE",
            "state": st.name,
            "district": None,
            "city": None,
            "locality": None,
            "pincode": None,
            "types": ["administrative_area_level_1"],
        })

    # 2c. Districts (DistrictMaster)
    dm_q = db.query(DistrictMaster, State).join(State, DistrictMaster.state_id == State.id).filter(
        DistrictMaster.is_active.is_(True),
    )
    syns = expand_location_synonyms(cleaned)
    syn_conds = [func.lower(DistrictMaster.name).like(f"%{escape_like_term(s.lower())}%", escape="\\") for s in syns]
    dm_q = dm_q.filter(or_(*syn_conds))
    if state_id_filter is not None:
        dm_q = dm_q.filter(DistrictMaster.state_id == state_id_filter)
    for dm, st in dm_q.order_by(DistrictMaster.name.asc()).limit(4).all():
        _push({
            "source": "DATABASE",
            "place_id": None,
            "primary_text": dm.name,
            "secondary_text": f"District · {st.name}",
            "full_text": f"{dm.name}, {st.name}",
            "location_level": "DISTRICT",
            "state": st.name,
            "district": dm.name,
            "city": None,
            "locality": None,
            "pincode": None,
            "types": ["administrative_area_level_2"],
        })

    # 2d. Master Localities (AgentLocationGroup + LocationMasterRecord + Locality)
    if len(items) < limit:
        alg_q = db.query(AgentLocationGroup).filter(
            AgentLocationGroup.is_active.is_(True),
            func.lower(AgentLocationGroup.primary_name).like(f"%{esc}%", escape="\\"),
        )
        if state_filter:
            alg_q = alg_q.filter(func.lower(AgentLocationGroup.state) == state_filter.lower())
        if dist_filter:
            alg_q = alg_q.filter(func.lower(AgentLocationGroup.district) == dist_filter.lower())
        for g in alg_q.order_by(AgentLocationGroup.primary_name.asc()).limit(4).all():
            sec = ", ".join(p for p in (g.district, g.state, g.pincode) if p)
            _push({
                "source": "DATABASE",
                "place_id": None,
                "primary_text": g.primary_name,
                "secondary_text": sec,
                "full_text": ", ".join(p for p in (g.primary_name, g.district, g.state, g.pincode) if p),
                "location_level": "LOCALITY",
                "state": g.state,
                "district": g.district,
                "city": g.city,
                "locality": g.primary_name,
                "pincode": g.pincode,
                "types": ["sublocality"],
            })

    if len(items) < limit:
        loc_q = (
            db.query(Locality.name, District.name, City.name, State.name)
            .join(Village, Locality.village_id == Village.id)
            .join(Taluk, Village.taluk_id == Taluk.id)
            .join(District, Taluk.district_id == District.id)
            .join(City, District.city_id == City.id)
            .outerjoin(State, City.state_id == State.id)
            .filter(
                or_(
                    func.lower(Locality.name).like(f"%{esc}%", escape="\\"),
                    func.lower(City.name).like(f"%{esc}%", escape="\\"),
                )
            )
        )
        if state_id_filter is not None:
            loc_q = loc_q.filter(City.state_id == state_id_filter)
        if dist_filter:
            loc_q = loc_q.filter(func.lower(District.name) == dist_filter.lower())
        for lname, dname, cname, stname in loc_q.distinct().limit(4).all():
            primary = lname if low in (lname or "").lower() else (cname or lname)
            sec = ", ".join(p for p in (dname, stname) if p and p.lower() != (primary or "").lower())
            _push({
                "source": "DATABASE",
                "place_id": None,
                "primary_text": primary,
                "secondary_text": sec,
                "full_text": ", ".join(p for p in (primary, dname, stname) if p),
                "location_level": "LOCALITY" if primary == lname else "CITY",
                "state": stname,
                "district": dname,
                "city": cname,
                "locality": lname if primary == lname else None,
                "pincode": None,
                "types": ["sublocality" if primary == lname else "locality"],
            })

    return {"items": items[:limit], "google_status": google_status}


def get_location_hierarchy(
    db: Session,
    *,
    state_limit: int = 12,
    city_limit: int = 8,
    locality_limit: int = 12,
    project_limit: int = 6,
) -> dict[str, Any]:
    """Dynamic Pan-India State -> City -> Localities & Projects hierarchy.

    Built strictly from real Restamp database records (live VERIFIED + AVAILABLE
    listings, AgentLocationGroup master localities, and normalized City/State rows).
    Never hardcodes localities or invents projects, and keeps localities strictly
    nested under their parent State -> City (never promoted as independent cities).
    """
    from ..models import PhysicalProperty, PropertyListing

    states_map: dict[str, dict[str, Any]] = {}

    def _ensure_state_bucket(st_name: str, st_id: int | None = None, st_code: str | None = None) -> dict[str, Any]:
        key = st_name.strip().lower()
        bucket = states_map.get(key)
        if bucket is None:
            bucket = {
                "state_id": st_id,
                "state": st_name.strip(),
                "state_code": st_code,
                "_cities": {},
            }
            states_map[key] = bucket
        else:
            if bucket["state_id"] is None and st_id is not None:
                bucket["state_id"] = st_id
            if bucket["state_code"] is None and st_code is not None:
                bucket["state_code"] = st_code
        return bucket

    def _ensure_city_bucket(
        st_bucket: dict[str, Any],
        city_name: str,
        *,
        city_id: int | None = None,
        district: str | None = None,
        district_id: int | None = None,
    ) -> dict[str, Any]:
        ckey = city_name.strip().lower()
        cb = st_bucket["_cities"].get(ckey)
        if cb is None:
            cb = {
                "city_id": city_id,
                "city": city_name.strip(),
                "district_id": district_id,
                "district": district.strip() if district else None,
                "state_id": st_bucket["state_id"],
                "state": st_bucket["state"],
                "_localities": {},
                "_projects": [],
                "_project_ids": set(),
            }
            st_bucket["_cities"][ckey] = cb
        else:
            if cb["city_id"] is None and city_id is not None:
                cb["city_id"] = city_id
            if cb["district_id"] is None and district_id is not None:
                cb["district_id"] = district_id
            if cb["district"] is None and district:
                cb["district"] = district.strip()
        return cb

    def _add_locality(
        cb: dict[str, Any],
        loc_name: str,
        *,
        locality_id: int | None = None,
        district: str | None = None,
        district_id: int | None = None,
        pincode: str | None = None,
        listing_count: int = 0,
    ) -> None:
        clean = _norm_text(loc_name)
        if not clean or clean.lower() == cb["city"].lower():
            return
        lkey = clean.lower()
        existing = cb["_localities"].get(lkey)
        if existing is None:
            cb["_localities"][lkey] = {
                "locality_id": locality_id,
                "locality": clean,
                "city_id": cb["city_id"],
                "city": cb["city"],
                "district_id": district_id if district_id is not None else cb["district_id"],
                "district": (district.strip() if district else None) or cb["district"],
                "state_id": cb["state_id"],
                "state": cb["state"],
                "pincode": pincode,
                "listing_count": listing_count,
            }
        else:
            if existing["locality_id"] is None and locality_id is not None:
                existing["locality_id"] = locality_id
            if existing["pincode"] is None and pincode is not None:
                existing["pincode"] = pincode
            if listing_count:
                existing["listing_count"] += listing_count

    # 1. Live VERIFIED + AVAILABLE listings (authoritative projects + active localities).
    eff_loc = func.coalesce(func.nullif(func.trim(PhysicalProperty.locality_text), ""), Locality.name)
    listing_rows = (
        db.query(
            PropertyListing.id,
            PropertyListing.title,
            PropertyListing.property_type,
            PropertyListing.transaction_type,
            State.id,
            State.name,
            State.code,
            City.id,
            City.name,
            District.id,
            District.name,
            Locality.id,
            eff_loc,
            Postcode.pincode,
            PhysicalProperty.society_name,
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
        .filter(
            PropertyListing.verification_status == "VERIFIED",
            PropertyListing.listing_status == "AVAILABLE",
            PropertyListing.deleted_at.is_(None),
            State.name.isnot(None),
            City.name.isnot(None),
        )
        .order_by(PropertyListing.id.desc())
        .limit(500)
        .all()
    )
    for (
        lid,
        title,
        ptype,
        tx_type,
        st_id,
        st_name,
        st_code,
        city_id,
        city_name,
        dist_id,
        dist_name,
        loc_id,
        loc_name,
        pincode,
        society_name,
    ) in listing_rows:
        sb = _ensure_state_bucket(st_name, int(st_id) if st_id is not None else None, st_code)
        cb = _ensure_city_bucket(
            sb,
            city_name,
            city_id=int(city_id) if city_id is not None else None,
            district=dist_name,
            district_id=int(dist_id) if dist_id is not None else None,
        )
        if loc_name:
            _add_locality(
                cb,
                loc_name,
                locality_id=int(loc_id) if loc_id is not None else None,
                district=dist_name,
                district_id=int(dist_id) if dist_id is not None else None,
                pincode=pincode,
                listing_count=1,
            )
        if lid not in cb["_project_ids"] and len(cb["_projects"]) < project_limit:
            cb["_project_ids"].add(lid)
            cb["_projects"].append({
                "listing_id": int(lid),
                "title": (society_name or "").strip() or title,
                "listing_title": title,
                "property_type": ptype,
                "transaction_type": tx_type,
                "locality": loc_name,
                "city": city_name,
                "district": dist_name,
                "state": st_name,
                "pincode": pincode,
            })

    # 2. Enrich with published AgentLocationGroup master localities (under their real State -> City).
    master_rows = (
        db.query(AgentLocationGroup)
        .filter(
            AgentLocationGroup.is_active.is_(True),
            AgentLocationGroup.state.isnot(None),
            AgentLocationGroup.city.isnot(None),
            AgentLocationGroup.primary_name.isnot(None),
        )
        .order_by(AgentLocationGroup.state.asc(), AgentLocationGroup.city.asc(), AgentLocationGroup.primary_name.asc())
        .limit(1000)
        .all()
    )
    for g in master_rows:
        st_name = _norm_text(g.state)
        city_name = _norm_text(g.city)
        loc_name = _norm_text(g.primary_name)
        if not st_name or not city_name or not loc_name:
            continue
        # Ignore internal test/seed rows.
        if re.match(r"^(?:e2e|seed|test)\b", city_name, re.IGNORECASE) or re.match(r"^(?:e2e|seed|test)\b", loc_name, re.IGNORECASE):
            continue
        sb = _ensure_state_bucket(st_name)
        cb = _ensure_city_bucket(sb, city_name, district=g.district)
        _add_locality(cb, loc_name, district=g.district, pincode=g.pincode, listing_count=0)

    # Sort States by total projects/listings desc then name; Cities & Localities cleanly inside.
    states_out: list[dict[str, Any]] = []
    for sb in states_map.values():
        cities_out: list[dict[str, Any]] = []
        for cb in sb["_cities"].values():
            locs = sorted(
                cb["_localities"].values(),
                key=lambda x: (-x["listing_count"], x["locality"].lower()),
            )[:locality_limit]
            cities_out.append({
                "city_id": cb["city_id"],
                "city": cb["city"],
                "district_id": cb["district_id"],
                "district": cb["district"],
                "state_id": cb["state_id"],
                "state": cb["state"],
                "localities": locs,
                "projects": cb["_projects"][:project_limit],
                "project_count": len(cb["_projects"]),
            })
        cities_out.sort(key=lambda c: (-c["project_count"], -len(c["localities"]), c["city"].lower()))
        if not cities_out:
            continue
        states_out.append({
            "state_id": sb["state_id"],
            "state": sb["state"],
            "state_code": sb["state_code"],
            "cities": cities_out[:city_limit],
            "_score": sum(c["project_count"] for c in cities_out),
        })

    states_out.sort(key=lambda s: (-s["_score"], -len(s["cities"]), s["state"].lower()))
    for s in states_out:
        s.pop("_score", None)
    return {"states": states_out[:state_limit]}
