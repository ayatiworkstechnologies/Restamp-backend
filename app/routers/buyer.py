"""RESTAMP Buyer V1 — discovery/detail/similar + contact + enquiries + saved (6B-1..6),
visits, viewed history and call-button events."""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from .. import schemas
from ..db import get_db
from ..deps import (
    ensure_buyer_action_mode,
    ensure_not_own_listing,
    require_buyer,
    require_buyer_action_mode,
    require_buyer_or_agent,
)
from ..security import ensure_active_user, get_current_user_id, get_optional_user_id
from ..services import listings as listing_svc
from ..services import call_events as call_svc
from ..services import buyer_plans as plan_svc
from ..services import contact as contact_svc
from ..services import contact_credits as credit_svc
from ..services import enquiries as enquiry_svc
from ..services import saved as saved_svc
from ..services import visits as visit_svc
from ..services import viewed as viewed_svc
from ..services import users_roles
from ..services import agent_plans as agent_plan_svc
from ..services import rate_limit as rl_svc
from ..services import brokers as broker_svc

router = APIRouter(prefix="/buyer", tags=["buyer"])


def _dealer_scope(db: Session, user_id: int | None) -> list[int] | None:
    """Postcode ids a caller in Dealer (BROKER) mode may browse, else None.

    Guests and Buyer/Owner-mode accounts keep the unrestricted public catalog
    (None). A Dealer-mode account sees ONLY postcodes of its active, unexpired
    purchased PIN groups (brokers.area_postcode_ids, the same server-side rule
    as /broker/listings); no coverage -> [] -> empty results, never "all"."""
    if user_id is None or users_roles.get_current_role(db, user_id) != "BROKER":
        return None
    return broker_svc.area_postcode_ids(db, user_id)


def _agent_area_gate(db: Session, user_id: int, listing_id: int) -> str | None:
    """Agents (BROKER) may act only on listings inside their plan's areas
    (free trial: one area) -> 402 AGENT_AREA_NOT_IN_PLAN otherwise. Buyers
    are never area-restricted. Returns the BUYER-ACTIVITY role recorded on
    leads/visits/call taps: "BROKER" in agent mode, otherwise "BUYER" — an
    account in OWNER mode acting as a buyer is recorded as a buyer, never as
    "OWNER" (buyer capability is mode-independent)."""
    role = users_roles.get_current_role(db, user_id)
    if role == "BROKER":
        agent_plan_svc.ensure_listing_in_plan(db, user_id, listing_id)
        return "BROKER"
    return "BUYER"

Deal = Literal["BUY", "RESALE", "RENT", "LEASE"]
PropType = Literal[
    "APARTMENT",
    "VILLA",
    "HOUSE",
    "HOME",
    "HOME_VILLA",
    "BUILDER_FLOOR",
    "STUDIO_APARTMENT",
    "COMMERCIAL",
    "PLOT",
    "LAND",
    "AGRICULTURAL_LAND",
]
ConstructionStatus = Literal["READY_TO_MOVE", "UNDER_CONSTRUCTION", "NEW_LAUNCH"]
FurnishingType = Literal["FURNISHED", "SEMI_FURNISHED", "UNFURNISHED"]
Sort = Literal["relevance", "price_asc", "price_desc", "area_asc", "area_desc"]


@router.get("/search/suggestions", response_model=schemas.SearchSuggestionsResponse)
def search_autocomplete_suggestions(
    request: Request,
    q: str = Query(min_length=1, max_length=120),
    deal: Deal | None = Query(default=None),
    state: str | None = Query(default=None, max_length=100),
    district: str | None = Query(default=None, max_length=255),
    limit: int = Query(default=10, ge=1, le=20),
    db: Session = Depends(get_db),
    user_id: int | None = Depends(get_optional_user_id),
):
    """Live pan-India search autocomplete for property types, BHK, amenities, locations, and listings."""
    rl_svc.search_suggest_limit(db, request, user_id=user_id)
    return {
        "suggestions": listing_svc.search_suggestions(
            db,
            q,
            deal=deal,
            state=state,
            district=district,
            limit=limit,
        )
    }


