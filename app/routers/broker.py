"""RESTAMP Agent (role BROKER) foundation routes.

Endpoints (all require an authenticated, active account whose CURRENT role is
BROKER — require_broker reads the role from the DB, never the token):
  GET /broker/profile    — the caller's agent profile
  GET /broker/dashboard  — real counts; unsupported metrics null + listed
  GET /broker/locations  — the caller's covered postcodes (unexpired grants)
  GET /broker/listings   — buyer-visible listings inside the caller's coverage
  GET /broker/listings/{id}         — detail, only inside coverage (402 otherwise)
  GET /broker/listings/{id}/similar — similar listings inside coverage only

Agent plans (any authenticated active account — a buyer becomes an agent by
buying one):
  GET  /broker/plans                — public catalogue of purchasable agent
                                      plans (real checkout uses /payments/*)
  GET  /broker/locality-catalog     — public list of agent-enabled, served
                                      localities (the checkout picker)
  GET  /broker/plan                    — the caller's active agent plan, if any
  POST /broker/plans/{code}/subscribe  — buy a plan for chosen localities
                                         (SIMULATED payment); grants coverage
                                         and switches the role to BROKER
  POST /broker/plan/localities         — add localities to the ACTIVE plan
                                         within its limit; no payment
  POST /broker/trial                   — start the agent free trial with ONE
                                         area (once per account, no payment)

Only the two plan POSTs change coverage; the four agent GETs are read-only and
never create or change coverage, subscriptions, leads or listings. Coverage
grants come from broker_postcode_access_current only (see
services/brokers.py); an agent without grants sees empty results.
Property detail stays on the public GET /buyer/listings/{id}. GETs never
write. GET /broker/scope (users.py) is unchanged.
"""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from .. import schemas
from ..config import DEALER_UNAVAILABLE_MESSAGE, dealer_enabled
from ..db import get_db
from ..deps import ensure_not_own_listing, require_broker
from ..security import ensure_active_user, get_current_user_id
from ..services import agent_plans as agent_plan_svc
from ..services import agent_pricing as agent_pricing_svc
from ..services import brokers as broker_svc
from ..services import contact as contact_svc
from ..services import enquiries as enquiry_svc
from ..services import listings as listing_svc
from ..services import localities as locality_svc
from ..services import rate_limit as rl_svc
from ..models import PhysicalProperty, PropertyListing
from .buyer import ConstructionStatus, Deal, FurnishingType, PropType, Sort

router = APIRouter(prefix="/broker", tags=["broker"])


class AgentPlanSubscribeIn(BaseModel):
    localities: list[str] = Field(default_factory=list, max_length=50)
    group_ids: list[int] = Field(default_factory=list, max_length=50)
    area_ids: list[int] = Field(default_factory=list, max_length=50)
    duration_days: Literal[30, 60] | None = Field(default=None)


def _active_user(db: Session = Depends(get_db), user_id: int = Depends(get_current_user_id)) -> int:
    ensure_active_user(db, user_id)
    return user_id


@router.get("/plan")
def get_agent_plan(db: Session = Depends(get_db), user_id: int = Depends(_active_user)):
    """The caller's active agent plan + covered localities, or has_plan=false.
    Used after login to decide whether to open the agent dashboard."""
    return agent_plan_svc.status_for(db, user_id)


@router.get("/purchased-locations", response_model=schemas.DealerPurchasedLocationsResponse)
def get_dealer_purchased_locations(
    db: Session = Depends(get_db),
    user_id: int = Depends(_active_user),
):
    """The authenticated dealer's active and expired per-PIN location subscriptions."""
    return agent_plan_svc.list_purchased_locations(db, user_id)


@router.get("/purchased-areas")
def get_dealer_purchased_areas(
    db: Session = Depends(get_db),
    user_id: int = Depends(_active_user),
):
    """Deprecated: Area-based dealer subscriptions are retired in favor of PIN-code groups."""
    raise HTTPException(
        status_code=status.HTTP_410_GONE,
        detail="Area-based subscriptions are deprecated. Use /broker/purchased-locations.",
    )


@router.post("/plans/{code}/subscribe")
def subscribe_agent_plan(
    code: str,
    body: AgentPlanSubscribeIn,
    db: Session = Depends(get_db),
    user_id: int = Depends(_active_user),
):
    """Permanently removed: simulated Agent plan purchases are disabled. Pay via CCAvenue."""
    raise HTTPException(
        status_code=status.HTTP_410_GONE,
        detail={
            "code": "PAYMENT_GATEWAY_REQUIRED",
            "message": "Simulated payments have been permanently removed. Pay via CCAvenue checkout.",
        },
    )


