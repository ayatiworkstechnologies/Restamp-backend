"""RESTAMP Owner V1 — property listing management routes.

Endpoints:
  POST /owner/listings       — create a new property listing (OWNER role required)
  GET  /owner/listings       — list caller's own listings (all statuses; pure read)
  GET  /owner/listings/{id}  — single owner listing detail (pure read)
  PATCH /owner/listings/{id} — update own listing in place (OWNER, partial;
                               never changes verification/listing status)
  POST /owner/listings/{id}/submit  — resubmit REJECTED -> PENDING for re-review
  POST /owner/listings/{id}/verify  — explicit PENDING -> VERIFIED
  POST /owner/listings/{id}/reject  — explicit PENDING -> REJECTED (optional reason)
  POST /owner/listings/{id}/publish — publish CLOSED -> AVAILABLE (VERIFIED only)
  POST /owner/listings/{id}/archive — archive AVAILABLE -> CLOSED
  POST /owner/listings/{id}/status  — validated AVAILABLE/CLOSED/SOLD/RENTED/LEASED
  POST /owner/listings/{id}/photos — upload a photo for own listing (multipart)
  POST /owner/listings/{id}/photos/complete — confirm all photos uploaded (readiness gate)
  DELETE /owner/listings/{id}/photos/{media_id} — remove one photo (OWNER)
  DELETE /owner/listings/{id}         — permanently delete own listing (OWNER)
  POST /owner/leads/{id}/messages     — reply to the buyer on own open lead

No admin endpoints here; see users.py for admin grants.
No schema changes; all writes use existing property_listings / physical_properties tables.
"""
from __future__ import annotations

import logging
import re

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, Response, UploadFile, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from typing import Literal

from .. import schemas
from ..config import settings
from ..services.owner_listings import _get_owned_listing_for_update, owner_owns_listing
from ..db import get_db
from ..deps import require_owner, require_poster
from ..services import capabilities
from ..services import subscriptions as sub_svc
from ..services import owner_listings as owner_svc
from ..services import enquiries as enquiry_svc
from ..services import visits as visit_svc
from ..services import rate_limit as rl_svc
from ..services import image_metadata, photo_storage
from ..services import storage as storage_svc
from ..services.media_urls import MAX_LISTING_PHOTOS

router = APIRouter(prefix="/owner", tags=["owner"])
log = logging.getLogger("restamp.owner")


@router.post("/listings", response_model=schemas.OwnerListingOut, status_code=201)
def create_listing(
    body: schemas.OwnerListingCreate,
    db: Session = Depends(get_db),
    owner_id: int = Depends(require_owner),
):
    """Create a new property listing. Lands in PENDING / AVAILABLE state."""
    # Restricted (paid) poster operation: needs the current paid Owner/Dealer
    # plan of the account's poster type (402 POSTER_PLAN_REQUIRED otherwise).
    capabilities.ensure_can_post(db, owner_id)
    # Owner plan listing limit (402 OWNER_PLAN_LIMIT). The owner row is locked so two
    # concurrent posts cannot both pass the check. Owners without a plan: unchanged.
    sub_svc._lock_user(db, owner_id)
    sub_svc.ensure_owner_can_create(db, owner_id)
    price_paise = body.price_rupees * 100
    # City is no longer a user-facing field: derive it from the district
    # (the chain still needs a city row; existing records are untouched).
    city = body.city or (body.district or "").strip()
    if not city:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                            detail="district is required")
    sp = db.begin_nested()
    try:
        listing = owner_svc.create_owner_listing(
            db=db,
            owner_id=owner_id,
            title=body.title,
            transaction_type=body.transaction_type,
            property_type=body.property_type,
            property_subtype=body.property_subtype,
            price_paise=price_paise,
            price_period=body.price_period,
            locality=body.locality,
            city=city,
            district=body.district,
            state=body.state,
            state_code=body.state_code,
            pincode=body.pincode,
            address_line=body.address_line,
            sub_locality=body.sub_locality,
            society_name=body.society_name,
            house_no=body.house_no,
            landmark=body.landmark,
            latitude=body.latitude,
            longitude=body.longitude,
            google_place_id=body.google_place_id,
            formatted_address=body.formatted_address,
            area_value=body.area_value,
            area_unit=body.area_unit,
            bedrooms=body.bedrooms,
            bathrooms=body.bathrooms,
            balconies=body.balconies,
            built_up_area=body.built_up_area,
            super_built_up_area=body.super_built_up_area,
            total_floors=body.total_floors,
            floor_on=body.floor_on,
            is_duplex=body.is_duplex,
            property_age_band=body.property_age_band,
            furnishing=body.furnishing,
            covered_parking=body.covered_parking,
            open_parking=body.open_parking,
            open_sides=body.open_sides,
            overlooking=body.overlooking,
            power_backup=body.power_backup,
            facing=body.facing,
            ownership_type=body.ownership_type,
            posted_as=body.posted_as,
            contact_phone=body.contact_phone,
            contact_email=body.contact_email,
            description=body.description,
            construction_status=body.construction_status,
            image_urls=body.images,
            rent_terms=body.rent_terms.model_dump() if body.rent_terms else None,
            amenities=body.amenities,
            property_features=body.property_features,
            other_rooms=body.other_rooms,
            photos=[p.model_dump() for p in body.photos] if body.photos else None,
            photos_expected=body.photos_expected,
            has_rera=body.has_rera,
            rera_number=body.rera_number,
        )
    except ValueError as e:
        # Service-level validation (unknown amenity, unresolvable district,
        # bad media): roll back only this savepoint — never a full rollback.
        sp.rollback()
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(e))
    sp.commit()
    db.commit()
    db.refresh(listing)

    # Build the response dict using the same reader
    card = owner_svc.get_owner_listing(db, owner_id, listing.id)
    if card is None:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Internal error")
    return card


