"""Public location data shared by the RESTAMP app and website.

  GET /locations/states?q=                      states/UTs (partial name match)
  GET /locations/districts?state_id=&q=         districts of ONE state
  GET /locations/localities?district_id=&q=     localities (+PINs) of ONE district
  GET /locations/pincodes?district_id=|state_id=&locality_id=&q=
                                                PINs of the selected location

  GET /locations/agent-groups?q=&state=&district=   Dealer PIN options: one
                                         per PIN code in an Admin-live district,
                                         from the published Location Master.

Both clients use this one endpoint, so they always show the same options.
New admin additions appear here as soon as they are published (no app
release needed).
"""
from __future__ import annotations


from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import func
from sqlalchemy.orm import Session

from .. import schemas
from ..db import get_db
from ..models import City, District, Locality, PhysicalProperty, Postcode, PropertyListing, State, Taluk, Village
from ..security import ensure_active_user, get_current_user_id, get_optional_user_id
from ..services import agent_plans as agent_plan_svc
from ..services import google_places as places_svc
from ..services import location_master as location_master_svc
from ..services import location_resolution as location_resolve_svc
from ..services import location_suggest as suggest_svc
from ..services import rate_limit as rl_svc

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
    state_id: int | None = Query(default=None, ge=1),
    state: str | None = Query(default=None, max_length=100),
    q: str | None = Query(default=None, max_length=100),
    limit: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
):
    """Districts recorded under ``state_id`` (or ``state`` name/code) only."""
    resolved_id = state_id
    if resolved_id is None and state and state.strip():
        resolved_id = suggest_svc.resolve_state_id(db, state)
        if resolved_id is None:
            return {"items": []}
    if resolved_id is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="state_id or state is required",
        )
    return {"items": suggest_svc.list_districts(db, resolved_id, q, limit)}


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


@router.get("/hierarchy")
def location_hierarchy(
    db: Session = Depends(get_db),
    state_limit: int = Query(default=12, ge=1, le=36),
    city_limit: int = Query(default=8, ge=1, le=20),
    locality_limit: int = Query(default=12, ge=1, le=30),
    project_limit: int = Query(default=6, ge=1, le=20),
):
    """Public dynamic State -> City -> Localities & Projects hierarchy.

    Built from actual verified listings and published location master records.
    Localities remain strictly nested beneath their parent State -> City, and
    projects reflect only real available listings.
    """
    return location_resolve_svc.get_location_hierarchy(
        db,
        state_limit=state_limit,
        city_limit=city_limit,
        locality_limit=locality_limit,
        project_limit=project_limit,
    )


@router.get("/agent-groups")
def agent_location_groups(
    db: Session = Depends(get_db),
    q: str | None = Query(default=None, max_length=100),
    district: str | None = Query(default=None, max_length=100),
    state: str | None = Query(default=None, max_length=100),
    include_status: bool = Query(default=False),
    user_id: int | None = Depends(get_optional_user_id),
):
    """THE Dealer PIN catalogue (website and app): one item per purchasable
    PIN in a district Admin has made live, plus ``states`` (state ->
    district grouping for filters). The retired Chennai ``zone`` filter is no
    longer accepted. Purchases are re-checked server-side at checkout and
    activation (location_master.resolve_group_ids)."""
    data = location_master_svc.list_groups(db, q=q, district=district, state=state)
    if include_status and user_id is not None:
        data["items"] = agent_plan_svc.attach_location_availability(db, user_id, data["items"])
    return data


@router.get("/dealer-areas")
def dealer_areas(
    db: Session = Depends(get_db),
    q: str | None = Query(default=None, max_length=100),
    state: str | None = Query(default=None, max_length=100),
    district: str | None = Query(default=None, max_length=100),
    include_status: bool = Query(default=False),
    user_id: int | None = Depends(get_optional_user_id),
):
    """Deprecated: Area-based dealer purchases are retired in favor of PIN-code groups."""
    raise HTTPException(
        status_code=status.HTTP_410_GONE,
        detail="Area-based dealer purchases are deprecated. Use /locations/agent-groups to select PIN-code groups.",
    )


def _places_call(fn, *args):
    try:
        return fn(*args)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Invalid request")
    except places_svc.PlacesUnavailable:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Location service unavailable")
    except places_svc.PlacesUpstreamError:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="Location service error")


def _active_user(db: Session = Depends(get_db), user_id: int = Depends(get_current_user_id)) -> int:
    ensure_active_user(db, user_id)
    return user_id