@router.post("/trial", response_model=schemas.AgentPlanStatusOut)
def start_agent_trial(
    body: schemas.AgentTrialIn,
    db: Session = Depends(get_db),
    user_id: int = Depends(_active_user),
):
    """Start the agent free trial with one area: unlimited owner numbers,
    properties in that area only. 409 if a plan is active or the trial was
    already used; 410 if PIN group_id is sent; 422 if the area is not served."""
    if not dealer_enabled():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "DEALER_UNAVAILABLE",
                "message": DEALER_UNAVAILABLE_MESSAGE,
            },
        )
    result = agent_plan_svc.start_trial(db, user_id, body.locality, body.group_id, area_id=body.area_id)
    db.commit()
    return result


@router.get("/plans")
def list_agent_plans():
    """Public catalogue of purchasable agent plans (locality coverage,
    price, validity). The free trial is not sold online."""
    if not dealer_enabled():
        return {"items": []}
    return {"items": agent_plan_svc.catalogue()}


@router.get("/pricing")
def get_agent_pin_pricing(db: Session = Depends(get_db)):
    """Public per-PIN pricing configured by admins for 30-day and 60-day durations."""
    if not dealer_enabled():
        return {"currency": "INR", "items": []}
    return {"currency": "INR", "items": agent_pricing_svc.list_pricing(db)}


@router.get("/locality-catalog")
def list_agent_locality_catalog(
    db: Session = Depends(get_db),
    q: str | None = Query(default=None, max_length=255),
):
    """Public catalogue of localities an agent may choose (admin-enabled,
    served): name + pincodes only. Powers the agent plan checkout."""
    items, total = locality_svc.list_catalog(db, q=q, enabled=True, page=1, page_size=500)
    return {
        "items": [
            {"locality_id": i["locality_id"], "name": i["name"], "pincodes": i["pincodes"]}
            for i in items
        ],
        "total": total,
    }


@router.post("/plan/localities", response_model=schemas.AgentPlanLocalitiesOut)
def add_agent_plan_localities(
    body: schemas.AgentLocalitiesIn,
    db: Session = Depends(get_db),
    user_id: int = Depends(_active_user),
):
    """Use the active plan's unused allowance: add localities with no payment;
    the plan's expiry is unchanged. Names resolve to canonical localities or
    aliases (services/localities.py). 409 "No active agent plan"; 422 when
    the plan limit would be exceeded or nothing chosen is usable. Covered
    places are skipped; unknown and admin-disabled names are listed in
    unmatched_localities / unavailable_localities."""
    result = agent_plan_svc.add_localities(db, user_id, body.localities, group_ids=body.group_ids)
    db.commit()
    return result


@router.get("/profile", response_model=schemas.BrokerProfileOut)
def get_broker_profile(db: Session = Depends(get_db), broker_id: int = Depends(require_broker)):
    """The caller's agent profile. Verification and subscription have no
    backend source yet and are listed in ``unavailable``."""
    return broker_svc.get_profile(db, broker_id)


@router.get("/dashboard", response_model=schemas.BrokerDashboardOut)
def get_broker_dashboard(db: Session = Depends(get_db), broker_id: int = Depends(require_broker)):
    """Available-property and covered-location counts from real data; coverage
    limit, subscription, new leads and earnings are null (``unavailable``)."""
    return broker_svc.get_dashboard(db, broker_id)


@router.get("/locations", response_model=schemas.BrokerLocationsResponse)
def list_broker_locations(db: Session = Depends(get_db), broker_id: int = Depends(require_broker)):
    """The caller's own unexpired postcode grants, ordered by pincode."""
    items = broker_svc.list_covered_locations(db, broker_id)
    return schemas.BrokerLocationsResponse(items=items, total=len(items))