@router.get("/listings", response_model=schemas.ListingsResponse)
def list_listings(
    db: Session = Depends(get_db),
    deal: Deal | None = Query(default=None),
    property_type: PropType | None = Query(default=None),
    state: str | None = Query(default=None, max_length=100),
    district: str | None = Query(default=None, max_length=255),
    locality: str | None = Query(default=None, max_length=255),
    city: str | None = Query(default=None, max_length=255),
    pincode: str | None = Query(default=None, max_length=10),
    state_id: int | None = Query(default=None, ge=1),
    district_id: int | None = Query(default=None, ge=1),
    city_id: int | None = Query(default=None, ge=1),
    locality_id: int | None = Query(default=None, ge=1),
    bedrooms: int | None = Query(default=None, ge=0, le=20),
    bedrooms_min: int | None = Query(default=None, ge=0, le=20),
    min_price_paise: int | None = Query(default=None, ge=0),
    max_price_paise: int | None = Query(default=None, ge=0),
    q: str | None = Query(default=None, max_length=255),
    construction_status: ConstructionStatus | None = Query(default=None),
    furnishing: FurnishingType | None = Query(default=None),
    sort: Sort = Query(default="relevance"),
    near_lat: float | None = Query(default=None, ge=-90, le=90),
    near_lng: float | None = Query(default=None, ge=-180, le=180),
    radius_km: float | None = Query(default=None, gt=0, le=5000),
    expand_radius: bool = Query(default=False),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    count_only: bool = Query(default=False),
    user_id: int | None = Depends(get_optional_user_id),
):
    """Public catalog for guests, buyers, and dealers. Dealers browse all
    eligible properties regardless of purchased PINs, with `contact_accessible`
    and `contact_access_reason` annotated per card."""
    if min_price_paise is not None and max_price_paise is not None and min_price_paise > max_price_paise:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Invalid request")
    if (near_lat is None) != (near_lng is None):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Both near_lat and near_lng are required for nearby recommendations.",
        )
    filter_kwargs = dict(
        deal=deal,
        property_type=property_type,
        state=state,
        district=district,
        locality=locality,
        city=city,
        pincode=pincode,
        state_id=state_id,
        district_id=district_id,
        city_id=city_id,
        locality_id=locality_id,
        bedrooms=bedrooms,
        bedrooms_min=bedrooms_min,
        min_price_paise=min_price_paise,
        max_price_paise=max_price_paise,
        query=q,
        construction_status=construction_status,
        furnishing=furnishing,
    )
    if near_lat is not None and near_lng is not None:
        cards, total = listing_svc.search_nearby_recommendations(
            db,
            near_lat=near_lat,
            near_lng=near_lng,
            page=page,
            page_size=0 if count_only else page_size,
            radius_km=radius_km,
            expand_radius=expand_radius,
            postcode_ids=None,
            **filter_kwargs,
        )
    else:
        cards, total = listing_svc.search_listings(
            db,
            page=page,
            page_size=0 if count_only else page_size,
            postcode_ids=None,
            sort=sort,
            **filter_kwargs,
        )
    if count_only:
        return schemas.ListingsResponse(items=[], page=page, page_size=page_size, total=total)
    items = listing_svc.attach_media_metadata(db, cards)
    if user_id is not None:
        items = listing_svc.attach_own_listing_flags(db, items, viewer_user_id=user_id)
    if user_id is not None and users_roles.get_current_role(db, user_id) == "BROKER":
        items = listing_svc.attach_dealer_contact_access(db, items, broker_id=user_id)
    return schemas.ListingsResponse(
        items=items,
        page=page,
        page_size=page_size,
        total=total,
    )


@router.get("/listings/{listing_id}", response_model=schemas.ListingDetail)
def get_listing(
    listing_id: int,
    db: Session = Depends(get_db),
    user_id: int | None = Depends(get_optional_user_id),
):
    """Public listing detail. Guests (no Authorization header) never receive
    the exact location (latitude/longitude/place id/formatted address are
    null). A signed-in account (buyer capability) receives it; an agent in
    BROKER mode receives it only for listings inside their plan area — the
    detail itself stays readable (no new 402) so this endpoint's existing
    behaviour is unchanged. A presented-but-invalid token is 401 (fail
    closed, see get_optional_user_id), never downgraded to guest."""
    detail = listing_svc.get_listing_detail(db, listing_id)
    if detail is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    covers = listing_svc.fetch_cover_map(db, [listing_id])
    detail["cover_image_url"] = covers.get(listing_id)
    listing_svc.strip_exact_location(detail)
    if user_id is not None and _may_see_exact_location(db, user_id, listing_id):
        listing_svc.attach_exact_location(db, detail, listing_id)
    if user_id is not None and users_roles.get_current_role(db, user_id) == "BROKER":
        listing_svc.attach_dealer_contact_access_to_detail(db, detail, listing_id, broker_id=user_id)
    listing_svc.attach_own_listing_flag_to_detail(db, detail, listing_id, viewer_user_id=user_id)
    return detail