@router.get("/listings", response_model=schemas.OwnerListingsResponse)
def list_my_listings(
    db: Session = Depends(get_db),
    owner_id: int = Depends(require_poster),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
):
    """List all listings posted by the authenticated owner."""
    items, total = owner_svc.list_owner_listings(db, owner_id, page, page_size)
    return schemas.OwnerListingsResponse(items=items, page=page, page_size=page_size, total=total)


@router.get("/listings/{listing_id}", response_model=schemas.OwnerListingOut)
def get_my_listing(
    listing_id: int,
    db: Session = Depends(get_db),
    owner_id: int = Depends(require_poster),
):
    """Get a single listing detail; returns 404 if not owned by caller."""
    card = owner_svc.get_owner_listing(db, owner_id, listing_id)
    if card is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    return card


# ---------------------------------------------------------------------------
# Owner leads MVP (P3): read-only buyer-enquiry projection for the
# authenticated owner. No new tables or columns — enquiries, active_enquiries,
# and contact_reveal_audits already persist everything this returns.
# ---------------------------------------------------------------------------


@router.get("/leads", response_model=schemas.OwnerLeadsResponse)
def list_my_leads(
    db: Session = Depends(get_db),
    owner_id: int = Depends(require_poster),
    property_listing_id: int | None = Query(default=None, ge=1),
    status: Literal["NEW", "CONTACTED", "CLOSED"] | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
):
    """List buyer enquiries for the caller's own properties (newest first).

    Only rows with owner_user_id == caller are ever returned. An optional
    property filter is validated against the caller's owned properties: a
    foreign or missing id raises 404 (never an empty list). Only the
    existing backend statuses NEW/CONTACTED/CLOSED are accepted. Buyer
    phone numbers are never included (see OwnerLeadOut).
    """
    items, total = enquiry_svc.list_owner_leads(
        db, owner_id, page, page_size, property_listing_id, status
    )
    return schemas.OwnerLeadsResponse(items=items, page=page, page_size=page_size, total=total)


@router.patch("/leads/{lead_id}", response_model=schemas.OwnerLeadOut)
def update_my_lead(
    lead_id: int,
    body: schemas.OwnerLeadUpdate,
    db: Session = Depends(get_db),
    owner_id: int = Depends(require_poster),
):
    """Persist an owner-side lead status change (P4).

    Only NEW/CONTACTED/CLOSED are accepted (anything else is 422 via the
    schema). Returns 404 when the lead does not belong to the caller.
    CLOSING a lead stores the supplied closing_reason (e.g. "Not Converted"),
    frees the buyer's active-enquiry row so re-enquiry is possible, cancels
    the lead's active visits in the same transaction, and never modifies the
    property listing. A closed lead is terminal: any further PATCH (even the
    same close again) is 422 "Lead is already closed". Phone-free
    OwnerLeadOut response.
    """
    # Savepoint (not a full rollback): same shared-test-session reason as the
    # listing PATCH above — only this request's work is discarded on failure.
    sp = db.begin_nested()
    try:
        card = enquiry_svc.transition_owner_lead(
            db, owner_id, lead_id, body.status, body.closing_reason
        )
    except HTTPException as e:
        sp.rollback()
        raise e
    except ValueError as e:
        sp.rollback()
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(e))
    sp.commit()
    db.commit()
    return card


@router.get("/leads/{lead_id}", response_model=schemas.OwnerLeadDetailOut)
def get_my_lead(
    lead_id: int,
    db: Session = Depends(get_db),
    owner_id: int = Depends(require_poster),
):
    """One of the caller's leads with the buyer's full message thread
    (CONTRACT §D). 404 when it is not the caller's. Pure read. Private notes
    are not included (see /leads/{id}/notes)."""
    return enquiry_svc.get_owner_lead(db, owner_id, lead_id)