@router.get("/listings", response_model=schemas.ListingsResponse)
def list_broker_listings(
    db: Session = Depends(get_db),
    broker_id: int = Depends(require_broker),
    deal: Deal | None = Query(default=None),
    property_type: PropType | None = Query(default=None),
    state: str | None = Query(default=None, max_length=100),
    district: str | None = Query(default=None, max_length=255),
    locality: str | None = Query(default=None, max_length=255),
    pincodes: list[str] | None = Query(default=None),
    pincode: str | None = Query(default=None, max_length=10),
    city: str | None = Query(default=None, max_length=255),
    bedrooms: int | None = Query(default=None, ge=0, le=20),
    bedrooms_min: int | None = Query(default=None, ge=0, le=20),
    min_price_paise: int | None = Query(default=None, ge=0),
    max_price_paise: int | None = Query(default=None, ge=0),
    q: str | None = Query(default=None, max_length=255),
    construction_status: ConstructionStatus | None = Query(default=None),
    furnishing: FurnishingType | None = Query(default=None),
    sort: Sort = Query(default="relevance"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    count_only: bool = Query(default=False),
):
    """Same filters, sorting, paging and visibility as GET /buyer/listings.
    Dealers can browse ALL eligible properties regardless of purchased PINs;
    each card includes `contact_accessible` and `contact_access_reason`
    indicating whether the Dealer has an active entitlement for its PIN."""
    if min_price_paise is not None and max_price_paise is not None and min_price_paise > max_price_paise:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Invalid request")
    requested_pins: list[str] = []
    for raw in pincodes or []:
        for part in str(raw).split(","):
            pin = part.strip()
            if pin:
                requested_pins.append(pin)
    target_postcodes: list[int] | None = None
    if requested_pins:
        target_postcodes = broker_svc.postcode_ids_for_pincodes(db, requested_pins) or [-1]
    cards, total = listing_svc.search_listings(
        db,
        page=page,
        page_size=0 if count_only else page_size,
        postcode_ids=target_postcodes,
        deal=deal,
        property_type=property_type,
        state=state,
        district=district,
        locality=locality,
        city=city,
        pincode=pincode,
        bedrooms=bedrooms,
        bedrooms_min=bedrooms_min,
        min_price_paise=min_price_paise,
        max_price_paise=max_price_paise,
        query=q,
        construction_status=construction_status,
        furnishing=furnishing,
        sort=sort,
    )
    if count_only:
        return schemas.ListingsResponse(items=[], page=page, page_size=page_size, total=total)
    items = listing_svc.attach_media_metadata(db, cards)
    items = listing_svc.attach_own_listing_flags(db, items, viewer_user_id=broker_id)
    items = listing_svc.attach_dealer_contact_access(db, items, broker_id=broker_id)
    return schemas.ListingsResponse(
        items=items,
        page=page,
        page_size=page_size,
        total=total,
    )


@router.get("/listings/{listing_id}", response_model=schemas.ListingDetail)
def get_broker_listing(
    listing_id: int, db: Session = Depends(get_db), broker_id: int = Depends(require_broker)
):
    """Property detail for dealers: all eligible listings are browsable.
    Exact location and contact access are granted only for actively purchased
    PIN groups; unpurchased areas return `contact_accessible=False` and
    `contact_access_reason='AREA_NOT_PURCHASED'`."""
    detail = listing_svc.get_listing_detail(db, listing_id)
    if detail is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    detail["cover_image_url"] = listing_svc.fetch_cover_map(db, [listing_id]).get(listing_id)
    listing_svc.attach_dealer_contact_access_to_detail(db, detail, listing_id, broker_id=broker_id)
    listing_svc.attach_own_listing_flag_to_detail(db, detail, listing_id, viewer_user_id=broker_id)
    if detail.get("contact_accessible"):
        listing_svc.attach_exact_location(db, detail, listing_id)
    else:
        listing_svc.strip_exact_location(detail)
    return detail


@router.get("/listings/{listing_id}/similar", response_model=list[schemas.ListingCard])
def get_broker_similar(
    listing_id: int,
    db: Session = Depends(get_db),
    broker_id: int = Depends(require_broker),
    limit: int = Query(default=5, ge=1, le=5),
):
    """Similar listings for dealers across all eligible areas."""
    cards = listing_svc.find_similar(db, listing_id, limit=limit)
    if cards is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    cards = listing_svc.attach_own_listing_flags(db, cards, viewer_user_id=broker_id)
    return listing_svc.attach_dealer_contact_access(db, cards, broker_id=broker_id)


@router.post("/listings/{listing_id}/contact", response_model=schemas.ListingContactRevealOut)
def reveal_broker_listing_contact(
    request: Request,
    listing_id: int,
    db: Session = Depends(get_db),
    broker_id: int = Depends(require_broker),
):
    """Reveal owner phone number for an authenticated Dealer/Broker only when
    the dealer holds an active, unexpired, non-suspended entitlement for the
    property's PIN group. Never consumes Buyer credits."""
    rl_svc.comm_limit(db, "listing_contact", broker_id, request)
    owner_id, owner_phone = contact_svc.find_owner(db, listing_id)
    ensure_not_own_listing(owner_id, broker_id)
    owner_name = listing_svc._safe_owner_name(db, owner_id)
    posted_as = contact_svc.listing_posted_as(db, listing_id)
    agent_plan_svc.ensure_listing_in_plan(db, broker_id, listing_id)
    phone, _audit = contact_svc.reveal_contact(db, broker_id, listing_id)
    enquiry_svc.create_enquiry(db, broker_id, listing_id, None, source_role="BROKER")
    db.commit()
    return schemas.ListingContactRevealOut(
        phone=phone,
        owner_name=owner_name,
        posted_as=posted_as,
        unlock_status="DEALER_AREA",
    )
