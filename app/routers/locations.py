"""Public location data shared by the RESTAMP app and website.

  GET /locations/states?q=                      states/UTs (partial name match)
  GET /locations/districts?state_id=&q=         districts of ONE state
  GET /locations/localities?district_id=&q=     localities (+PINs) of ONE district
  GET /locations/pincodes?district_id=|state_id=&locality_id=&q=
                                                PINs of the selected location

  GET /locations/agent-groups?q=&zone=   agent location options: exactly one
                                         per PIN code, from the published
                                         Agent Location Master workbook.

Both clients use this one endpoint, so they always show the same options.
New admin additions appear here as soon as they are published (no app
release needed).
"""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func
from sqlalchemy.orm import Session

from .. import schemas
from ..db import get_db
from ..models import City, District, Locality, PhysicalProperty, Postcode, PropertyListing, State, Taluk, Village
from ..security import get_optional_user_id
from ..services import agent_plans as agent_plan_svc
from ..services import location_master as location_master_svc
from ..services import location_suggest as suggest_svc

router = APIRouter(prefix="/locations", tags=["locations"])


@router.get("/states", response_model=schemas.StateOptionsOut)
def list_indian_states(
    db: Session = Depends(get_db),
    q: str | None = Query(default=None, max_length=100),
):
    """All seeded Indian states and union territories (28 + 8) for Pan-India
    location selection. Optional ``q``: case-insensitive partial name (or an
    exact code); names starting with ``q`` come first ("tamil" -> Tamil Nadu)."""
    return {"items": suggest_svc.list_states(db, q)}


@router.get("/districts", response_model=schemas.DistrictOptionsOut)
def list_districts(
    state_id: int = Query(ge=1),
    q: str | None = Query(default=None, max_length=100),
    limit: int = Query(default=20, ge=1, le=50),
    db: Session = Depends(get_db),
):
    """Districts recorded under ``state_id`` only (never another state's)."""
    return {"items": suggest_svc.list_districts(db, state_id, q, limit)}


@router.get("/localities", response_model=schemas.LocalityOptionsOut)
def list_localities(
    district_id: int = Query(ge=1),
    q: str | None = Query(default=None, max_length=100),
    limit: int = Query(default=20, ge=1, le=50),
    db: Session = Depends(get_db),
):
    """Localities (with their PIN codes) under ``district_id`` only."""
    return {"items": suggest_svc.list_localities(db, district_id, q, limit)}


@router.get("/pincodes", response_model=schemas.PincodeOptionsOut)
def list_pincodes(
    district_id: int | None = Query(default=None, ge=1),
    locality_id: int | None = Query(default=None, ge=1),
    state_id: int | None = Query(default=None, ge=1),
    q: str | None = Query(default=None, max_length=6),
    limit: int = Query(default=20, ge=1, le=50),
    db: Session = Depends(get_db),
):
    """PIN codes of the selected location: under ``district_id`` (optionally
    narrowed to ``locality_id``) or, when no district is known, ``state_id``.
    ``q`` is a digit prefix. A parent is required: unscoped PIN search would
    suggest PINs from other states."""
    if district_id is None and state_id is None:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                            detail="district_id or state_id is required")
    return {"items": suggest_svc.list_pincodes(
        db, q, limit, district_id=district_id, locality_id=locality_id, state_id=state_id)}


@router.get("/discovery-options")
def buyer_discovery_options(
    db: Session = Depends(get_db),
    state: str | None = Query(default=None, max_length=100),
    district: str | None = Query(default=None, max_length=255),
    city: str | None = Query(default=None, max_length=255),
):
    """Public Pan-India geographical filter options derived from live verified listings."""
    effective_locality = func.coalesce(
        func.nullif(func.trim(PhysicalProperty.locality_text), ""),
        Locality.name,
    )
    q = (
        db.query(
            State.name.label("state"),
            State.code.label("state_code"),
            District.name.label("district"),
            City.name.label("city"),
            effective_locality.label("locality"),
            Postcode.pincode.label("pincode"),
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
        )
    )
    if state and state.strip():
        st = state.strip()
        q = q.filter((func.lower(State.name) == st.lower()) | (func.lower(State.code) == st.lower()))
    if district and district.strip():
        q = q.filter(func.lower(District.name) == district.strip().lower())
    if city and city.strip():
        q = q.filter(func.lower(City.name) == city.strip().lower())

    rows = q.distinct().all()
    states = sorted({r.state for r in rows if r.state})
    districts = sorted({r.district for r in rows if r.district})
    cities = sorted({r.city for r in rows if r.city})
    localities = sorted({r.locality for r in rows if r.locality})
    pincodes = sorted({r.pincode for r in rows if r.pincode})
    return {
        "states": states,
        "districts": districts,
        "cities": cities,
        "localities": localities,
        "pincodes": pincodes,
    }


@router.get("/agent-groups")
def agent_location_groups(
    db: Session = Depends(get_db),
    q: str | None = Query(default=None, max_length=100),
    zone: Literal["North Chennai", "Central Chennai", "South Chennai"] | None = Query(default=None),
    include_status: bool = Query(default=False),
    user_id: int | None = Depends(get_optional_user_id),
):
    data = location_master_svc.list_groups(db, q=q, zone=zone)
    if include_status and user_id is not None:
        data["items"] = agent_plan_svc.attach_location_availability(db, user_id, data["items"])
    return data