@router.post("/leads/{lead_id}/messages", response_model=schemas.EnquiryMessageOut, status_code=201)
def reply_to_my_lead(
    request: Request,
    lead_id: int,
    body: schemas.OwnerMessageIn,
    response: Response,
    db: Session = Depends(get_db),
    owner_id: int = Depends(require_poster),
):
    """Reply to the buyer on the caller's open lead (two-way thread).

    The reply joins the same thread the buyer sees in GET
    /buyer/enquiries/{id} and the owner sees in GET /owner/leads/{id}, with
    sender "OWNER". 201 when stored; 200 with the stored reply when the
    identical reply was already sent within the double-tap window. 404 when
    the lead is not the caller's, 422 for a closed lead or an empty/over-long
    message, 429 when the per-thread message limit is reached. Private notes
    are never part of a thread."""
    # M8: communication rate limit FIRST (it commits the session; nothing
    # of this endpoint's own work may be pending yet).
    rl_svc.comm_limit(db, "lead_message", owner_id, request)
    message, created = enquiry_svc.reply_as_owner(db, owner_id, lead_id, body.message)
    db.commit()
    if not created:
        response.status_code = status.HTTP_200_OK
    return message


@router.post("/leads/{lead_id}/contact", response_model=schemas.ContactRevealOut)
def reveal_my_lead_contact(
    request: Request,
    lead_id: int,
    db: Session = Depends(get_db),
    owner_id: int = Depends(require_poster),
):
    """The buyer's phone for one of the caller's own leads (Call / WhatsApp).

    POST, not GET: every reveal writes an audit row (GETs never write).
    404 "Not found" unless the lead and its listing are the caller's; 404
    "Contact not available" when the buyer has no phone on file. Lead list
    and detail responses stay phone-free."""
    # M8: communication rate limit FIRST (it commits the session; nothing
    # of this endpoint's own work may be pending yet).
    rl_svc.comm_limit(db, "lead_contact", owner_id, request)
    phone = enquiry_svc.reveal_buyer_contact(db, owner_id, lead_id)
    db.commit()
    return schemas.ContactRevealOut(phone=phone)


@router.get("/leads/{lead_id}/notes", response_model=schemas.LeadNotesResponse)
def list_my_lead_notes(
    lead_id: int,
    db: Session = Depends(get_db),
    owner_id: int = Depends(require_poster),
):
    """Private notes on the caller's lead, oldest first (D4). 404 when the
    lead is not the caller's. Never exposed through any buyer endpoint."""
    items, total = enquiry_svc.list_lead_notes(db, owner_id, lead_id)
    return schemas.LeadNotesResponse(items=items, total=total)


@router.post("/leads/{lead_id}/notes", response_model=schemas.LeadNoteOut, status_code=201)
def add_my_lead_note(
    lead_id: int,
    body: schemas.LeadNoteIn,
    db: Session = Depends(get_db),
    owner_id: int = Depends(require_poster),
):
    """Append a private note (1-2000 chars, trimmed) to the caller's lead.
    Append-only; allowed on closed leads. 404 when not the caller's."""
    note = enquiry_svc.add_lead_note(db, owner_id, lead_id, body.body)
    db.commit()
    return note