def _may_see_exact_location(db: Session, user_id: int, listing_id: int) -> bool:
    """Signed-in buyers: yes. BROKER mode: only inside the plan area (the
    same gate as /broker/listings/{id}, evaluated without raising)."""
    if users_roles.get_current_role(db, user_id) != "BROKER":
        return True
    try:
        agent_plan_svc.ensure_listing_in_plan(db, user_id, listing_id)
    except HTTPException:
        return False
    return True


@router.get("/listings/{listing_id}/similar", response_model=list[schemas.ListingCard])
def get_similar(
    listing_id: int,
    db: Session = Depends(get_db),
    limit: int = Query(default=5, ge=1, le=5),
    user_id: int | None = Depends(get_optional_user_id),
):
    cards = listing_svc.find_similar(db, listing_id, limit=limit)
    if cards is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    if user_id is not None:
        cards = listing_svc.attach_own_listing_flags(db, cards, viewer_user_id=user_id)
    if user_id is not None and users_roles.get_current_role(db, user_id) == "BROKER":
        return listing_svc.attach_dealer_contact_access(db, cards, broker_id=user_id)
    return cards


@router.post("/listings/{listing_id}/contact", response_model=schemas.ListingContactRevealOut)
def reveal_listing_contact(
    request: Request,
    listing_id: int,
    db: Session = Depends(get_db),
    buyer_id: int = Depends(require_buyer_action_mode),
):
    # M8: communication rate limit FIRST (it commits the session; nothing
    # of this endpoint's own work may be pending yet).
    rl_svc.comm_limit(db, "listing_contact", buyer_id, request)
    ensure_buyer_action_mode(db, buyer_id)
    # Buyer-plan lead quota: a NEW property beyond the plan's limit is
    # refused with 402 BUYER_PLAN_REQUIRED before anything is revealed.
    # The 402 carries only the last 4 digits of the owner's number (teaser);
    # an invisible/uncontactable listing still answers 404 first.
    owner_id, owner_phone = contact_svc.find_owner(db, listing_id)
    # Centralized ownership enforcement BEFORE any area gate, unlock, credit
    # deduction, audit row, or lead creation (even if the user switched roles).
    ensure_not_own_listing(owner_id, buyer_id)
    role = _agent_area_gate(db, buyer_id, listing_id)
    # The owner's public-safe name (same rule as the public listing detail:
    # never phone-based) so the contact sheet names the real owner.
    owner_name = listing_svc._safe_owner_name(db, owner_id)
    posted_as = contact_svc.listing_posted_as(db, listing_id)
    if role == "BROKER":
        # Dealer (agent mode) inside its purchased areas (gate above): the
        # SEPARATE Dealer locality entitlement. No buyer unlock is created and
        # no free unlock or credit is consumed.
        entitlement = {"unlock_status": "DEALER_AREA"}
    else:
        # Buyer capability (any other mode): permanent per-property unlock —
        # already unlocked (free of charge) -> active legacy plan -> one of the
        # 3 lifetime free unlocks -> one purchased credit; else 402 with
        # nothing revealed or written (services/contact_credits).
        entitlement = credit_svc.unlock(db, buyer_id, listing_id, phone_last4=owner_phone[-4:])
    phone, _audit = contact_svc.reveal_contact(db, buyer_id, listing_id)
    # P3 leads MVP: a successful reveal guarantees exactly one ACTIVE lead
    # (NEW enquiry) for this buyer+listing. Reuses the existing row on
    # repeats (idempotent 200 path), so unique lead counts never inflate
    # while every reveal still keeps its own audit record above.
    # The lead keeps the revealer's role, so an agent's reveal is an Agent lead.
    enquiry_svc.create_enquiry(db, buyer_id, listing_id, None, source_role=role or "BUYER")
    db.commit()
    return schemas.ListingContactRevealOut(
        phone=phone, owner_name=owner_name, posted_as=posted_as, unlock_status=entitlement["unlock_status"],
        free_unlocks_remaining=entitlement.get("free_unlocks_remaining"),
        credit_balance=entitlement.get("credit_balance"),
    )


