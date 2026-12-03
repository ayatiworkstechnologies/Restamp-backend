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

from sqlalchemy import case, func, not_
from sqlalchemy.orm import Session

from ..models.locations import City, District, Locality, Postcode, State, Taluk, Village
from .listings import escape_like_term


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
    query = _clean_user_facing_district_filter(
        db.query(District.id, District.name, City.id, City.name, City.state_id)
        .join(City, District.city_id == City.id)
        .filter(City.state_id == state_id)
    )
    cond, rank = _contains(District.name, q)
    if cond is not None:
        query = query.filter(cond).order_by(rank, District.name, District.id)
    else:
        query = query.order_by(District.name, District.id)
    return [
        {"id": int(r[0]), "name": r[1], "city_id": int(r[2]), "city": r[3], "state_id": int(r[4])}
        for r in query.limit(limit).all()
    ]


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