@router.post("/listings/{listing_id}/photos", response_model=schemas.PhotoUploadOut, status_code=201)
async def upload_listing_photo(
    listing_id: int,
    request: Request,
    response: Response,
    file: UploadFile = File(...),
    category: str = Form("Living Room"),
    client_upload_id: str | None = Form(None),
    replace_media_id: int | None = Form(None),
    db: Session = Depends(get_db),
    owner_id: int = Depends(require_poster),
):
    """Upload one photo file for the caller's own listing (multipart/form-data).

    Fields: file (image bytes, max 1 MB), category (one of the 7 photo categories),
    client_upload_id (optional, 1-64 of [A-Za-z0-9_.:-]): a stable key for
    this one photo. Repeating an upload with the same key (a retry after a
    lost response) stores nothing new and returns the stored photo with
    replayed=true and HTTP 200, so retries can never duplicate a photo.
    replace_media_id (optional): atomically replaces one existing photo row on
    THIS listing (same owner) inside one DB transaction, enabling safe 20/20
    photo replacement without deleting the old photo before upload succeeds.
    The listing must belong to the authenticated owner (else 404, same as the
    detail endpoint). First photo on a listing becomes cover (order_index 0);
    later uploads append without touching the existing cover.
    """
    # Restricted (paid) poster operation: needs the current paid Owner/Dealer
    # plan of the account's poster type (402 POSTER_PLAN_REQUIRED otherwise).
    capabilities.ensure_can_post(db, owner_id)
    try:
        canonical_category = schemas.normalize_media_category(category)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(e))
    if canonical_category is None:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                            detail="category is required")
    try:
        extension = storage_svc.validate_image_upload(file.content_type, file.filename)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(e))
    upload_key = (client_upload_id or "").strip() or None
    if upload_key is not None and not _UPLOAD_KEY_RE.fullmatch(upload_key):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                            detail="Invalid client_upload_id")

    if replace_media_id is not None and replace_media_id <= 0:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                            detail="Invalid replace_media_id")

    # Ownership before external side effects: a foreign listing_id fails
    # with 404 before any storage upload is spent or stored.
    if not owner_svc.owner_owns_listing(db, owner_id, listing_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    # Idempotent retry: this exact photo is already stored -> return it.
    existing = owner_svc.find_uploaded_photo(db, listing_id, upload_key)
    if existing is not None:
        response.status_code = status.HTTP_200_OK
        return _photo_out(existing, replayed=True)
    # Narrow replacement check: target media must belong to THIS exact listing.
    if replace_media_id is not None:
        if not owner_svc.owner_owns_listing_media(db, owner_id, listing_id, replace_media_id):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    else:
        # Gallery cap before any storage is spent (re-checked under the row lock
        # in add_listing_photo for concurrent uploads).
        if owner_svc.listing_photo_count(db, listing_id) >= MAX_LISTING_PHOTOS:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                                detail=f"A listing can have at most {MAX_LISTING_PHOTOS} photos")

    # Stream with a hard 1 MB cap on actual received bytes (never trust Content-Length).
    chunks: list[bytes] = []
    total = 0
    max_bytes = storage_svc.max_image_bytes()  # RESTAMP_PHOTO_MAX_BYTES (max 1 MB)
    while True:
        chunk = await file.read(max(max_bytes // 10, 65536))
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(status_code=413, detail=storage_svc.size_exceeded_detail())
        chunks.append(chunk)
    data = b"".join(chunks)
    if not data:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Empty file")

    # Real content check (magic bytes), whichever backend stores it: the
    # declared MIME/extension alone never decide what we accept.
    try:
        storage_svc.validate_image_content(data, extension)
        # Privacy: drop EXIF (GPS, device ids), XMP, IPTC and text metadata
        # before the photo becomes public, keeping only the orientation tag.
        # No decode/re-encode; fails closed (422) on an unwalkable structure.
        data = image_metadata.strip_metadata(data, storage_svc.sniff_image_mime(data))
        storage_svc.validate_image_content(data, extension)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(e))

    mime = file.content_type.split(";")[0].strip().lower()
    # RESTAMP_PHOTO_STORAGE selects the backend for NEW photos only; the
    # stored public_id ("local:" or Cloudinary) later drives deletion.
    is_local = storage_svc.uploads_use_local_storage()
    try:
        if is_local:
            # Resolve the public base BEFORE writing so a misconfigured
            # production process never leaves an orphan file behind. Never
            # request.base_url in production (internal upstream behind Nginx).
            base_url = storage_svc.public_base_url(str(request.base_url))
            storage_name, byte_size = storage_svc.save_listing_image(listing_id, data, extension)
            secure_url = f"{base_url}{settings.MEDIA_URL_PREFIX}/{storage_name}"
            public_id = f"{storage_svc.LOCAL_PREFIX}{storage_name}"
        else:
            secure_url, public_id, byte_size = photo_storage.upload_listing_image(
                listing_id, data, extension, mime
            )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(e))
    except OSError:
        log.warning("listing photo storage failed")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Upload failed")

    old_public_id: str | None = None
    try:
        if replace_media_id is not None:
            media, old_public_id = owner_svc.replace_listing_photo(
                db, owner_id, listing_id, replace_media_id,
                url=secure_url,
                category=canonical_category, mime_type=mime, byte_size=byte_size,
                public_id=public_id, client_upload_id=upload_key,
            )
        else:
            media = owner_svc.add_listing_photo(
                db, owner_id, listing_id,
                url=secure_url,
                category=canonical_category, mime_type=mime, byte_size=byte_size,
                public_id=public_id, client_upload_id=upload_key,
            )
        if media is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
        db.commit()
        db.refresh(media)
    except HTTPException:
        storage_svc.delete_photo(public_id)
        db.rollback()
        raise
    except ValueError as e:
        # Gallery cap reached by a concurrent upload: drop the orphan, 422.
        storage_svc.delete_photo(public_id)
        db.rollback()
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(e))
    except IntegrityError:
        # A concurrent request with the same client_upload_id won the race:
        # drop our copy and answer with the stored one (never a duplicate).
        storage_svc.delete_photo(public_id)
        db.rollback()
        winner = owner_svc.find_uploaded_photo(db, listing_id, upload_key)
        if winner is None:
            raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Upload failed")
        response.status_code = status.HTTP_200_OK
        return _photo_out(winner, replayed=True)
    except Exception:
        # DB failure after the upload landed: destroy the orphan, persist nothing.
        storage_svc.delete_photo(public_id)
        db.rollback()
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Upload failed")

    # Best-effort cleanup of replaced file ONLY after DB commit succeeded.
    if old_public_id:
        storage_svc.delete_photo(old_public_id)
    return _photo_out(media)