@router.get("/contact-credits", response_model=schemas.ContactEntitlementOut)
def get_contact_entitlement(db: Session = Depends(get_db), user_id: int = Depends(require_buyer)):
    """The caller's buyer contact entitlement (same on every device and in
    every app mode): lifetime free unlocks, purchased credit balance, number
    of permanently unlocked properties, any legacy buyer plan, pack info."""
    return credit_svc.summary(db, user_id)


@router.get("/contact-credits/history", response_model=schemas.ContactLedgerResponse)
def get_contact_credit_history(
    db: Session = Depends(get_db),
    user_id: int = Depends(require_buyer),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
):
    """The caller's own ledger (purchases and unlocks), newest first."""
    items, total = credit_svc.list_ledger(db, user_id, page, page_size)
    return schemas.ContactLedgerResponse(items=items, page=page, page_size=page_size, total=total)


@router.get("/unlocks", response_model=schemas.ContactUnlocksResponse)
def list_contact_unlocks(
    db: Session = Depends(get_db),
    user_id: int = Depends(require_buyer),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
):
    """Properties the caller has permanently unlocked, newest first."""
    rows, total = credit_svc.list_unlocks(db, user_id, page, page_size)
    items = [{"listing_id": r["listing_id"], "unlocked": True, "source": r["source"],
              "unlocked_at": r["unlocked_at"]} for r in rows]
    return schemas.ContactUnlocksResponse(items=items, page=page, page_size=page_size, total=total)


@router.get("/unlocks/{listing_id}", response_model=schemas.ContactUnlockOut)
def get_contact_unlock(listing_id: int, db: Session = Depends(get_db), user_id: int = Depends(require_buyer)):
    """Whether the caller has unlocked this property (never returns a phone;
    the number comes only from POST /buyer/listings/{id}/contact)."""
    row = credit_svc.get_unlock(db, user_id, listing_id)
    if row is None:
        return schemas.ContactUnlockOut(listing_id=listing_id, unlocked=False)
    return schemas.ContactUnlockOut(listing_id=listing_id, unlocked=True, source=row.source,
                                    unlocked_at=row.unlocked_at)


@router.get("/plans")
def list_buyer_plans(db: Session = Depends(get_db)):
    """Public catalogue of RESTAMP buyer plans (lead quotas, price, validity)."""
    return {"items": plan_svc.catalogue(db)}


@router.get("/plan")
def get_buyer_plan(
    db: Session = Depends(get_db),
    buyer_id: int = Depends(require_buyer),
):
    """The buyer's current plan and lead usage in its window."""
    return plan_svc.status_for(db, buyer_id)


@router.post("/plans/{code}/subscribe")
def subscribe_buyer_plan(
    code: str,
    db: Session = Depends(get_db),
    buyer_id: int = Depends(get_current_user_id),
):
    """Permanently removed: simulated Buyer plan purchases are disabled. Pay via CCAvenue."""
    ensure_active_user(db, buyer_id)
    raise HTTPException(
        status_code=status.HTTP_410_GONE,
        detail={
            "code": "PAYMENT_GATEWAY_REQUIRED",
            "message": "Simulated payments have been permanently removed. Pay via CCAvenue checkout.",
        },
    )


@router.post("/enquiries", response_model=schemas.EnquiryOut, status_code=201)
def create_buyer_enquiry(
    request: Request,
    body: schemas.EnquiryCreate,
    db: Session = Depends(get_db),
    buyer_id: int = Depends(require_buyer_action_mode),
):
    # M8: communication rate limit FIRST (it commits the session; nothing
    # of this endpoint's own work may be pending yet).
    rl_svc.comm_limit(db, "enquiry_create", buyer_id, request)
    ensure_buyer_action_mode(db, buyer_id)
    if body.property_listing_id <= 0:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Invalid request")
    # The sender's role (BUYER or BROKER) is recorded on a new lead so the
    # owner can see whether a buyer or an agent sent it.
    role = _agent_area_gate(db, buyer_id, body.property_listing_id)
    enquiry, created = enquiry_svc.create_enquiry(
        db, buyer_id, body.property_listing_id, body.message, source_role=role or "BUYER"
    )
    db.commit()
    if not created:
        # Existing active enquiry: any new distinct message was appended to
        # its thread (D1); 200 instead of 201 because no new lead was made.
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            # mode="json": created_at is a datetime; serialize it exactly as
            # the 201 path's response_model does (explicit UTC string).
            content=schemas.EnquiryOut(**enquiry).model_dump(mode="json"),
        )
    return enquiry