@router.get("/places/autocomplete", response_model=schemas.PlaceSuggestionsResponse)
def locations_places_autocomplete(
    request: Request,
    q: str = Query(min_length=places_svc.QUERY_MIN, max_length=places_svc.QUERY_MAX),
    session_token: str | None = Query(default=None, max_length=64),
    db: Session = Depends(get_db),
    user_id: int = Depends(_active_user),
):
    """Authenticated Google Places autocomplete proxy for active users (server key stays private)."""
    rl_svc.places_limit(db, "places_autocomplete", user_id, request)
    return {"items": _places_call(places_svc.autocomplete, q, session_token)}


@router.get("/places/reverse-geocode", response_model=schemas.PlaceLocationOut)
def locations_places_reverse_geocode(
    request: Request,
    latitude: float = Query(ge=-90, le=90),
    longitude: float = Query(ge=-180, le=180),
    db: Session = Depends(get_db),
    user_id: int = Depends(_active_user),
):
    rl_svc.places_limit(db, "places_reverse_geocode", user_id, request)
    return _places_call(places_svc.reverse_geocode, latitude, longitude)


@router.get("/places/{place_id}", response_model=schemas.PlaceLocationOut)
def locations_places_details(
    place_id: str,
    request: Request,
    session_token: str | None = Query(default=None, max_length=64),
    db: Session = Depends(get_db),
    user_id: int = Depends(_active_user),
):
    rl_svc.places_limit(db, "places_details", user_id, request)
    result = _places_call(places_svc.place_location, place_id, session_token)
    if result is None:
        # place_location returns None when Google has no usable coordinates.
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    return result


@router.get("/search/autocomplete", response_model=schemas.LocationAutocompleteResponse)
def search_locations_autocomplete(
    request: Request,
    q: str = Query(min_length=places_svc.QUERY_MIN, max_length=places_svc.QUERY_MAX),
    session_token: str | None = Query(default=None, max_length=64),
    state: str | None = Query(default=None, max_length=100),
    district: str | None = Query(default=None, max_length=255),
    limit: int = Query(default=8, ge=1, le=12),
    db: Session = Depends(get_db),
    user_id: int | None = Depends(get_optional_user_id),
):
    """Public Pan-India location autocomplete (Google Places API (New) + Restamp DB masters).

    Shared by Website and Mobile App for both guests and signed-in users.
    The Google Maps server API key stays strictly server-side.
    """
    rl_svc.search_suggest_limit(db, request, user_id=user_id)
    return location_resolve_svc.autocomplete_locations(
        db,
        q,
        session_token=session_token,
        state=state,
        district=district,
        limit=limit,
    )


@router.post("/resolve", response_model=schemas.LocationResolveOut)
def resolve_location_post(
    request: Request,
    body: schemas.LocationResolveRequest,
    db: Session = Depends(get_db),
    user_id: int | None = Depends(get_optional_user_id),
):
    """Public centralized location-resolution endpoint shared by Website and Mobile App."""
    rl_svc.search_suggest_limit(db, request, user_id=user_id)
    return location_resolve_svc.resolve_location(
        db,
        place_id=body.place_id,
        session_token=body.session_token,
        query=body.query,
        state=body.state,
        district=body.district,
        city=body.city,
        locality=body.locality,
        sub_locality=body.sub_locality,
        pincode=body.pincode,
        label=body.label,
        formatted_address=body.formatted_address,
        latitude=body.latitude,
        longitude=body.longitude,
        use_google_for_query=body.use_google_for_query,
    )


@router.get("/resolve", response_model=schemas.LocationResolveOut)
def resolve_location_get(
    request: Request,
    place_id: str | None = Query(default=None, max_length=255),
    session_token: str | None = Query(default=None, max_length=64),
    q: str | None = Query(default=None, max_length=200),
    state: str | None = Query(default=None, max_length=100),
    district: str | None = Query(default=None, max_length=255),
    city: str | None = Query(default=None, max_length=255),
    locality: str | None = Query(default=None, max_length=255),
    pincode: str | None = Query(default=None, max_length=12),
    use_google: bool = Query(default=False),
    db: Session = Depends(get_db),
    user_id: int | None = Depends(get_optional_user_id),
):
    """GET variant of /locations/resolve for direct URL/SSR location resolution."""
    rl_svc.search_suggest_limit(db, request, user_id=user_id)
    return location_resolve_svc.resolve_location(
        db,
        place_id=place_id,
        session_token=session_token,
        query=q,
        state=state,
        district=district,
        city=city,
        locality=locality,
        pincode=pincode,
        use_google_for_query=use_google,
    )