_UPLOAD_KEY_RE = re.compile(r"[A-Za-z0-9_.:-]{1,64}")


def _photo_out(media, replayed: bool = False) -> schemas.PhotoUploadOut:
    return schemas.PhotoUploadOut(
        id=media.id,
        url=media.url,
        category=media.category,
        mime_type=media.mime_type,
        byte_size=media.byte_size,
        order_index=media.order_index,
        is_cover=media.order_index == 0,
        client_upload_id=media.client_upload_id,
        replayed=replayed,
        moderation_status=getattr(media, "moderation_status", "PENDING") or "PENDING",
        moderation_reason=getattr(media, "moderation_reason", None),
    )


@router.post("/listings/{listing_id}/photos/complete", response_model=schemas.OwnerListingOut)
def complete_listing_photos(
    listing_id: int,
    db: Session = Depends(get_db),
    owner_id: int = Depends(require_poster),
):
    """Confirm that every photo of the caller's listing has been uploaded.

    Call after the last upload succeeds. The server re-counts the stored
    photos under the listing row lock and checks each one is accessible
    (local file present / valid remote URL). Until this succeeds a listing
    created with ``photos_expected`` is never verified (neither by the
    automatic worker nor by an admin). 409 PHOTOS_INCOMPLETE (with counts)
    when photos are missing; 404 when not the caller's listing. Idempotent:
    repeats keep the first confirmation time. No plan gate: this only
    finishes a listing that was already created under a plan.
    """
    try:
        listing = owner_svc.complete_listing_photos(db, owner_id, listing_id)
    except ValueError as e:
        db.rollback()
        detail = e.args[0] if e.args and isinstance(e.args[0], dict) else "Photos incomplete"
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail)
    if listing is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    db.commit()
    return _transition_card_or_500(db, owner_id, listing_id)


@router.patch("/listings/{listing_id}", response_model=schemas.OwnerListingOut)
def update_listing(
    listing_id: int,
    body: schemas.OwnerListingUpdate,
    db: Session = Depends(get_db),
    owner_id: int = Depends(require_poster),
):
    """Update the caller's own listing in place (partial PATCH).

    Only keys present in the request are touched; omitted keys keep their
    stored values and ``0``/``False`` are preserved. The listing and
    physical-property IDs never change — no duplicate rows are created.
    Returns 404 when the listing does not belong to the caller, 422 on
    validation failures (nothing committed). Never falls back to creating
    a listing.
    """
    # Restricted (paid) poster operation: needs the current paid Owner/Dealer
    # plan of the account's poster type (402 POSTER_PLAN_REQUIRED otherwise).
    capabilities.ensure_can_post(db, owner_id)
    updates = body.model_dump(exclude_unset=True)
    if updates.get("rent_terms") is not None and "rent_terms" in updates:
        # Nested exclude_unset already applied recursively; normalize to a
        # plain dict of supplied sub-keys for the service merge.
        updates["rent_terms"] = dict(updates["rent_terms"])
    # Savepoint (not a full rollback): the shared test session reuses one
    # transaction per test, so a full rollback would wipe the test's own
    # setup rows. Rolling back only this request's work keeps setup intact
    # while still guaranteeing nothing partial commits. In production
    # (request-scoped sessions) this behaves like a normal rollback.
    sp = db.begin_nested()
    try:
        listing, removed_public_ids = owner_svc.update_owner_listing(
            db, owner_id, listing_id, updates
        )
        if listing is None:
            sp.rollback()
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
        sp.commit()
        db.commit()
    except HTTPException:
        raise
    except ValueError as e:
        sp.rollback()
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(e))
    # Best-effort storage cleanup for implicitly removed gallery rows, routed
    # by each row's own public_id (local: -> disk, else Cloudinary). The DB
    # commit already succeeded, so a storage failure must never fail the
    # request — at worst an orphaned asset remains (documented).
    for public_id in removed_public_ids:
        storage_svc.delete_photo(public_id)
    card = owner_svc.get_owner_listing(db, owner_id, listing.id)
    if card is None:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Internal error")
    return card