@router.get("/enquiries", response_model=schemas.EnquiriesResponse)
def list_buyer_enquiries(
    db: Session = Depends(get_db),
    buyer_id: int = Depends(require_buyer_or_agent),
    status: Literal["NEW", "CONTACTED", "CLOSED"] | None = Query(default=None),
    has_messages: bool = Query(default=False),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
):
    # has_messages=true: only threads the buyer actually wrote in (excludes the
    # empty lead a contact reveal creates for the owner). See list_enquiries.
    items, total = enquiry_svc.list_enquiries(db, buyer_id, page, page_size, status, has_messages)
    return schemas.EnquiriesResponse(items=items, page=page, page_size=page_size, total=total)


@router.get("/enquiries/{enquiry_id}", response_model=schemas.EnquiryOut)
def get_buyer_enquiry(
    enquiry_id: int,
    db: Session = Depends(get_db),
    buyer_id: int = Depends(require_buyer_or_agent),
):
    return enquiry_svc.get_enquiry(db, buyer_id, enquiry_id)


@router.post("/saved/{listing_id}", response_model=schemas.ListingCard, status_code=201)
def save_buyer_listing(
    listing_id: int,
    db: Session = Depends(get_db),
    buyer_id: int = Depends(require_buyer_action_mode),
):
    _agent_area_gate(db, buyer_id, listing_id)
    card, created = saved_svc.save_listing(db, buyer_id, listing_id)
    db.commit()
    if not created:
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=schemas.ListingCard(**card).model_dump(),
        )
    return card


@router.get("/saved", response_model=schemas.ListingsResponse)
def list_buyer_saved(
    db: Session = Depends(get_db),
    buyer_id: int = Depends(require_buyer_or_agent),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
):
    items, total = saved_svc.list_saved(db, buyer_id, page, page_size)
    return schemas.ListingsResponse(items=items, page=page, page_size=page_size, total=total)


@router.delete("/saved/{listing_id}", status_code=204)
def unsave_buyer_listing(
    listing_id: int,
    db: Session = Depends(get_db),
    buyer_id: int = Depends(require_buyer_action_mode),
):
    if saved_svc.unsave_listing(db, buyer_id, listing_id):
        db.commit()
    return None


@router.post("/visits", response_model=schemas.VisitOut, status_code=201)
def schedule_buyer_visit(
    request: Request,
    body: schemas.VisitCreate,
    db: Session = Depends(get_db),
    buyer_id: int = Depends(require_buyer_action_mode),
):
    """Schedule a visit on a verified, available listing (lands PENDING;
    the owner/dealer is notified and alone confirms or rejects it).

    The scheduled time must be in the future. Returns 404 for invisible
    listings or diverged ownership, 422 for past times, self-visits, or
    when the owner has closed the buyer's lead on it ("Lead is closed" —
    a new enquiry opens a fresh lead).
    """
    # M8: communication rate limit FIRST (it commits the session; nothing
    # of this endpoint's own work may be pending yet).
    rl_svc.comm_limit(db, "buyer_visit_create", buyer_id, request)
    ensure_buyer_action_mode(db, buyer_id)
    if body.property_listing_id <= 0:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Invalid request")
    role = _agent_area_gate(db, buyer_id, body.property_listing_id)
    try:
        # The requester's role lets owners tell agent visits apart.
        visit = visit_svc.create_buyer_visit(
            db, buyer_id, body.property_listing_id, body.scheduled_at, body.note,
            source_role=role or "BUYER",
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(e))
    db.commit()
    return visit


@router.get("/visits", response_model=schemas.VisitsResponse)
def list_buyer_visits(
    db: Session = Depends(get_db),
    buyer_id: int = Depends(require_buyer_or_agent),
    status: Literal["PENDING", "CONFIRMED", "REJECTED", "CANCELLED", "COMPLETED", "REQUESTED", "PROPOSED", "DECLINED"] | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
):
    """List the caller's own visits, newest first."""
    items, total = visit_svc.list_buyer_visits(db, buyer_id, page, page_size, status)
    return schemas.VisitsResponse(items=items, page=page, page_size=page_size, total=total)


