"""Owner property-location proxy: Google Places search, place details and
reverse geocoding through the server (app/services/google_places.py).

Why a proxy: the Google key stays server-side (a key bundled in the app is
public and cannot be app-restricted for Places web-service calls), and every
call is authenticated + rate limited per user and per IP.

Access: listing posters only (require_poster — OWNER, or a Dealer in BROKER
mode), the same audience that can create/edit listings. Guests and buyers
never reach Google through RESTAMP.

Errors (static details, nothing from Google is forwarded):
- 422 "Invalid request"              bad query / place id / coordinates
- 404 "Not found"                    place has no usable location
- 429 rate limit (Retry-After)
- 502 "Location service error"       Google unreachable / refused
- 503 "Location service unavailable" server key not configured
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy.orm import Session

from .. import schemas
from ..db import get_db
from ..deps import require_poster
from ..services import google_places as places_svc
from ..services import rate_limit as rl_svc

router = APIRouter(prefix="/owner/places", tags=["owner-places"])


def _call(fn, *args):
    try:
        return fn(*args)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Invalid request")
    except places_svc.PlacesUnavailable:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Location service unavailable")
    except places_svc.PlacesUpstreamError:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="Location service error")


@router.get("/autocomplete", response_model=schemas.PlaceSuggestionsResponse)
def autocomplete(
    request: Request,
    q: str = Query(min_length=places_svc.QUERY_MIN, max_length=places_svc.QUERY_MAX),
    session_token: str | None = Query(default=None, max_length=64),
    db: Session = Depends(get_db),
    user_id: int = Depends(require_poster),
):
    """India-only Google Places suggestions for the typed address/locality."""
    # Rate limit FIRST (it commits the session; nothing else is pending).
    rl_svc.places_limit(db, "places_autocomplete", user_id, request)
    return {"items": _call(places_svc.autocomplete, q, session_token)}


@router.get("/states", response_model=schemas.PlaceStateSuggestionsResponse)
def autocomplete_states(
    request: Request,
    q: str = Query(min_length=1, max_length=places_svc.QUERY_MAX),
    session_token: str | None = Query(default=None, max_length=64),
    db: Session = Depends(get_db),
    user_id: int = Depends(require_poster),
):
    """India-only Google Places State/UT autocomplete merged with canonical state IDs/codes."""
    from ..models.locations import State

    rl_svc.places_limit(db, "places_autocomplete", user_id, request)
    items = _call(places_svc.autocomplete_states, q, session_token)
    by_name = {
        s.name.strip().lower(): s
        for s in db.query(State).all()
    }
    for item in items:
        row = by_name.get(item["name"].strip().lower())
        if row is not None:
            item["id"] = int(row.id)
            item["name"] = row.name
            item["state_code"] = row.code
    return {"items": items}


@router.get("/districts", response_model=schemas.PlaceDistrictSuggestionsResponse)
def autocomplete_districts(
    request: Request,
    state: str = Query(min_length=1, max_length=100),
    q: str = Query(min_length=1, max_length=places_svc.QUERY_MAX),
    session_token: str | None = Query(default=None, max_length=64),
    db: Session = Depends(get_db),
    user_id: int = Depends(require_poster),
):
    """Google Places District/Region suggestions restricted strictly to `state`."""
    rl_svc.places_limit(db, "places_autocomplete", user_id, request)
    return {"items": _call(places_svc.autocomplete_districts, state, q, session_token)}


@router.get("/reverse-geocode", response_model=schemas.PlaceLocationOut)
def reverse_geocode(
    request: Request,
    latitude: float = Query(ge=-90, le=90),
    longitude: float = Query(ge=-180, le=180),
    db: Session = Depends(get_db),
    user_id: int = Depends(require_poster),
):
    """Address for a moved pin. Returns the requested coordinates; address and
    place id are null when Google has no result (never the previous place's)."""
    rl_svc.places_limit(db, "places_reverse_geocode", user_id, request)
    return _call(places_svc.reverse_geocode, latitude, longitude)


@router.get("/{place_id}", response_model=schemas.PlaceLocationOut)
def place_details(
    place_id: str,
    request: Request,
    session_token: str | None = Query(default=None, max_length=64),
    db: Session = Depends(get_db),
    user_id: int = Depends(require_poster),
):
    """Coordinates + formatted address for a selected suggestion."""
    rl_svc.places_limit(db, "places_details", user_id, request)
    result = _call(places_svc.place_location, place_id, session_token)
    if result is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    return result
