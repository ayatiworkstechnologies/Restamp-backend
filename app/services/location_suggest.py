"""Hierarchical location autocomplete over the existing location chain.

states -> cities -> districts -> taluks -> villages -> localities -> postcodes

Every level below State is strictly scoped by its parent's database id, so a
suggestion can never come from another state or district (two "Aurangabad"
districts in Maharashtra and Bihar stay apart). Read-only: nothing here writes,
seeds or reshapes the location master; it only reads rows that already exist
(the Chennai master, earlier listings). Values not in the database can still be
typed by the owner; the create/update path validates them (state <-> PIN
region, existing PIN <-> state) and builds the chain as before.

Matching is case-insensitive "contains" with LIKE specials escaped; names that
start with the query rank first.
"""
from __future__ import annotations

import re

from sqlalchemy import case, func, not_
from sqlalchemy.orm import Session

from ..models.locations import City, District, Locality, Postcode, State, Taluk, Village
from ..models.location_master import AgentLocationGroup, DistrictMaster, LocationMasterRecord
from .listings import escape_like_term


def _district_key(value: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


def resolve_state_id(db: Session, state: str | None) -> int | None:
    term = " ".join(str(state or "").split()).strip()
    if not term:
        return None
    low = term.lower()
    row = (
        db.query(State.id)
        .filter((func.lower(State.name) == low) | (func.lower(State.code) == low))
        .first()
    )
    return int(row[0]) if row else None


def _clean_user_facing_district_filter(query):
    """Exclude leaked internal test/seed district rows while leaving DB rows untouched."""
    return query.filter(
        not_(func.lower(District.name).like("e2e%")),
        not_(func.lower(District.name).like("seed %")),
        not_(func.lower(City.name).like("seed %")),
    )


def _contains(column, q: str | None):
    term = (q or "").strip().lower()
    if not term:
        return None, None
    esc = escape_like_term(term)
    return func.lower(column).like(f"%{esc}%", escape="\\"), case(
        (func.lower(column).like(f"{esc}%", escape="\\"), 0), else_=1
    )


def list_states(db: Session, q: str | None = None) -> list[dict]:
    query = db.query(State.id, State.name, State.code)
    term = (q or "").strip().lower()
    if term:
        esc = escape_like_term(term)
        query = query.filter(
            func.lower(State.name).like(f"%{esc}%", escape="\\") | (func.lower(State.code) == term)
        ).order_by(
            case((func.lower(State.name).like(f"{esc}%", escape="\\"), 0), else_=1), State.name
        )
    else:
        query = query.order_by(State.name)
    return [{"id": int(r[0]), "name": r[1], "code": r[2]} for r in query.all()]


def list_districts(db: Session, state_id: int, q: str | None, limit: int) -> list[dict]:
    """Districts for ONE state from location chain + India DistrictMaster + Location Master."""
    state_row = db.query(State.id, State.name).filter(State.id == state_id).first()
    if state_row is None:
        return []
    state_name = state_row[1]
    term = " ".join(str(q or "").split()).strip().lower()
    by_key: dict[str, dict] = {}

    # 1. Location chain districts (linked to existing cities/listings)
    chain_q = _clean_user_facing_district_filter(
        db.query(District.id, District.name, City.id, City.name, City.state_id)
        .join(City, District.city_id == City.id)
        .filter(City.state_id == state_id)
    )
    cond, rank = _contains(District.name, q)
    if cond is not None:
        chain_q = chain_q.filter(cond).order_by(rank, District.name, District.id)
    else:
        chain_q = chain_q.order_by(District.name, District.id)
    for did, dname, cid, cname, sid in chain_q.limit(limit * 2).all():
        key = _district_key(dname)
        if not key or key in by_key:
            continue
        by_key[key] = {
            "id": int(did),
            "name": dname,
            "city_id": int(cid),
            "city": cname,
            "state_id": int(sid),
            "state": state_name,
        }

    # 2. India DistrictMaster (all ~763 LGD districts across 36 states/UTs)
    dm_q = db.query(DistrictMaster.id, DistrictMaster.name, DistrictMaster.state_id).filter(
        DistrictMaster.state_id == state_id,
        DistrictMaster.is_active.is_(True),
    )
    dm_cond, dm_rank = _contains(DistrictMaster.name, q)
    if dm_cond is not None:
        dm_q = dm_q.filter(dm_cond).order_by(dm_rank, DistrictMaster.name, DistrictMaster.id)
    else:
        dm_q = dm_q.order_by(DistrictMaster.name, DistrictMaster.id)
    for dm_id, dm_name, dm_sid in dm_q.limit(limit * 2).all():
        key = _district_key(dm_name)
        if not key or key in by_key:
            continue
        by_key[key] = {
            "id": int(dm_id),
            "name": dm_name,
            "city_id": None,
            "city": None,
            "state_id": int(dm_sid),
            "state": state_name,
        }

    # 3. Published Location Master districts recorded under this state
    s_low = state_name.strip().lower()
    for model in (AgentLocationGroup, LocationMasterRecord):
        lm_q = db.query(model.id, model.district, model.city).filter(
            func.lower(func.trim(model.state)) == s_low,
            model.is_active.is_(True),
        )
        lm_cond, _ = _contains(model.district, q)
        if lm_cond is not None:
            lm_q = lm_q.filter(lm_cond)
        for row_id, dist_name, city_name in lm_q.limit(limit * 2).all():
            clean_dist = " ".join(str(dist_name or "").split()).strip()
            if not clean_dist or clean_dist.lower().startswith(("e2e", "seed ")):
                continue
            key = _district_key(clean_dist)
            if not key or key in by_key:
                continue
            by_key[key] = {
                "id": int(row_id),
                "name": clean_dist,
                "city_id": None,
                "city": city_name,
                "state_id": int(state_id),
                "state": state_name,
            }

    items = list(by_key.values())
    if term:
        items.sort(key=lambda item: (0 if item["name"].lower().startswith(term) else 1, item["name"].lower()))
    else:
        items.sort(key=lambda item: item["name"].lower())
    return items[:limit]


def list_localities(db: Session, district_id: int, q: str | None, limit: int) -> list[dict]:
    query = (
        db.query(Locality.id, Locality.name)
        .join(Village, Locality.village_id == Village.id)
        .join(Taluk, Village.taluk_id == Taluk.id)
        .filter(Taluk.district_id == district_id)
        .filter(Locality.id.in_(db.query(Postcode.locality_id)))
    )
    cond, rank = _contains(Locality.name, q)
    if cond is not None:
        query = query.filter(cond).order_by(rank, Locality.name, Locality.id)
    else:
        query = query.order_by(Locality.name, Locality.id)
    rows = query.limit(limit).all()
    ids = [int(r[0]) for r in rows]
    pins: dict[int, list[str]] = {}
    if ids:  # one batched query, never N+1
        for loc_id, pin in (
            db.query(Postcode.locality_id, Postcode.pincode)
            .filter(Postcode.locality_id.in_(ids))
            .order_by(Postcode.pincode)
            .all()
        ):
            pins.setdefault(int(loc_id), []).append(pin)
    return [
        {"id": int(r[0]), "name": r[1], "district_id": district_id, "pincodes": pins.get(int(r[0]), [])}
        for r in rows
    ]


def list_pincodes(
    db: Session,
    q: str | None,
    limit: int,
    district_id: int | None = None,
    locality_id: int | None = None,
    state_id: int | None = None,
) -> list[dict]:
    """PINs under the selected district (optionally one locality) or, when
    only a state is known, under that state. q is a digit prefix."""
    query = (
        db.query(Postcode.id, Postcode.pincode, Locality.id, Locality.name, District.id, District.name)
        .join(Locality, Postcode.locality_id == Locality.id)
        .join(Village, Locality.village_id == Village.id)
        .join(Taluk, Village.taluk_id == Taluk.id)
        .join(District, Taluk.district_id == District.id)
    )
    if district_id is not None:
        query = query.filter(District.id == district_id)
    if locality_id is not None:
        query = query.filter(Locality.id == locality_id)
    if state_id is not None:
        query = query.join(City, District.city_id == City.id).filter(City.state_id == state_id)
    term = "".join(ch for ch in (q or "") if ch.isdigit())
    if term:
        query = query.filter(Postcode.pincode.like(f"{term}%"))
    rows = query.order_by(Postcode.pincode).limit(limit).all()
    return [
        {"id": int(r[0]), "pincode": r[1], "locality_id": int(r[2]), "locality": r[3],
         "district_id": int(r[4]), "district": r[5]}
        for r in rows
    ]