# ---------------------------------------------------------------------------
# Explicit lifecycle transitions (no automatic verification; GETs never write)
# ---------------------------------------------------------------------------


def _transition_card_or_500(db, owner_id: int, listing_id: int) -> schemas.OwnerListingOut:
    card = owner_svc.get_owner_listing(db, owner_id, listing_id)
    if card is None:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Internal error")
    return card


def _run_verification_transition(
    db, owner_id: int, listing_id: int, to_status: str, reason: str | None = None
):
    sp = db.begin_nested()
    try:
        listing = owner_svc.transition_verification(db, owner_id, listing_id, to_status, reason)
        if listing is None:
            sp.rollback()
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
        sp.commit()
        db.commit()
    except HTTPException:
        raise
    except ValueError as e:
        sp.rollback()
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(e))
    return _transition_card_or_500(db, owner_id, listing.id)


def _run_status_transition(
    db, owner_id: int, listing_id: int, to_status: str, closed_reason: str | None = None
):
    sp = db.begin_nested()
    try:
        listing = owner_svc.transition_listing_status(
            db, owner_id, listing_id, to_status, closed_reason
        )
        if listing is None:
            sp.rollback()
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
        sp.commit()
        db.commit()
    except HTTPException:
        raise
    except ValueError as e:
        sp.rollback()
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(e))
    return _transition_card_or_500(db, owner_id, listing.id)


@router.post("/listings/{listing_id}/submit", response_model=schemas.OwnerListingOut)
def submit_listing(
    listing_id: int,
    db: Session = Depends(get_db),
    owner_id: int = Depends(require_poster),
):
    """Resubmit a REJECTED listing as PENDING for re-review (refreshes submitted_at).

    Idempotent when already PENDING. Returns 422 when VERIFIED (nothing to
    resubmit). Returns 404 when the listing does not belong to the caller.
    """
    # Restricted (paid) poster operation: needs the current paid Owner/Dealer
    # plan of the account's poster type (402 POSTER_PLAN_REQUIRED otherwise).
    capabilities.ensure_can_post(db, owner_id)
    return _run_verification_transition(db, owner_id, listing_id, "PENDING")


@router.post("/listings/{listing_id}/verify", response_model=schemas.OwnerListingOut)
def verify_listing(
    listing_id: int,
    db: Session = Depends(get_db),
    owner_id: int = Depends(require_poster),
):
    """Self-verification is NOT allowed.

    Verification (PENDING -> VERIFIED) is a moderation decision: only an
    administrator with `properties.approve` may make it, through
    POST /admin/listings/{id}/verify (audited). This route is kept so existing
    clients get a clear, stable refusal instead of a 404: authenticated posters
    always receive 403 ADMIN_VERIFICATION_REQUIRED and nothing is read or written.
    """
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={
            "code": "ADMIN_VERIFICATION_REQUIRED",
            "message": "Listings are verified by the RESTAMP team. Submit the listing for review instead.",
        },
    )


@router.post("/listings/{listing_id}/reject", response_model=schemas.OwnerListingOut)
def reject_listing(
    listing_id: int,
    body: schemas.VerificationRejectIn | None = None,
    db: Session = Depends(get_db),
    owner_id: int = Depends(require_poster),
):
    """Owner self-rejection is NOT allowed: only an administrator with
    `properties.reject` may reject a listing. Always refuses with 403
    ADMIN_VERIFICATION_REQUIRED.
    """
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={
            "code": "ADMIN_VERIFICATION_REQUIRED",
            "message": "Listings are verified by the RESTAMP team. Submit the listing for review instead.",
        },
    )


@router.post("/listings/{listing_id}/publish", response_model=schemas.OwnerListingOut)
def publish_listing(
    listing_id: int,
    db: Session = Depends(get_db),
    owner_id: int = Depends(require_poster),
):
    """Publish an archived listing (CLOSED -> AVAILABLE). VERIFIED only.

    Idempotent when already AVAILABLE. Returns 422 when the listing is not
    VERIFIED or is in a terminal deal state (SOLD/RENTED/LEASED/EXPIRED).
    Returns 404 when the listing does not belong to the caller.
    """
    # Restricted (paid) poster operation: needs the current paid Owner/Dealer
    # plan of the account's poster type (402 POSTER_PLAN_REQUIRED otherwise).
    capabilities.ensure_can_post(db, owner_id)
    return _run_status_transition(db, owner_id, listing_id, "AVAILABLE")