@router.get("/visits/{visit_id}", response_model=schemas.VisitOut)
def get_buyer_visit(
    visit_id: int,
    db: Session = Depends(get_db),
    buyer_id: int = Depends(require_buyer_or_agent),
):
    """One own visit; 404 when missing or owned by someone else."""
    return visit_svc.get_buyer_visit(db, buyer_id, visit_id)


@router.patch("/visits/{visit_id}", response_model=schemas.VisitOut)
def update_buyer_visit(
    request: Request,
    visit_id: int,
    body: schemas.VisitUpdate,
    db: Session = Depends(get_db),
    buyer_id: int = Depends(require_buyer_action_mode),
):
    """Cancel own open visit (PENDING or CONFIRMED) — the only buyer move
    under strict Phase 5. 404 when not owned, 422 for any other status, any
    time/note edit, or a visit whose lead the owner has closed ("Lead is
    closed")."""
    # M8: communication rate limit FIRST (it commits the session; nothing
    # of this endpoint's own work may be pending yet).
    rl_svc.comm_limit(db, "buyer_visit_status", buyer_id, request)
    ensure_buyer_action_mode(db, buyer_id)
    sp = db.begin_nested()
    try:
        visit = visit_svc.transition_visit(
            db, "buyer", buyer_id, visit_id, body.scheduled_at, body.status, body.note
        )
    except HTTPException as e:
        sp.rollback()
        raise e
    except ValueError as e:
        sp.rollback()
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(e))
    sp.commit()
    db.commit()
    return visit


@router.post("/viewed/{listing_id}", response_model=schemas.ViewedPropertyOut, status_code=201)
def record_viewed(
    listing_id: int,
    db: Session = Depends(get_db),
    buyer_id: int = Depends(require_buyer_or_agent),
):
    """Record that the caller viewed a property listing detail.

    Idempotent: repeats update viewed_at instead of duplicating rows.
    Enforces the 20-per-buyer retention rule. 404 if the listing does not
    exist or is not visible to buyers.
    """
    from ..models import PropertyListing, PhysicalProperty

    visible = (
        db.query(PropertyListing)
        .join(PhysicalProperty, PhysicalProperty.id == PropertyListing.physical_property_id)
        .filter(
            PropertyListing.id == listing_id,
            PropertyListing.verification_status == "VERIFIED",
            PropertyListing.listing_status == "AVAILABLE",
            PropertyListing.deleted_at.is_(None),
            PhysicalProperty.user_id == PropertyListing.user_id,
        )
        .first()
    )
    if visible is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    _agent_area_gate(db, buyer_id, listing_id)

    vp = viewed_svc.record_view(db, buyer_id, listing_id)
    db.commit()
    return vp


@router.get("/viewed", response_model=schemas.ViewedPropertiesResponse)
def list_buyer_viewed(
    db: Session = Depends(get_db),
    buyer_id: int = Depends(require_buyer_or_agent),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
):
    """List the caller's most recent viewed properties (max 20 per buyer)."""
    items, total = viewed_svc.list_viewed(db, buyer_id, page, page_size)
    return schemas.ViewedPropertiesResponse(items=items, page=page, page_size=page_size, total=total)


# --- Call-button events (CONTRACT §B) -------------------------------------------


@router.post("/listings/{listing_id}/call-events", response_model=schemas.CallEventOut, status_code=201)
def record_call_event(
    listing_id: int,
    db: Session = Depends(get_db),
    buyer_id: int = Depends(require_buyer_action_mode),
):
    """Record that the caller TAPPED a Call button for this listing (not that
    a call happened). 404 unless the listing is publicly visible. A repeat
    within 60 s returns the existing event with 200 (no new row)."""
    # Agents tap the same button; the tapper's role lets owners tell agent calls apart.
    role = _agent_area_gate(db, buyer_id, listing_id)
    event, created = call_svc.record_call_tap(db, buyer_id, listing_id, source_role=role or "BUYER")
    db.commit()
    if not created:
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=schemas.CallEventOut(**event).model_dump(mode="json"),
        )
    return event


@router.get("/call-events", response_model=schemas.CallEventsResponse)
def list_call_events(
    db: Session = Depends(get_db),
    buyer_id: int = Depends(require_buyer_or_agent),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
):
    """The caller's own call-button taps, newest first (listing card or null)."""
    items, total = call_svc.list_call_events(db, buyer_id, page, page_size)
    return schemas.CallEventsResponse(items=items, page=page, page_size=page_size, total=total)