@router.post("/listings/{listing_id}/archive", response_model=schemas.OwnerListingOut)
def archive_listing(
    listing_id: int,
    db: Session = Depends(get_db),
    owner_id: int = Depends(require_poster),
):
    """Archive a live listing (AVAILABLE -> CLOSED, reversible via publish).

    Idempotent when already CLOSED. Terminal deal states cannot be archived
    (422). Returns 404 when the listing does not belong to the caller.
    """
    return _run_status_transition(db, owner_id, listing_id, "CLOSED")


@router.post("/listings/{listing_id}/status", response_model=schemas.OwnerListingOut)
def update_listing_status(
    listing_id: int,
    body: schemas.ListingStatusUpdate,
    db: Session = Depends(get_db),
    owner_id: int = Depends(require_poster),
):
    """Validated listing-status transition (general form of publish/archive).

    AVAILABLE -> CLOSED/SOLD/RENTED/LEASED, CLOSED -> AVAILABLE (VERIFIED
    only for AVAILABLE/SOLD/RENTED/LEASED targets). SOLD/RENTED/LEASED are
    terminal. Same-state repeats are idempotent. Returns 404 when the
    listing does not belong to the caller, 422 for invalid transitions.
    """
    # Re-publishing (-> AVAILABLE) is a restricted poster operation; closing a
    # listing or marking it sold/rented/leased never needs a plan.
    if body.status == "AVAILABLE":
        capabilities.ensure_can_post(db, owner_id)
    return _run_status_transition(db, owner_id, listing_id, body.status, body.closed_reason)


@router.delete("/listings/{listing_id}/photos/{media_id}", status_code=204)
def delete_listing_photo(
    listing_id: int,
    media_id: int,
    db: Session = Depends(get_db),
    owner_id: int = Depends(require_poster),
):
    """Remove one gallery photo from the caller's own listing.

    The media row is deleted and siblings renumbered (cover stays index 0);
    the stored file (server disk for ``local:`` ids, Cloudinary otherwise) is
    removed best-effort after the DB commit.
    Returns 404 when the listing/photo does not belong to the caller.
    """
    # Restricted (paid) poster operation: needs the current paid Owner/Dealer
    # plan of the account's poster type (402 POSTER_PLAN_REQUIRED otherwise).
    capabilities.ensure_can_post(db, owner_id)
    sp = db.begin_nested()
    try:
        found, public_id = owner_svc.delete_listing_photo(db, owner_id, listing_id, media_id)
        if not found:
            sp.rollback()
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
        sp.commit()
        db.commit()
    except HTTPException:
        raise
    except Exception:
        sp.rollback()
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Delete failed")
    # Routed by storage source: local: ids remove the server file, other ids
    # destroy the legacy Cloudinary asset. Never raises (row already gone).
    storage_svc.delete_photo(public_id)
    return None


@router.delete("/listings/{listing_id}", status_code=204)
def delete_listing(
    listing_id: int,
    db: Session = Depends(get_db),
    owner_id: int = Depends(require_poster),
):
    """Soft-delete (remove) the caller's own listing.

    Sets deleted_at = now() instead of hard-deleting: the listing row and all
    historical relationships (enquiries, visits, verifications, saved
    properties, audits) are preserved. Media rows are retained for history
    and possible restoration — no Cloudinary assets are destroyed.

    Enforces dual-authority ownership (PropertyListing.user_id AND
    PhysicalProperty.user_id both equal the caller). Returns 404 when the
    listing does not belong to the caller or does not exist — never a
    cross-owner leak. Idempotent: removing an already-removed listing
    returns 204 without error.

    Returns 204 No Content on success.
    """
    sp = db.begin_nested()
    try:
        deleted, _public_ids = owner_svc.delete_owner_listing(db, owner_id, listing_id)
        if not deleted:
            sp.rollback()
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
        sp.commit()
        db.commit()
    except HTTPException:
        raise
    except Exception:
        sp.rollback()
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Remove failed")
    return None


# ---------------------------------------------------------------------------
# Persistent drafts (owner-scoped JSON snapshots; see owner_listings service)
# ---------------------------------------------------------------------------


@router.post("/drafts", response_model=schemas.DraftOut, status_code=201)
def create_draft(
    body: schemas.DraftCreate,
    db: Session = Depends(get_db),
    owner_id: int = Depends(require_poster),
):
    """Save a new draft (always creates; repeat saves update via PUT)."""
    card = owner_svc.create_draft(
        db,
        owner_id,
        transaction_type=body.transaction_type,
        title=body.title,
        current_step=body.current_step,
        form_data=body.form_data,
    )
    db.commit()
    return card


@router.get("/drafts", response_model=schemas.DraftListOut)
def list_drafts(
    db: Session = Depends(get_db),
    owner_id: int = Depends(require_poster),
):
    """List the caller's drafts, most recently updated first."""
    items, total = owner_svc.list_drafts(db, owner_id)
    return schemas.DraftListOut(items=items, total=total)


@router.get("/drafts/{draft_id}", response_model=schemas.DraftOut)
def get_draft(
    draft_id: int,
    db: Session = Depends(get_db),
    owner_id: int = Depends(require_poster),
):
    """Get one draft; 404 if missing or owned by someone else."""
    card = owner_svc.get_draft(db, owner_id, draft_id)
    if card is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    return card


@router.put("/drafts/{draft_id}", response_model=schemas.DraftOut)
def update_draft(
    draft_id: int,
    body: schemas.DraftUpdate,
    db: Session = Depends(get_db),
    owner_id: int = Depends(require_poster),
):
    """Replace a draft's snapshot; 404 if missing or owned by someone else."""
    card = owner_svc.update_draft(
        db,
        owner_id,
        draft_id,
        transaction_type=body.transaction_type,
        title=body.title,
        current_step=body.current_step,
        form_data=body.form_data,
    )
    if card is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    db.commit()
    return card


@router.delete("/drafts/{draft_id}", status_code=204)
def delete_draft(
    draft_id: int,
    db: Session = Depends(get_db),
    owner_id: int = Depends(require_poster),
):
    """Discard a draft; 404 if missing or owned by someone else."""
    if not owner_svc.delete_draft(db, owner_id, draft_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    db.commit()
    return None


# ---------------------------------------------------------------------------
# Property visits (owner side): propose to related buyers; confirm, decline,
# reschedule, or complete per the state rules. Dual-authority ownership and
# buyer-relationship checks are enforced in the service.
# ---------------------------------------------------------------------------


@router.post("/visits", response_model=schemas.VisitOut, status_code=201)
def propose_owner_visit(
    request: Request,
    body: schemas.OwnerVisitCreate,
    db: Session = Depends(get_db),
    owner_id: int = Depends(require_poster),
):
    """Propose a visit to a buyer holding an enquiry or contact relationship
    on one of the caller's own verified, available listings (lands PENDING;
    the buyer is notified).

    Returns 404 for foreign listings or unknown buyers, 422 for unrelated
    buyers, past times, self-visits, the caller's own listing when it is
    not live ("Visits can only be scheduled on a live listing"), or a buyer
    whose lead the owner has closed ("Lead is closed").
    """
    # M8: communication rate limit FIRST (it commits the session; nothing
    # of this endpoint's own work may be pending yet).
    rl_svc.comm_limit(db, "owner_visit_create", owner_id, request)
    if body.property_listing_id <= 0 or body.buyer_user_id <= 0:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Invalid request")
    try:
        visit = visit_svc.create_owner_visit(
            db, owner_id, body.property_listing_id, body.buyer_user_id,
            body.scheduled_at, body.note,
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(e))
    db.commit()
    return visit


@router.get("/visits", response_model=schemas.VisitsResponse)
def list_my_visits(
    db: Session = Depends(get_db),
    owner_id: int = Depends(require_poster),
    property_listing_id: int | None = Query(default=None, ge=1),
    status: Literal["PENDING", "CONFIRMED", "REJECTED", "CANCELLED", "COMPLETED", "REQUESTED", "PROPOSED", "DECLINED"] | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
):
    """List visits for the caller's own properties, newest first. A foreign
    property filter is 404 (never an empty list)."""
    items, total = visit_svc.list_owner_visits(
        db, owner_id, page, page_size, property_listing_id, status
    )
    return schemas.VisitsResponse(items=items, page=page, page_size=page_size, total=total)


@router.get("/visits/{visit_id}", response_model=schemas.VisitOut)
def get_my_visit(
    visit_id: int,
    db: Session = Depends(get_db),
    owner_id: int = Depends(require_poster),
):
    """One visit for the caller's own properties; 404 otherwise."""
    return visit_svc.get_owner_visit(db, owner_id, visit_id)


@router.patch("/visits/{visit_id}", response_model=schemas.VisitOut)
def update_my_visit(
    request: Request,
    visit_id: int,
    body: schemas.VisitUpdate,
    db: Session = Depends(get_db),
    owner_id: int = Depends(require_poster),
):
    """Confirm or reject (REJECTED) a PENDING visit, cancel an open visit,
    or complete a confirmed one (strict Phase 5). 404 when the visit is not
    on the caller's property; 422 for invalid moves, any time/note edit,
    or a visit whose lead is closed ("Lead is closed")."""
    # M8: communication rate limit FIRST (it commits the session; nothing
    # of this endpoint's own work may be pending yet).
    rl_svc.comm_limit(db, "owner_visit_status", owner_id, request)
    sp = db.begin_nested()
    try:
        visit = visit_svc.transition_visit(
            db, "owner", owner_id, visit_id, body.scheduled_at, body.status, body.note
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
