"""RESTAMP Phase 4 — request/response schemas (pydantic v2)."""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

PHONE_PATTERN = r"^\+[1-9]\d{7,14}$"
# Restamp accepts INDIAN MOBILE NUMBERS ONLY for phone-OTP login (request
# and verify): E.164 "+91" followed by exactly 10 digits starting 6-9
# (e.g. +919876543210). This is the sole acceptance gate for both OTP
# endpoints — non-Indian numbers are rejected with 422 before any
# rate-limit accounting or code generation.
INDIAN_MOBILE_PATTERN = r"^\+91[6-9]\d{9}$"


class UserCreate(BaseModel):
    display_name: str = Field(min_length=1, max_length=255)
    avatar_url: str | None = Field(default=None, max_length=500)


class UserOut(BaseModel):
    id: int
    display_name: str
    avatar_url: str | None
    status: str


class UserUpdate(BaseModel):
    # Both optional so a client can update just one; at least one required
    # (enforced in the router). email "" clears it.
    display_name: str | None = Field(default=None, min_length=1, max_length=255)
    email: str | None = Field(default=None, max_length=255)

    @field_validator("email")
    @classmethod
    def validate_email(cls, v: str | None) -> str | None:
        if v is None:
            return None
        trimmed = v.strip()
        if not trimmed:
            return ""
        import re as _re
        if not _re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", trimmed):
            raise ValueError("email is not a valid address")
        return trimmed.lower()

    @field_validator("display_name")
    @classmethod
    def validate_display_name(cls, v: str | None) -> str | None:
        if v is None:
            return None
        trimmed = v.strip()
        if not trimmed:
            raise ValueError("display_name cannot be empty or whitespace-only")
        if len(trimmed) > 255:
            raise ValueError("display_name cannot exceed 255 characters")
        return trimmed


class RoleSet(BaseModel):
    role: str = Field(pattern="^(BUYER|OWNER|BROKER)$")


class RoleOut(BaseModel):
    user_id: int
    role: str | None = None


class FirstLoginCompleteIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: Literal["OWNER", "BROKER"]


class OTPRequest(BaseModel):
    """Indian mobile only (Restamp is India-only): +91 + 10 digits (6-9).

    Phone-only: unexpected fields (e.g. a stray `code`) are a 422, so login
    can never be driven or probed through the OTP request endpoint.
    """

    model_config = ConfigDict(extra="forbid")

    phone: str = Field(pattern=INDIAN_MOBILE_PATTERN)


class OTPVerify(BaseModel):
    phone: str = Field(pattern=INDIAN_MOBILE_PATTERN)
    code: str = Field(pattern=r"^\d{6}$")
    # Declared account type, applied ONLY when this verify registers a new
    # account (ignored for existing accounts). Grants no posting right.
    account_type: Literal["BUYER", "OWNER", "DEALER", "BROKER"] | None = None


class EmailOTPRequest(BaseModel):
    """Email OTP login request: email only; no debug_code or user-supplied OTP."""

    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=3, max_length=254)


class EmailOTPRequestOut(BaseModel):
    """POST /auth/email/otp/request success body. Identical for every address
    (no account enumeration) and never carries the code or a debug field."""

    message: str
    expires_in_seconds: int


class EmailOTPVerify(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=3, max_length=254)
    code: str = Field(pattern=r"^\d{6}$")
    account_type: Literal["BUYER", "OWNER", "DEALER", "BROKER"] | None = None


class GoogleAuthIn(BaseModel):
    id_token: str = Field(min_length=1, max_length=4096)


class TokenOut(BaseModel):
    access_token: str
    refresh_token: str | None = None
    token_type: str = "bearer"
    expires_in: int
    user_id: int
    role: str | None
    profile_completed: bool = False
    available_roles: list[str] = Field(default_factory=list)
    pending_role: str | None = None
    owner_payment_prompt_seen_at: datetime | None = None
    dealer_payment_prompt_seen_at: datetime | None = None


class EmailOTPVerifyOut(BaseModel):
    """Response from POST /auth/email/otp/verify.

    - Existing user: `requires_registration=False`, full `access_token` /
      `refresh_token` / `user_id` session returned.
    - New email: `requires_registration=True`, NO user row created, NO session
      issued; returns short-lived single-use `registration_token` bound to DB.
    """

    requires_registration: bool = False
    registration_token: str | None = None
    registration_expires_in: int | None = None
    verified_email: str | None = None
    access_token: str | None = None
    refresh_token: str | None = None
    token_type: str = "bearer"
    expires_in: int | None = None
    user_id: int | None = None
    role: str | None = None
    profile_completed: bool = False
    available_roles: list[str] = Field(default_factory=list)
    pending_role: str | None = None
    owner_payment_prompt_seen_at: datetime | None = None
    dealer_payment_prompt_seen_at: datetime | None = None


class CompleteEmailRegistrationIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    registration_token: str = Field(min_length=16, max_length=2048)
    display_name: str = Field(min_length=1, max_length=255)
    phone: str = Field(min_length=10, max_length=20)
    role: Literal["BUYER", "OWNER", "DEALER", "BROKER"] | None = None

    @field_validator("phone")
    @classmethod
    def validate_phone(cls, v: str) -> str:
        cleaned = (v or "").strip().replace(" ", "")
        if not re.fullmatch(INDIAN_MOBILE_PATTERN, cleaned):
            raise ValueError("phone must be a valid Indian mobile number (+91 followed by 10 digits)")
        return cleaned


class CompleteEmailRegistrationOut(BaseModel):
    token: TokenOut
    user: "MeOut"


class CompleteRegistrationIn(BaseModel):
    display_name: str = Field(min_length=1, max_length=255)
    email: str | None = Field(default=None, max_length=255)
    phone: str | None = Field(default=None, max_length=20)
    role: Literal["BUYER", "OWNER", "DEALER", "BROKER"] | None = None

    @field_validator("phone")
    @classmethod
    def validate_phone(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip().replace(" ", "")
        if not cleaned:
            return None
        if not re.fullmatch(INDIAN_MOBILE_PATTERN, cleaned):
            raise ValueError("phone must be a valid Indian mobile number (+91 followed by 10 digits)")
        return cleaned

    @field_validator("email")
    @classmethod
    def validate_email(cls, v: str | None) -> str | None:
        if v is None:
            return None
        trimmed = v.strip()
        if not trimmed:
            return ""
        import re as _re
        if not _re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", trimmed):
            raise ValueError("email is not a valid address")
        return trimmed.lower()

    @field_validator("display_name")
    @classmethod
    def validate_display_name(cls, v: str) -> str:
        trimmed = v.strip()
        if not trimmed:
            raise ValueError("display_name cannot be empty or whitespace-only")
        if len(trimmed) > 255:
            raise ValueError("display_name cannot exceed 255 characters")
        return trimmed


class RefreshTokenIn(BaseModel):
    refresh_token: str = Field(min_length=1, max_length=512)


class PosterPlanOut(BaseModel):
    subscription_id: int
    plan_code: str
    plan_name: str
    source: str | None = None
    end_date: datetime | None = None
    is_trial: bool = False


class CapabilitiesOut(BaseModel):
    """Backend-authoritative capabilities (Owner and Dealer can coexist)."""
    buyer: bool
    poster_type: str | None
    owner: bool
    dealer: bool
    poster_plan_status: Literal["NONE", "ACTIVE", "TRIAL", "INACTIVE"]
    poster_plan: PosterPlanOut | None = None
    can_post: bool = False
    active_mode: str | None
    allowed_modes: list[str]
    available_roles: list[str] = Field(default_factory=list)
    switchable_roles: list[str] = Field(default_factory=list)
    pending_role: str | None = None


class PosterTypeConvertIn(BaseModel):
    poster_type: Literal["OWNER", "BROKER", "DEALER"]
    reason: str = Field(min_length=1, max_length=500)


class PosterTypeConvertOut(BaseModel):
    user_id: int
    old_poster_type: str
    new_poster_type: str
    reason: str
    converted_at: datetime
    converted_by: int
    revoked_locality_grants: int


class MeOut(BaseModel):
    id: int
    display_name: str
    phone: str | None = None
    email: str | None = None
    email_verified: bool = False
    role: str | None
    providers: list[str]
    is_admin: bool
    profile_completed: bool = False
    available_roles: list[str] = Field(default_factory=list)
    capabilities: CapabilitiesOut | None = None
    pending_role: str | None = None
    owner_payment_prompt_seen_at: datetime | None = None
    dealer_payment_prompt_seen_at: datetime | None = None
    saved_location: "UserLocationOut | None" = None


class UserLocationIn(BaseModel):
    """Authenticated user's saved current/preferred location (personalization only)."""

    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    formatted_address: str | None = Field(default=None, max_length=500)
    house_or_building: str | None = Field(default=None, max_length=150)
    street: str | None = Field(default=None, max_length=255)
    locality: str | None = Field(default=None, max_length=255)
    sub_locality: str | None = Field(default=None, max_length=255)
    city: str | None = Field(default=None, max_length=150)
    district: str | None = Field(default=None, max_length=150)
    state: str | None = Field(default=None, max_length=100)
    postal_code: str | None = Field(default=None, max_length=10)
    country: str = Field(default="India", max_length=100)
    location_source: Literal["GPS", "MANUAL"] = "MANUAL"
    permission_status: Literal["GRANTED", "DENIED", "UNAVAILABLE", "SKIPPED", "UNKNOWN"] = "UNKNOWN"
    is_verified: bool = False

    @field_validator(
        "formatted_address",
        "house_or_building",
        "street",
        "locality",
        "sub_locality",
        "city",
        "district",
        "state",
        "country",
        mode="before",
    )
    @classmethod
    def _clean_text(cls, v):
        if v is None:
            return None
        s = " ".join(str(v).split()).strip()
        return s or None

    @field_validator("postal_code", mode="before")
    @classmethod
    def _clean_postal_code(cls, v):
        if v is None:
            return None
        s = "".join(str(v).split()).strip()
        return s or None

    @model_validator(mode="after")
    def _validate_location_payload(self):
        if self.country is None:
            self.country = "India"
        has_lat = self.latitude is not None
        has_lng = self.longitude is not None
        if has_lat != has_lng:
            raise ValueError("Both latitude and longitude must be provided together")
        if self.postal_code and self.country.lower() == "india" and not is_valid_indian_pincode(self.postal_code):
            raise ValueError(INDIAN_PINCODE_ERROR)
        has_place = any(
            getattr(self, field)
            for field in ("formatted_address", "locality", "city", "district", "state", "postal_code")
        )
        if not has_place and not (has_lat and has_lng):
            raise ValueError("Provide a valid location address, city/district/state, or coordinates")
        return self


class UserLocationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    user_id: int
    latitude: float | None = None
    longitude: float | None = None
    formatted_address: str | None = None
    house_or_building: str | None = None
    street: str | None = None
    locality: str | None = None
    sub_locality: str | None = None
    city: str | None = None
    district: str | None = None
    state: str | None = None
    postal_code: str | None = None
    country: str = "India"
    location_source: Literal["GPS", "MANUAL"] = "MANUAL"
    permission_status: Literal["GRANTED", "DENIED", "UNAVAILABLE", "SKIPPED", "UNKNOWN"] = "UNKNOWN"
    is_verified: bool = False
    created_at: datetime | None = None
    updated_at: datetime | None = None


MeOut.model_rebuild()


class AdminGrant(BaseModel):
    user_id: int


class ErrorOut(BaseModel):
    detail: str


# --- Buyer V1 public discovery (Phase 6B) -------------------------------------


class ListingCard(BaseModel):
    listing_id: int
    title: str
    price_paise: int
    price_period: str
    price_display: str
    transaction_type: str
    property_type: str
    property_subtype: str | None = None
    property_type_label: str | None = None
    posted_as: Literal["OWNER", "MEDIATOR"] = "OWNER"
    construction_status: str | None
    description: str | None
    area_value: int | None
    area_unit: str | None
    bedrooms: int | None
    bathrooms: int | None
    address_line: str | None
    locality: str
    sub_locality: str | None = None
    city: str
    district: str | None = None
    state: str | None = None
    state_code: str | None = None
    pincode: str
    location_label: str
    cover_image_url: str | None
    photo_count: int = 0
    distance_km: float | None = None
    contact_accessible: bool | None = None
    contact_access_reason: str | None = None
    own_listing: bool = False


class ListingsResponse(BaseModel):
    items: list[ListingCard]
    page: int
    page_size: int
    total: int


class SearchSuggestionItem(BaseModel):
    kind: Literal["PROPERTY_TYPE", "BHK", "AMENITY", "LOCATION", "LISTING"]
    label: str
    subtitle: str | None = None
    query: str
    property_type: str | None = None
    bedrooms: int | None = None
    state: str | None = None
    district: str | None = None
    city: str | None = None
    locality: str | None = None
    pincode: str | None = None
    listing_id: int | None = None
    price_display: str | None = None
    cover_image_url: str | None = None


class SearchSuggestionsResponse(BaseModel):
    suggestions: list[SearchSuggestionItem]


class BrokerProfileOut(BaseModel):
    """The authenticated agent (role BROKER). ``unavailable`` names facts the
    backend has no source for yet; they are omitted, never invented."""

    user_id: int
    display_name: str
    role: Literal["BROKER"]
    covered_location_count: int
    unavailable: list[str]


class BrokerDashboardOut(BaseModel):
    """Real counts only. Metrics without a backend source are null and listed
    in ``unavailable`` (coverage limit, subscription, leads, earnings)."""

    available_property_count: int
    covered_location_count: int
    coverage_limit: int | None = None
    subscription: dict | None = None
    new_lead_count: int | None = None
    earnings: int | None = None
    unavailable: list[str]


class BrokerLocationOut(BaseModel):
    """One covered postcode (an unexpired broker_postcode_access_current row)."""

    postcode_id: int
    pincode: str
    locality: str
    city: str
    expires_at: datetime | None = None


class BrokerLocationsResponse(BaseModel):
    items: list[BrokerLocationOut]
    total: int


class ListingPhotoOut(BaseModel):
    """One gallery photo with its stable media id, order, and category.

    ``id`` is the ``property_media`` primary key — the frontend must use it
    (not the URL) to track removals, cover selection, and ordering in Edit
    mode. Cover = ``order_index`` 0 (``is_cover`` mirrors that rule).
    """

    id: int
    url: str
    category: str | None = None
    order_index: int = 0
    is_cover: bool = False
    moderation_status: str = "APPROVED"
    moderation_reason: str | None = None


class ListingDetail(ListingCard):
    gallery: list[str]
    photos: list[ListingPhotoOut] = Field(default_factory=list)
    verification_status: str
    listing_status: str
    # Phone-sanitized owner display name (null when the owner has no safe
    # saved name — e.g. the phone-number default). Never a phone number.
    owner_name: str | None = None
    # Owner-entered details (null when the owner did not provide them).
    furnishing: str | None = None
    facing: str | None = None
    floor_on: str | None = None
    total_floors: int | None = None
    # Exact map location. Populated ONLY for authorised viewers (signed-in
    # buyers; dealers whose plan covers the listing) by the router; guests
    # always get null here (see listings.attach_exact_location). Null too for
    # legacy listings that have no saved pin.
    latitude: float | None = None
    longitude: float | None = None
    google_place_id: str | None = None
    formatted_address: str | None = None
    # Owner-declared RERA registration (format-checked only; null = not
    # answered). Public listing information, shown on the detail page.
    has_rera: bool | None = None
    rera_number: str | None = None


class ContactRevealOut(BaseModel):
    phone: str


class ListingContactRevealOut(ContactRevealOut):
    """Buyer/agent reveal of a listing contact number. Adds the poster's
    public-safe display name (null when the poster has no safe saved name;
    never phone-based), the listing classification (OWNER/MEDIATOR), and
    whether the listing is the caller's own (an owner
    in buyer mode: no lead, and calls/visits on it are not tracked)."""

    owner_name: str | None = None
    posted_as: Literal["OWNER", "MEDIATOR"] = "OWNER"
    own_listing: bool = False
    # Phase 3 (additive): how this reveal was entitled. ALREADY_UNLOCKED |
    # UNLOCKED_FREE | UNLOCKED_CREDIT | UNLOCKED_PLAN (legacy buyer plan) |
    # DEALER_AREA (agent locality access, no buyer unlock) | OWN_LISTING.
    unlock_status: str | None = None
    free_unlocks_remaining: int | None = None
    credit_balance: int | None = None


class ContactCreditPackOut(BaseModel):
    code: str
    credits: int
    price_paise: int | None = None  # null until an admin sets the (undecided) price
    currency: str
    available: bool


class LegacyBuyerPlanOut(BaseModel):
    plan_code: str
    plan_name: str
    lead_limit: int | None = None
    leads_used: int
    leads_remaining: int | None = None
    valid_until: datetime | None = None


class ContactEntitlementOut(BaseModel):
    free_unlocks_total: int
    free_unlocks_used: int
    free_unlocks_remaining: int
    credit_balance: int
    purchased_credits_total: int = 0
    purchased_credits_used: int = 0
    purchased_credits_remaining: int = 0
    total_credits_granted: int = 0
    total_credits_used: int = 0
    total_credits_remaining: int = 0
    expires_at: datetime | None = None
    unlocked_properties: int
    legacy_plan: LegacyBuyerPlanOut | None = None
    pack: ContactCreditPackOut


class ContactUnlockOut(BaseModel):
    listing_id: int
    unlocked: bool
    source: str | None = None
    unlocked_at: datetime | None = None


class ContactUnlocksResponse(BaseModel):
    items: list[ContactUnlockOut]
    page: int
    page_size: int
    total: int


class ContactLedgerEntryOut(BaseModel):
    id: int
    entry_type: str
    credits_delta: int
    free_delta: int
    balance_after: int
    payment_id: int | None = None
    listing_id: int | None = None
    created_at: datetime


class ContactLedgerResponse(BaseModel):
    items: list[ContactLedgerEntryOut]
    page: int
    page_size: int
    total: int


class ContactCreditPackIn(BaseModel):
    price_paise: int = Field(ge=100, le=100_000_000)
    active: bool = True
    note: str | None = Field(default=None, max_length=500)


class EnquiryCreate(BaseModel):
    property_listing_id: int
    message: str | None = Field(default=None, max_length=2000)


class EnquiryListingSnapshot(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    title: str
    price_paise: int
    price_period: str
    posted_as: Literal["OWNER", "MEDIATOR"] = "OWNER"


class BuyerEnquiryListingSnapshot(EnquiryListingSnapshot):
    """Buyer-side enquiry snapshot (CONTRACT §A): what the Messages tab shows.
    Owner, visit and viewed snapshots are separate classes."""

    price_display: str | None = None
    property_type: str | None = None
    locality: str | None = None
    city: str | None = None
    cover_image_url: str | None = None


class EnquiryMessageOut(BaseModel):
    """One message on an enquiry thread, from the buyer or the listing owner.
    ``sender`` is derived server-side from the stored sender id (never from
    the client) and is the only sender information exposed: no user ids or
    phones. id/created_at are null only for the opening message of an
    enquiry created before messages were stored."""

    id: int | None = None
    body: str
    sender: Literal["BUYER", "OWNER"] = "BUYER"
    created_at: datetime | None = None


class OwnerMessageIn(BaseModel):
    """An owner reply on one of their leads: 1-2000 characters after trimming."""

    message: str = Field(min_length=1, max_length=2000)

    @field_validator("message")
    @classmethod
    def _trimmed_non_empty(cls, v: str) -> str:
        trimmed = v.strip()
        if not trimmed:
            raise ValueError("message cannot be empty")
        return trimmed


class EnquiryOut(BaseModel):
    id: int
    property_listing_id: int
    message: str | None
    status: str
    closing_reason: str | None
    # Explicit UTC creation time; null for enquiries created before the
    # timestamp existed (their real time is unknown, never fabricated).
    created_at: datetime | None = None
    # Thread summary (D1). `messages` is the full thread on POST and GET
    # detail, null on list items.
    message_count: int = 0
    last_message: str | None = None
    last_message_at: datetime | None = None
    messages: list[EnquiryMessageOut] | None = None
    listing: BuyerEnquiryListingSnapshot


class EnquiriesResponse(BaseModel):
    items: list[EnquiryOut]
    page: int
    page_size: int
    total: int


class OwnerLeadListingSnapshot(EnquiryListingSnapshot):
    """Owner-side listing snapshot: the shared enquiry snapshot plus the
    listing's real property_type, so lead screens never infer a type from
    the title. Owner endpoints only; buyer snapshots are unchanged."""

    property_type: str | None = None
    locality: str | None = None
    city: str | None = None


class OwnerLeadOut(BaseModel):
    """One buyer enquiry visible to its owner (P3 leads MVP).

    Phone numbers are NEVER included: the buyer's contact stays hidden until
    an explicitly authorized reveal. buyer_display_name is the buyer's own
    chosen name, or null when they have none — phone-registered accounts
    default display_name to the phone number, and that default (or any
    phone-shaped name) is always withheld.

    Historical leads are kept: listing_removed is true when the owner has
    since removed (soft-deleted) the listing; the snapshot still carries its
    real stored title and price.
    """

    id: int
    property_listing_id: int
    buyer_user_id: int
    buyer_display_name: str | None = None
    # Who sent the lead: BUYER, or BROKER (an agent). Recorded from the
    # sender's role when the enquiry was created.
    source_role: Literal["BUYER", "BROKER"] = "BUYER"
    listing_removed: bool = False
    message: str | None
    status: str
    closing_reason: str | None
    # Same contract as EnquiryOut.created_at (explicit UTC, or null = unknown).
    created_at: datetime | None = None
    message_count: int = 0
    last_message: str | None = None
    last_message_at: datetime | None = None
    listing: OwnerLeadListingSnapshot


class OwnerLeadDetailOut(OwnerLeadOut):
    """GET /owner/leads/{id}: the lead plus the buyer's full message thread.
    Private lead notes are NOT included (separate owner-only endpoint)."""

    messages: list[EnquiryMessageOut] = Field(default_factory=list)


class OwnerLeadsResponse(BaseModel):
    items: list[OwnerLeadOut]
    page: int
    page_size: int
    total: int


class OwnerLeadUpdate(BaseModel):
    """Owner-side status transition. Only the existing lifecycle statuses are
    accepted. Closing (D5) requires one of the four outcomes; a reason with
    any other status is rejected — both as 422. There is no LOST status."""

    status: Literal["NEW", "CONTACTED", "CLOSED"]
    closing_reason: Literal["Rented", "Sold", "Leased", "Not Converted"] | None = None

    @model_validator(mode="after")
    def _reason_only_when_closing(self):
        if self.status == "CLOSED" and self.closing_reason is None:
            raise ValueError("closing_reason is required to close a lead")
        if self.status != "CLOSED" and self.closing_reason is not None:
            raise ValueError("closing_reason is only allowed when closing a lead")
        return self


class LeadNoteIn(BaseModel):
    """A private owner note (D4): 1-2000 characters after trimming."""

    body: str = Field(min_length=1, max_length=2000)

    @field_validator("body")
    @classmethod
    def _trimmed_non_empty(cls, v: str) -> str:
        trimmed = v.strip()
        if not trimmed:
            raise ValueError("note cannot be empty")
        return trimmed


class LeadNoteOut(BaseModel):
    id: int
    body: str
    created_at: datetime | None = None


class LeadNotesResponse(BaseModel):
    items: list[LeadNoteOut]
    total: int


class CallEventOut(BaseModel):
    """One "Call button tapped" event (D2) — never a completed call."""

    id: int
    property_listing_id: int
    created_at: datetime


class CallEventItem(CallEventOut):
    # Public card of the listing, or null when it is no longer publicly visible.
    listing: ListingCard | None = None


class CallEventsResponse(BaseModel):
    items: list[CallEventItem]
    page: int
    page_size: int
    total: int


class ListingStatusUpdate(BaseModel):
    """Explicit owner-driven listing-status transition.

    AVAILABLE -> CLOSED (archive) | CLOSED -> AVAILABLE (publish, VERIFIED
    only) | AVAILABLE -> SOLD/RENTED/LEASED (deal close, VERIFIED only,
    terminal). Same-state repeats are idempotent. closed_reason is stored
    when supplied (cleared on republish to AVAILABLE when omitted).
    """

    status: Literal["AVAILABLE", "CLOSED", "SOLD", "RENTED", "LEASED"]
    closed_reason: str | None = Field(default=None, max_length=500)


class VerificationRejectIn(BaseModel):
    """Optional reason for an explicit PENDING -> REJECTED transition."""

    reason: str | None = Field(default=None, max_length=500)


# --- Property visits (buyer/owner scheduled viewings) --------------------------

_VISIT_STATUSES = {"PENDING", "REQUESTED", "PROPOSED", "CONFIRMED", "REJECTED", "DECLINED", "CANCELLED", "COMPLETED"}


class VisitCreate(BaseModel):
    """Buyer schedules a visit on a verified, available listing."""

    property_listing_id: int
    scheduled_at: datetime
    note: str | None = Field(default=None, max_length=2000)


class OwnerVisitCreate(BaseModel):
    """Owner proposes a visit to a buyer with an existing enquiry or contact
    relationship on one of the owner's listings."""

    property_listing_id: int
    buyer_user_id: int
    scheduled_at: datetime
    note: str | None = Field(default=None, max_length=2000)


class VisitUpdate(BaseModel):
    """Status-transition a visit (strict Phase 5). At least one field is
    required; actor permissions and the state machine are enforced in the
    service. `scheduled_at` / `note` are kept for contract compatibility but
    every time or note edit is refused with 422 (proposals and confirmed
    visits are immutable). REJECTED is the poster's answer to a PENDING
    visit; DECLINED remains valid only for legacy REQUESTED/PROPOSED rows."""

    scheduled_at: datetime | None = None
    status: Literal["CONFIRMED", "REJECTED", "DECLINED", "CANCELLED", "COMPLETED"] | None = None
    note: str | None = Field(default=None, max_length=2000)

    @model_validator(mode="after")
    def _at_least_one(self):
        if self.scheduled_at is None and self.status is None and self.note is None:
            raise ValueError("scheduled_at, status or note is required")
        return self


class VisitListingSnapshot(EnquiryListingSnapshot):
    """Visit-only listing snapshot (CONTRACT §C)."""

    property_type: str | None = None
    locality: str | None = None
    city: str | None = None


class VisitActionsOut(BaseModel):
    """What the AUTHENTICATED viewer may do with this visit right now,
    computed server-side from the visit status, the viewer's side (the
    stored buyer vs the stored owner — a dealer acting as owner is the owner
    side) and whether the lead is closed, using the same rule table that
    authorises PATCH /buyer|owner/visits/{id}. Each flag maps to exactly one
    PATCH status: can_confirm -> CONFIRMED, can_reject -> REJECTED (Phase 5
    PENDING), can_decline -> DECLINED (legacy REQUESTED/PROPOSED),
    can_cancel -> CANCELLED, can_complete -> COMPLETED. All false for
    terminal statuses and closed leads; repeating the current status is
    never advertised. A display hint only: the server re-checks every PATCH."""

    can_confirm: bool
    can_reject: bool
    can_decline: bool
    can_cancel: bool
    can_complete: bool


class VisitOut(BaseModel):
    """One scheduled viewing. No phone numbers. Names (D6) are the buyer's
    chosen name and the owner's public name — null when there is none, never
    phone-based. rescheduled_at (explicit UTC) is set when the time changes
    and cleared when the status changes; `note` is visible to both parties.
    `actions` is specific to the authenticated viewer (see VisitActionsOut)."""

    id: int
    property_listing_id: int
    buyer_user_id: int
    owner_user_id: int
    buyer_display_name: str | None = None
    owner_display_name: str | None = None
    scheduled_at: datetime
    status: str
    initiator: str
    # Who requested the visit: BUYER or BROKER (agent). Null for owner
    # proposals and visits from before the role was recorded.
    requester_role: str | None = None
    note: str | None
    listing: VisitListingSnapshot
    created_at: datetime | None = None
    updated_at: datetime | None = None
    rescheduled_at: datetime | None = None
    actions: VisitActionsOut


class VisitsResponse(BaseModel):
    items: list[VisitOut]
    page: int
    page_size: int
    total: int


# --- Buyer viewed properties (Phase 8) ---------------------------------------

class ViewedPropertyOut(BaseModel):
    """Viewed property record: the buyer's own row plus the listing's public
    card (same fields as search/saved). No phone numbers or other private
    contact data. viewed_at is explicit UTC."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    property_listing_id: int
    buyer_user_id: int
    viewed_at: datetime
    listing: ListingCard


class ViewedPropertiesResponse(BaseModel):
    items: list[ViewedPropertyOut]
    page: int
    page_size: int
    total: int


# --- Owner V1 listing management (Phase 7) ------------------------------------

_TX_TYPES = {"BUY", "RESALE", "RENT", "LEASE"}
_PROP_TYPES = {"APARTMENT", "VILLA", "HOUSE", "COMMERCIAL", "PLOT", "AGRICULTURAL_LAND"}
_CONST_STATUSES = {"READY_TO_MOVE", "UNDER_CONSTRUCTION", "NEW_LAUNCH"}

# Closed vocabularies for the RENT form (labels verified against the
# 7-step frontend; canonical DB values on the right).
_FURNISHING_LABELS = {
    "unfurnished": "UNFURNISHED",
    "semi-furnished": "SEMI_FURNISHED",
    "semi furnished": "SEMI_FURNISHED",
    "furnished": "FURNISHED",
}
_POWER_LABELS = {"none": "NONE", "partial": "PARTIAL", "full": "FULL"}
_MAINT_PERIOD_LABELS = {"monthly": "MONTHLY", "quarterly": "QUARTERLY", "yearly": "YEARLY"}
_TENANT_LABELS = {"family": "FAMILY", "bachelor": "BACHELOR", "company": "COMPANY", "any": "ANY"}
_OWNERSHIP_LABELS = {
    "freehold": "FREEHOLD",
    "leasehold": "LEASEHOLD",
    "co-operative society": "COOPERATIVE_SOCIETY",
    "cooperative society": "COOPERATIVE_SOCIETY",
    "power of attorney": "POWER_OF_ATTORNEY",
}
# Canonical age bands use an en-dash; accept hyphen-minus equivalents too.
_AGE_BANDS = {"0–1 Year", "1–5 Years", "5–10 Years", "10+ Years"}
# Legacy codes sent by a website build from 9 Dec 2026 (each was rejected
# with a 422). Accepted only as exact aliases of the canonical labels above;
# the stored value is always the canonical label and anything else is still
# rejected.
_AGE_BAND_ALIASES = {"0_1": "0–1 Year", "1_5": "1–5 Years", "5_10": "5–10 Years", "10_PLUS": "10+ Years"}
_OPEN_SIDES = {"1", "2", "3", "3+"}
_OVERLOOKING = {"Pool", "Park", "Club", "Main Road", "Sea Facing", "Others"}
_FACING = {"North", "South", "East", "West", "North-East", "North-West", "South-East", "South-West"}
_MEDIA_CATEGORIES = {"Living Room", "Bedroom", "Kitchen", "Bathroom", "Balcony", "Exterior", "Floor Plan"}

# Explicit month mappings for the frontend's duration chips.
_LOCK_IN_MONTHS = {"none": None, "6 months": 6, "1 year": 12, "2 years": 24}
_AGREEMENT_MONTHS = {"11 months": 11, "1 year": 12, "2 years": 24, "3 years": 36, "5 years": 60}

_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")

# Chennai-only pincode rule: every listing pincode must be exactly six
# numeric digits in the inclusive range 600001–600118 or an explicitly
# approved extra pincode (below). Single source of truth for both
# OwnerListingCreate and OwnerListingUpdate — direct API calls cannot
# bypass it. Pincodes stay
# strings end-to-end (never int-converted) so leading zeros survive.
CHENNAI_PINCODE_MIN = 600001
CHENNAI_PINCODE_MAX = 600118
CHENNAI_PINCODE_PATTERN = r"^\d{6}$"
# Verified Chennai-service-area pincodes OUTSIDE the base range, approved one
# by one (never a wider numeric maximum, never gap-filling):
#   600119  Sholinganallur S.O (India Post, CHENNAI district) - approved.
# Deliberately NOT approved: 600120-600124, 600126+ (other districts) and
# 600125 (Mugalivakkam/Manapakkam, CHENNAI district, not in the picker).
# Approved service localities INSIDE the base range need no entry here:
# 600045 Tambaram and 600100 Medavakkam (CHENGALPATTU postal district) were
# explicitly approved for the Chennai service area and are accepted by the
# range. The mobile and website owner forms mirror this rule: change them in
# the same release as this set.
# TEMPORARILY DISABLED — Chennai area seeding paused.
# The approval below is commented out, so the rule is exactly 600001-600118
# again (matching the mobile and website owner forms). To restore: swap the
# two pairs of lines back.
# CHENNAI_APPROVED_EXTRA_PINCODES: frozenset[str] = frozenset({"600119"})
# CHENNAI_PINCODE_ERROR = "Please enter a valid Chennai pincode (600001 to 600118, or 600119)."
CHENNAI_APPROVED_EXTRA_PINCODES: frozenset[str] = frozenset()
CHENNAI_PINCODE_ERROR = (
    "Please enter a valid pincode between 600001 and 600118."
)

# Pan-India listing pincode policy: exactly 6 numeric digits, first digit 1-9.
INDIAN_PINCODE_PATTERN = r"^[1-9]\d{5}$"
INDIAN_PINCODE_ERROR = "Please enter a valid 6-digit Indian pincode."


def is_valid_indian_pincode(value: str | None) -> bool:
    """True when ``value`` is a 6-digit Indian PIN code starting with 1-9."""
    s = str(value or "").strip()
    return bool(re.fullmatch(INDIAN_PINCODE_PATTERN, s))


# --- RERA registration number (optional, owner-declared) -----------------------
# Each State/UT RERA authority uses its own format, and several states have
# changed format over time, e.g. "P51700000001" (MahaRERA), "PRM/KA/RERA/1251/
# 309/PR/171014/000287" (Karnataka), "TN/29/Building/0007/2017" (Tamil Nadu),
# "RC/REP/HARERA/GGM/123/2019" (Haryana). There is no single official pattern
# and no public verification API, so a per-state regex would wrongly reject
# real numbers. The rule is therefore deliberately STRUCTURAL ONLY:
#   - 6..50 characters after trimming, upper-cased, inner whitespace collapsed
#   - only A-Z, 0-9 and the separators / - . _ ( ) and space
#   - starts and ends with a letter or digit, and contains at least one digit
#   - no two separators in a row (catches "//" and "--" typos)
# Passing this check means "plausibly formatted", NEVER "registered": the API
# and the app must not describe a number as verified with RERA.
RERA_NUMBER_MAX_LENGTH = 50
RERA_NUMBER_ERROR = (
    "Enter a valid RERA registration number (6-50 letters, digits and / - . _ ( ) only)."
)
RERA_REQUIRED_ERROR = "RERA registration number is required when the property has RERA registration."
RERA_NOT_ALLOWED_ERROR = "Remove the RERA registration number or answer Yes to RERA registration."
_RERA_RE = re.compile(r"^[A-Z0-9](?:[A-Z0-9]|[/\-._() ](?![/\-._ ])){4,48}[A-Z0-9)]$")


def normalize_rera_number(value: str | None) -> str | None:
    """Trim/upper-case a RERA number and check its structure; '' -> None.
    Raises ValueError(RERA_NUMBER_ERROR) for a malformed non-empty value."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(RERA_NUMBER_ERROR)
    s = " ".join(value.split()).upper()
    if not s:
        return None
    if len(s) > RERA_NUMBER_MAX_LENGTH or not _RERA_RE.fullmatch(s) or not re.search(r"\d", s):
        raise ValueError(RERA_NUMBER_ERROR)
    return s


def normalize_indian_pincode(value: str | None) -> str | None:
    """Validate and trim an Indian 6-digit PIN code; None passes through."""
    if value is None:
        return None
    s = str(value).strip()
    if not s or not is_valid_indian_pincode(s):
        raise ValueError(INDIAN_PINCODE_ERROR)
    return s


def is_chennai_service_pincode(value: str) -> bool:
    """The single Chennai service-area pincode policy: six digits, inside the
    base range or explicitly approved. Used by owner listings (create/update)
    and the locality catalog loader, so they can never disagree."""
    s = str(value or "").strip()
    if not re.fullmatch(r"\d{6}", s):
        return False
    return CHENNAI_PINCODE_MIN <= int(s) <= CHENNAI_PINCODE_MAX or s in CHENNAI_APPROVED_EXTRA_PINCODES


def normalize_chennai_pincode(value: str | None) -> str | None:
    """Validate a listing pincode: exactly six digits within the Chennai
    service area (is_chennai_service_pincode). Returns the trimmed string
    unchanged. ``None`` passes through
    (optional update fields); empty/whitespace and out-of-range values raise
    ValueError (→ 422)."""
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        raise ValueError(CHENNAI_PINCODE_ERROR)
    if not is_chennai_service_pincode(s):
        raise ValueError(CHENNAI_PINCODE_ERROR)
    return s


def _normalize_label(value: str | None, mapping: dict[str, str | None], field: str) -> str | None:
    """Map a frontend chip label to its canonical DB value (case-insensitive)."""
    if value is None:
        return None
    key = " ".join(str(value).strip().split()).lower()
    if key in mapping:
        return mapping[key]
    raise ValueError(f"{field} must be one of {sorted(mapping)}")


def normalize_available_from(value: str | date | None) -> date | None:
    """Normalize frontend available-from labels to a DATE (UTC-based).

    Supported (verified against the 7-step form plus required aliases):
    Immediately/Today/Tomorrow/Within 1 Week/Within 15 Days/Within 1 Month,
    generic "Within N day(s)/week(s)/month(s)", "DD Mon YYYY" ("25 Sep 2026"),
    and ISO "YYYY-MM-DD". Anything else raises ValueError (→ 422).
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    s = " ".join(str(value).strip().split())
    if not s:
        return None
    low = s.lower()
    today = datetime.now(timezone.utc).date()
    if low in ("immediately", "today"):
        return today
    if low == "tomorrow":
        return today + timedelta(days=1)
    m = re.fullmatch(r"within\s+(\d+)\s+days?", low)
    if m:
        return today + timedelta(days=int(m.group(1)))
    m = re.fullmatch(r"within\s+(\d+)\s+weeks?", low)
    if m:
        return today + timedelta(weeks=int(m.group(1)))
    m = re.fullmatch(r"within\s+(\d+)\s+months?", low)
    if m:
        return today + timedelta(days=30 * int(m.group(1)))
    try:
        return date.fromisoformat(s)
    except ValueError:
        pass
    for fmt in ("%d %b %Y", "%d %B %Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    raise ValueError(
        "available_from must be Immediately/Today/Tomorrow, "
        "'Within N days/weeks/months', 'DD Mon YYYY', or YYYY-MM-DD"
    )


def normalize_posted_as(value: str | None) -> str | None:
    """Normalize OWNER / MEDIATOR listing classification."""
    if value is None:
        return None
    s = " ".join(str(value).strip().split()).upper()
    if s in ("OWNER", "MEDIATOR"):
        return s
    raise ValueError("posted_as must be OWNER or MEDIATOR")


def normalize_indian_phone(value: str | None) -> str | None:
    """Accept +91/91-prefixed or bare 10-digit Indian mobiles (6-9 start),
    plus generic +E.164 international numbers; returns canonical form."""
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        raise ValueError("contact_phone cannot be empty")
    has_plus = s.startswith("+")
    digits = re.sub(r"\D", "", s)
    if digits.startswith("91") and len(digits) == 12:
        core = digits[2:]
    elif len(digits) == 10:
        core = digits
    else:
        if has_plus and 6 <= len(digits) <= 15:
            return "+" + digits
        raise ValueError("Enter a valid phone number")
    if not re.fullmatch(r"[6-9]\d{9}", core):
        raise ValueError("Enter a valid 10-digit Indian mobile number")
    return "+91" + core


def _normalize_months(value: int | str | None, mapping: dict[str, int | None], field: str) -> int | None:
    """Accept integer months or an explicit frontend chip label."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{field} must be months or a duration label")
    if isinstance(value, int):
        if value < 0 or value > 65535:
            raise ValueError(f"{field} out of range")
        return value
    key = " ".join(str(value).strip().split()).lower()
    if key in mapping:
        return mapping[key]
    if re.fullmatch(r"\d+", key):
        n = int(key)
        if n > 65535:
            raise ValueError(f"{field} out of range")
        return n
    raise ValueError(f"{field} must be months or one of {sorted(mapping)}")


class RentTermsIn(BaseModel):
    """RENT terms as rupees/labels; service converts to paise/months."""

    security_deposit_rupees: int | None = Field(default=None, ge=0, le=999_999_999_999)
    maintenance_rupees: int | None = Field(default=None, ge=0, le=999_999_999_999)
    maintenance_period: str | None = None
    is_negotiable: bool | None = None
    available_from: str | date | None = None
    tenant_preference: str | None = None
    lock_in_months: int | str | None = None
    agreement_months: int | str | None = None

    @field_validator("maintenance_period", mode="before")
    @classmethod
    def _period(cls, v):
        return _normalize_label(v, _MAINT_PERIOD_LABELS, "maintenance_period")

    @field_validator("tenant_preference", mode="before")
    @classmethod
    def _tenant(cls, v):
        return _normalize_label(v, _TENANT_LABELS, "tenant_preference")

    @field_validator("available_from", mode="before")
    @classmethod
    def _avail(cls, v):
        return normalize_available_from(v)

    @field_validator("lock_in_months", mode="before")
    @classmethod
    def _lockin(cls, v):
        return _normalize_months(v, _LOCK_IN_MONTHS, "lock_in_months")

    @field_validator("agreement_months", mode="before")
    @classmethod
    def _agreement(cls, v):
        return _normalize_months(v, _AGREEMENT_MONTHS, "agreement_months")

    def is_empty(self) -> bool:
        return all(
            getattr(self, f) is None
            for f in ("security_deposit_rupees", "maintenance_rupees", "maintenance_period",
                      "is_negotiable", "available_from", "tenant_preference",
                      "lock_in_months", "agreement_months")
        )


class ListingPhotoIn(BaseModel):
    """One photo: URL (legacy behavior) plus optional category for persistence."""

    url: str = Field(min_length=1, max_length=500)

    url: str = Field(min_length=1, max_length=500)
    category: str | None = Field(default=None, max_length=50)

    @field_validator("category", mode="before")
    @classmethod
    def _category(cls, v):
        if v is None:
            return None
        return normalize_media_category(v)


def normalize_media_category(value: str | None) -> str | None:
    """Canonicalize a photo category (case-insensitive); None stays None."""
    if value is None:
        return None
    key = " ".join(str(value).strip().split())
    if not key:
        return None
    for canonical in _MEDIA_CATEGORIES:
        if key.lower() == canonical.lower():
            return canonical
    raise ValueError(f"category must be one of {sorted(_MEDIA_CATEGORIES)}")


class OwnerListingCreate(BaseModel):
    """Payload sent by the owner when posting a property."""

    title: str = Field(min_length=1, max_length=255)
    transaction_type: str = Field(default="BUY")
    property_type: str = Field(default="APARTMENT")
    property_subtype: str | None = Field(default=None, max_length=64)
    price_rupees: int = Field(ge=1, le=999_999_999_999)  # frontend sends rupees; we convert to paise
    price_period: str = Field(default="TOTAL")  # TOTAL | MONTHLY
    description: str | None = Field(default=None, max_length=5000)
    construction_status: str | None = None
    # Location (free-text; service does best-effort state-aware lookup/create)
    locality: str = Field(min_length=1, max_length=255)
    # City is kept in the location chain (search, cards, dealer areas) but the
    # app no longer asks for it: when omitted, the router derives it from the
    # district (an explicit whitespace-only value is still a 422).
    city: str | None = Field(default=None, min_length=1, max_length=255)
    district: str | None = Field(default=None, max_length=255)
    state: str | None = Field(default=None, max_length=100)
    state_code: str | None = Field(default=None, max_length=10)
    pincode: str = Field(pattern=INDIAN_PINCODE_PATTERN, max_length=10)
    address_line: str | None = Field(default=None, max_length=500)
    sub_locality: str | None = Field(default=None, max_length=255)
    society_name: str | None = Field(default=None, max_length=255)
    house_no: str | None = Field(default=None, max_length=100)
    landmark: str | None = Field(default=None, max_length=255)
    # Exact map pin (Google Maps). Required for a new listing submission and
    # validated as a pair by the service (owner_listings.validate_coordinates);
    # optional here so drafts/partial PATCHes keep working and the service
    # owns the single source of the rule. Ranges are checked here too.
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    # Google Maps reference metadata. google_place_id is informational only
    # (never proof of location); formatted_address is Google's string and
    # never replaces the owner-entered address_line. Blank strings -> None.
    google_place_id: str | None = Field(default=None, max_length=255)
    formatted_address: str | None = Field(default=None, max_length=500)
    # Physical attributes
    area_value: int | None = Field(default=None, ge=1, le=4_294_967_295)
    area_unit: str | None = Field(default=None, max_length=20)
    bedrooms: int | None = Field(default=None, ge=0, le=99)
    bathrooms: int | None = Field(default=None, ge=0, le=99)
    balconies: int | None = Field(default=None, ge=0, le=99)
    built_up_area: int | None = Field(default=None, ge=1, le=4_294_967_295)
    super_built_up_area: int | None = Field(default=None, ge=1, le=4_294_967_295)
    total_floors: int | None = Field(default=None, ge=0, le=65535)
    floor_on: str | None = Field(default=None, max_length=10)
    is_duplex: bool | None = None
    property_age_band: str | None = None
    furnishing: str | None = None
    covered_parking: int | None = Field(default=None, ge=0, le=99)
    open_parking: int | None = Field(default=None, ge=0, le=99)
    open_sides: str | None = Field(default=None, max_length=10)
    overlooking: str | None = Field(default=None, max_length=50)
    power_backup: str | None = None
    facing: str | None = Field(default=None, max_length=20)
    ownership_type: str | None = None
    # Per-listing classification (immutable once created; defaults to OWNER for
    # backward compatibility with legacy clients during staged rollout).
    posted_as: Literal["OWNER", "MEDIATOR"] = "OWNER"
    # Per-listing contact overrides (identity stays in auth_identities)
    contact_phone: str | None = Field(default=None, max_length=20)
    contact_email: str | None = Field(default=None, max_length=255)
    # Terms (persisted for RENT and LEASE listings; non-empty terms on
    # RESALE/BUY are rejected — see service)
    rent_terms: RentTermsIn | None = None
    # Amenity/feature/room NAMES (never client IDs; resolved server-side)
    amenities: list[str] = Field(default_factory=list)
    property_features: list[str] = Field(default_factory=list)
    other_rooms: list[str] = Field(default_factory=list)
    # Media URLs (legacy) + per-photo metadata (category persisted)
    images: list[str] = Field(default_factory=list)
    photos: list[ListingPhotoIn] | None = None
    # Photo-upload readiness: how many photos the listing will have once the
    # client has uploaded every picked file (remote URLs in the payload count
    # too). When set, the listing cannot be auto-verified until
    # POST /owner/listings/{id}/photos/complete confirms them all. Omitted by
    # old clients: their listings keep the legacy rules.
    photos_expected: int | None = Field(default=None, ge=1, le=20)
    # Optional RERA registration (explicit Yes/No; null = not answered).
    has_rera: bool | None = None
    rera_number: str | None = Field(default=None, max_length=80)

    @field_validator("rera_number", mode="before")
    @classmethod
    def _rera_number(cls, v):
        return normalize_rera_number(v)

    @model_validator(mode="after")
    def _rera_pair(self):
        # Yes needs a number; No / unanswered must not carry one (an explicit
        # error, never a silent drop). PATCH sends both keys together.
        if self.has_rera is True and not self.rera_number:
            raise ValueError(RERA_REQUIRED_ERROR)
        if self.has_rera is not True and self.rera_number:
            raise ValueError(RERA_NOT_ALLOWED_ERROR)
        return self

    @field_validator("transaction_type")
    @classmethod
    def validate_tx(cls, v: str | None) -> str | None:
        if v is None:
            return None
        u = v.upper()
        if u not in _TX_TYPES:
            raise ValueError(f"transaction_type must be one of {_TX_TYPES}")
        return u

    @field_validator("property_type")
    @classmethod
    def validate_prop(cls, v: str | None) -> str | None:
        if v is None:
            return None
        u = v.upper()
        if u not in _PROP_TYPES:
            raise ValueError(f"property_type must be one of {_PROP_TYPES}")
        return u

    @field_validator("price_period")
    @classmethod
    def validate_period(cls, v: str | None) -> str | None:
        if v is None:
            return None
        u = v.upper()
        if u not in {"TOTAL", "MONTHLY"}:
            raise ValueError("price_period must be TOTAL or MONTHLY")
        return u

    @field_validator("construction_status")
    @classmethod
    def validate_const(cls, v: str | None) -> str | None:
        if v is None:
            return None
        u = v.upper()
        if u not in _CONST_STATUSES:
            raise ValueError(f"construction_status must be one of {_CONST_STATUSES}")
        return u

    @field_validator("title", "locality", "city", mode="before")
    @classmethod
    def _required_stripped_text(cls, v):
        if v is None:
            return None
        return str(v).strip()

    @field_validator("floor_on", mode="before")
    @classmethod
    def _floor_on_strip(cls, v):
        if v is None:
            return None
        s = str(v).strip()
        return s or None

    @field_validator("district", mode="before")
    @classmethod
    def _district(cls, v):
        if v is None:
            return None
        s = str(v).strip()
        if not s:
            raise ValueError("district cannot be empty; omit it to fall back to city")
        return s

    @field_validator("state", "state_code", "property_subtype", mode="before")
    @classmethod
    def _state_field(cls, v):
        if v is None:
            return None
        s = str(v).strip()
        return s or None

    @field_validator("pincode", mode="before")
    @classmethod
    def _pincode(cls, v):
        return normalize_indian_pincode(v)

    @field_validator("furnishing", mode="before")
    @classmethod
    def _furnishing(cls, v):
        return _normalize_label(v, _FURNISHING_LABELS, "furnishing")

    @field_validator("power_backup", mode="before")
    @classmethod
    def _power(cls, v):
        return _normalize_label(v, _POWER_LABELS, "power_backup")

    @field_validator("ownership_type", mode="before")
    @classmethod
    def _ownership(cls, v):
        return _normalize_label(v, _OWNERSHIP_LABELS, "ownership_type")

    @field_validator("property_age_band", mode="before")
    @classmethod
    def _age_band(cls, v):
        if v is None:
            return None
        alias = _AGE_BAND_ALIASES.get(str(v).strip().upper())
        if alias is not None:
            return alias
        key = " ".join(str(v).strip().split()).lower().replace("-", "–")
        for canonical in _AGE_BANDS:
            if key == canonical.lower():
                return canonical
        raise ValueError(f"property_age_band must be one of {sorted(_AGE_BANDS)}")

    @field_validator("open_sides", mode="before")
    @classmethod
    def _open_sides(cls, v):
        if v is None:
            return None
        s = str(v).strip()
        if s not in _OPEN_SIDES:
            raise ValueError(f"open_sides must be one of {sorted(_OPEN_SIDES)}")
        return s

    @field_validator("overlooking", mode="before")
    @classmethod
    def _overlooking(cls, v):
        if v is None:
            return None
        s = " ".join(str(v).strip().split())
        if s not in _OVERLOOKING:
            raise ValueError(f"overlooking must be one of {sorted(_OVERLOOKING)}")
        return s

    @field_validator("facing", mode="before")
    @classmethod
    def _facing(cls, v):
        if v is None:
            return None
        s = " ".join(str(v).strip().split())
        for canonical in _FACING:
            if s.lower() == canonical.lower():
                return canonical
        raise ValueError(f"facing must be one of {sorted(_FACING)}")

    @field_validator("google_place_id", "formatted_address", mode="before")
    @classmethod
    def _google_text(cls, v):
        if v is None:
            return None
        if not isinstance(v, str):
            raise ValueError("must be a string")
        v = v.strip()
        return v or None

    @field_validator("posted_as", mode="before")
    @classmethod
    def _posted_as(cls, v):
        if v is None:
            return "OWNER"
        return normalize_posted_as(v)

    @field_validator("contact_phone", mode="before")
    @classmethod
    def _phone(cls, v):
        return normalize_indian_phone(v)

    @field_validator("contact_email", mode="before")
    @classmethod
    def _email(cls, v):
        if v is None:
            return None
        s = str(v).strip()
        if not s:
            return None
        if not _EMAIL_RE.fullmatch(s):
            raise ValueError("Enter a valid email address")
        return s

    @model_validator(mode="after")
    def _floor_within_building(self):
        total = self.total_floors
        floor = (self.floor_on or "").strip() if self.floor_on else ""
        if total is not None and re.fullmatch(r"\d+", floor) and int(floor) > total:
            raise ValueError("floor_on cannot exceed total_floors")
        return self


class OwnerListingUpdate(OwnerListingCreate):
    """Partial update payload for PATCH /owner/listings/{id}.

    Every field is optional; only keys present in the request are touched
    (the route passes ``model_dump(exclude_unset=True)`` to the service).
    An explicit null clears a nullable column; an explicit null on a
    non-nullable column (title/price/locality/city/pincode) is a 422 raised
    by the service. ``photos`` is the desired ordered end-state of the
    gallery (cover = index 0); rows whose URL is absent are deleted.
    """

    title: str | None = Field(default=None, min_length=1, max_length=255)
    transaction_type: str | None = None
    property_type: str | None = None
    property_subtype: str | None = Field(default=None, max_length=64)
    price_rupees: int | None = Field(default=None, ge=1, le=999_999_999_999)
    price_period: str | None = None
    locality: str | None = Field(default=None, min_length=1, max_length=255)
    city: str | None = Field(default=None, min_length=1, max_length=255)
    state: str | None = Field(default=None, max_length=100)
    state_code: str | None = Field(default=None, max_length=10)
    pincode: str | None = Field(default=None, pattern=INDIAN_PINCODE_PATTERN, max_length=10)
    # Optional in partial PATCH schema solely so explicit attempts to mutate
    # posted_as pass through exclude_unset=True and are rejected cleanly with 422.
    posted_as: Literal["OWNER", "MEDIATOR"] | None = None

    @field_validator("posted_as", mode="before")
    @classmethod
    def _posted_as_patch(cls, v):
        if v is None:
            raise ValueError("posted_as cannot be changed after listing creation")
        return normalize_posted_as(v)


class RentTermsOut(BaseModel):
    """Persisted RENT terms (paise/months/DATE — canonical DB form)."""

    security_deposit_paise: int | None = None
    maintenance_paise: int | None = None
    maintenance_period: str | None = None
    is_negotiable: bool = False
    available_from: date | None = None
    tenant_preference: str | None = None
    lock_in_months: int | None = None
    agreement_months: int | None = None


class OwnerListingOut(BaseModel):
    """A listing row visible to its owner (all statuses).

    enquiry_count / visit_count are totals (every status) of the owner's own
    enquiries and visits for this listing — counts only, never buyer data.
    removed is true for a listing the owner removed (soft-deleted): it is
    hidden from buyers, but its record stays readable here.
    """

    listing_id: int
    title: str
    transaction_type: str
    property_type: str
    property_subtype: str | None = None
    posted_as: Literal["OWNER", "MEDIATOR"] = "OWNER"
    price_paise: int
    price_period: str
    price_display: str
    construction_status: str | None
    verification_status: str
    listing_status: str
    removed: bool = False
    description: str | None
    locality: str
    city: str
    district: str = ""
    state: str | None = None
    state_code: str | None = None
    pincode: str
    address_line: str | None
    sub_locality: str | None = None
    society_name: str | None = None
    house_no: str | None = None
    landmark: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    google_place_id: str | None = None
    formatted_address: str | None = None
    area_value: int | None
    area_unit: str | None
    bedrooms: int | None
    bathrooms: int | None
    balconies: int | None = None
    built_up_area: int | None = None
    super_built_up_area: int | None = None
    total_floors: int | None = None
    floor_on: str | None = None
    is_duplex: bool = False
    property_age_band: str | None = None
    furnishing: str | None = None
    covered_parking: int | None = None
    open_parking: int | None = None
    open_sides: str | None = None
    overlooking: str | None = None
    power_backup: str | None = None
    facing: str | None = None
    ownership_type: str | None = None
    contact_phone: str | None = None
    contact_email: str | None = None
    submitted_at: datetime | None = None
    # RERA (owner-declared; format-checked only, never "verified with RERA").
    has_rera: bool | None = None
    rera_number: str | None = None
    # Photo-upload readiness: true while declared photos are not all
    # confirmed (the listing cannot be auto-verified in that state).
    photo_upload_pending: bool = False
    photos_expected: int | None = None
    rejection_reason: str | None = None
    rent_terms: RentTermsOut | None = None
    amenities: list[str] = Field(default_factory=list)
    property_features: list[str] = Field(default_factory=list)
    other_rooms: list[str] = Field(default_factory=list)
    cover_image_url: str | None
    gallery: list[str] = Field(default_factory=list)
    photos: list[ListingPhotoOut] = Field(default_factory=list)
    enquiry_count: int = 0
    visit_count: int = 0
    call_count: int = 0
    # Of call_count, the taps made by agents (counts only, no identities).
    agent_call_count: int = 0


class OwnerListingsResponse(BaseModel):
    items: list[OwnerListingOut]
    page: int
    page_size: int
    total: int


class PhotoUploadOut(BaseModel):
    """One uploaded listing photo (cover = order_index 0)."""

    id: int
    url: str
    category: str | None = None
    mime_type: str | None = None
    byte_size: int | None = None
    order_index: int
    is_cover: bool
    # client_upload_id echoed back; replayed=true when this exact upload had
    # already been stored (a retry after a lost response), nothing new saved.
    client_upload_id: str | None = None
    replayed: bool = False
    moderation_status: str = "PENDING"
    moderation_reason: str | None = None


class DraftCreate(BaseModel):
    """Save a new owner draft. form_data is the complete 7-step form snapshot
    (all values optional — drafts may be partial)."""

    transaction_type: str = Field(default="RENT")
    title: str | None = Field(default=None, max_length=255)
    current_step: int = Field(default=1, ge=1, le=7)
    form_data: dict | None = None

    @field_validator("transaction_type", mode="before")
    @classmethod
    def _tx(cls, v):
        if v is None:
            return "RENT"
        u = str(v).strip().upper()
        if u not in _TX_TYPES:
            raise ValueError(f"transaction_type must be one of {_TX_TYPES}")
        return u


class DraftUpdate(BaseModel):
    """Replace a draft's snapshot (full replace, not merge). All optional."""

    transaction_type: str | None = None
    title: str | None = Field(default=None, max_length=255)
    current_step: int | None = Field(default=None, ge=1, le=7)
    form_data: dict | None = None

    @field_validator("transaction_type", mode="before")
    @classmethod
    def _tx(cls, v):
        if v is None:
            return None
        u = str(v).strip().upper()
        if u not in _TX_TYPES:
            raise ValueError(f"transaction_type must be one of {_TX_TYPES}")
        return u


class DraftOut(BaseModel):
    """One owner draft with its full form snapshot."""

    id: int
    transaction_type: str
    title: str | None = None
    current_step: int
    form_data: dict | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


class DraftListOut(BaseModel):
    items: list[DraftOut]
    total: int


# --- Admin (services/admin.py; permissions in services/admin_rbac.py) -------------------

AdminRole = Literal["SUPER_ADMIN", "OPERATIONS_MANAGER", "LISTING_REVIEWER", "SUPPORT_SPECIALIST"]


def _admin_text(v: str | None) -> str | None:
    """Trim; an all-whitespace optional text becomes None."""
    if v is None:
        return None
    trimmed = v.strip()
    return trimmed or None


class AdminMeOut(BaseModel):
    user_id: int
    display_name: str
    admin_role: str
    role_label: str
    permissions: list[str]


class AdminRoleOut(BaseModel):
    code: str
    label: str
    assignable: bool
    permissions: list[str]


class AdminRolesResponse(BaseModel):
    items: list[AdminRoleOut]


class AdminListingRow(BaseModel):
    listing_id: int
    title: str
    property_type: str
    transaction_type: str
    posted_as: Literal["OWNER", "MEDIATOR"] = "OWNER"
    price_paise: int
    price_period: str
    price_display: str
    verification_status: str
    listing_status: str
    removed: bool
    submitted_at: datetime | None = None
    owner_user_id: int
    owner_name: str | None = None
    locality: str
    city: str
    pincode: str
    cover_image_url: str | None = None


class AdminListingsResponse(BaseModel):
    items: list[AdminListingRow]
    page: int
    page_size: int
    total: int


class AdminUserRef(BaseModel):
    user_id: int
    display_name: str | None = None
    status: str | None = None


class VerificationEventOut(BaseModel):
    """One verifications row: actor is owner / auto / admin."""

    attempt_no: int
    action: str | None = None
    actor: str | None = None
    result: str
    reason: str | None = None
    category: str | None = None
    triggered_at: datetime | None = None
    triggered_by_user_id: int | None = None


class AdminListingDetailOut(BaseModel):
    listing: OwnerListingOut
    owner: AdminUserRef
    verification_history: list[VerificationEventOut]


class AdminVerifyIn(BaseModel):
    notes: str | None = Field(default=None, max_length=500)

    @field_validator("notes")
    @classmethod
    def _trim(cls, v):
        return _admin_text(v)


class AdminRejectIn(BaseModel):
    """A rejection always carries a reason (1-500 chars after trimming)."""

    reason: str = Field(min_length=1, max_length=500)
    category: str | None = Field(default=None, max_length=100)

    @field_validator("reason")
    @classmethod
    def _reason(cls, v: str) -> str:
        trimmed = v.strip()
        if not trimmed:
            raise ValueError("reason cannot be empty")
        return trimmed

    @field_validator("category")
    @classmethod
    def _category(cls, v):
        return _admin_text(v)


class AdminMediaOut(BaseModel):
    id: int
    property_listing_id: int
    listing_title: str | None = None
    listing_verification_status: str | None = None
    owner_user_id: int | None = None
    url: str
    category: str | None = None
    order_index: int = 0
    mime_type: str | None = None
    byte_size: int | None = None
    moderation_status: str
    moderation_reason: str | None = None
    moderated_by: int | None = None
    moderated_at: datetime | None = None
    uploaded_at: datetime | None = None


class AdminMediaListOut(BaseModel):
    items: list[AdminMediaOut]
    page: int
    page_size: int
    total: int


class AdminMediaRejectIn(BaseModel):
    reason: str = Field(min_length=3, max_length=500)

    @field_validator("reason")
    @classmethod
    def _reason(cls, v: str) -> str:
        trimmed = v.strip()
        if len(trimmed) < 3:
            raise ValueError("reason must be at least 3 characters")
        return trimmed


class AdminUserRow(BaseModel):
    user_id: int
    display_name: str | None = None
    status: str
    current_role: str | None = None
    admin_role: str | None = None
    phone_last4: str | None = None
    joined_at: datetime | None = None


class AdminUsersResponse(BaseModel):
    items: list[AdminUserRow]
    page: int
    page_size: int
    total: int


class AdminUserActivity(BaseModel):
    listings_owned: int
    enquiries_sent: int
    enquiries_received: int
    visits_requested: int
    broker_covered_locations: int


class AdminUserDetailOut(BaseModel):
    user_id: int
    display_name: str
    status: str
    current_role: str | None = None
    admin_role: str | None = None
    phone: str | None = None
    providers: list[str]
    joined_at: datetime | None = None
    activity: AdminUserActivity


class AdminSuspendIn(BaseModel):
    reason: str = Field(min_length=1, max_length=500)

    @field_validator("reason")
    @classmethod
    def _reason(cls, v: str) -> str:
        trimmed = v.strip()
        if not trimmed:
            raise ValueError("reason cannot be empty")
        return trimmed


class AdminReactivateIn(BaseModel):
    reason: str | None = Field(default=None, max_length=500)

    @field_validator("reason")
    @classmethod
    def _trim(cls, v):
        return _admin_text(v)


class AdminEnquiryRow(BaseModel):
    id: int
    status: str
    closing_reason: str | None = None
    created_at: datetime | None = None
    property_listing_id: int
    listing_title: str | None = None
    buyer_user_id: int
    buyer_name: str | None = None
    owner_user_id: int
    owner_name: str | None = None
    message_count: int
    last_message: str | None = None
    last_message_at: datetime | None = None


class AdminSubscriptionRow(BaseModel):
    """One stored subscription. `simulated` is true when its payment came from the
    simulated subscribe endpoints (provider SIMULATED: no money was charged).
    `status` is EXPIRED when the end date has passed even if not yet swept."""

    id: int
    user_id: int
    user_name: str | None = None
    user_current_role: str | None = None
    plan_code: str
    plan_name: str
    price_paise: int
    plan_version: int | None = None
    status: str
    start_date: datetime | None = None
    end_date: datetime | None = None
    payment_id: int
    payment_provider: str
    simulated: bool
    plan_role: str | None = None
    source: str | None = None
    billing_cycle: str | None = None
    duration_days: int | None = None
    assigned_by_user_id: int | None = None
    ended_reason: str | None = None
    # Live usage for current (ACTIVE, unexpired) subscriptions only; empty otherwise.
    usage: dict = Field(default_factory=dict)


class AdminSubscriptionsResponse(BaseModel):
    items: list[AdminSubscriptionRow]
    page: int
    page_size: int
    total: int


class AdminPaymentRow(BaseModel):
    """One stored payment record. provider_payment_id is withheld for simulated
    rows (not a real transaction). No gateway secrets are ever part of this."""

    id: int
    user_id: int
    user_name: str | None = None
    plan_code: str | None = None
    plan_name: str | None = None
    provider: str
    simulated: bool
    provider_payment_id: str | None = None
    amount_paise: int
    currency: str
    status: str
    created_at: datetime | None = None
    paid_at: datetime | None = None


class AdminPaymentsResponse(BaseModel):
    items: list[AdminPaymentRow]
    page: int
    page_size: int
    total: int


class AdminEnquiriesResponse(BaseModel):
    items: list[AdminEnquiryRow]
    page: int
    page_size: int
    total: int


class AdminEnquiryDetailOut(AdminEnquiryRow):
    messages: list[EnquiryMessageOut]


class AdminDashboardOut(BaseModel):
    """Real counts. listings_*: not removed (deleted_at IS NULL); live =
    VERIFIED + AVAILABLE (exactly what buyers can see); pending / rejected by
    verification_status. enquiries_open: status != CLOSED. buyers / owners /
    brokers: users by CURRENT role. Unsupported metrics in ``unavailable``."""

    listings_total: int
    listings_live: int
    listings_pending: int
    listings_rejected: int
    enquiries_total: int
    enquiries_open: int
    users_total: int
    users_suspended: int
    buyers: int
    owners: int
    brokers: int
    admins: int
    unavailable: list[str]


class AdminMonthDecisions(BaseModel):
    month: str  # YYYY-MM (UTC)
    verified: int
    rejected: int


class AdminTypeCount(BaseModel):
    property_type: str
    count: int


class AdminLocalityDemand(BaseModel):
    locality: str
    city: str
    enquiries: int


class AdminAnalyticsOut(BaseModel):
    """months: verification decisions (any actor) per UTC month;
    listings_by_type: listings not removed; top_enquiry_localities: all-time
    enquiry counts by the listing's locality (top 10)."""

    months: list[AdminMonthDecisions]
    listings_by_type: list[AdminTypeCount]
    top_enquiry_localities: list[AdminLocalityDemand]
    unavailable: list[str]


class AdminAuditLogRow(BaseModel):
    id: int
    actor_user_id: int
    actor_name: str | None = None
    action: str
    entity: str | None = None
    entity_id: int | None = None
    before: dict | None = None
    after: dict | None = None
    ip_address: str | None = None
    request_id: str | None = None
    created_at: datetime | None = None


class AdminAuditLogsResponse(BaseModel):
    items: list[AdminAuditLogRow]
    page: int
    page_size: int
    total: int


class AdminStaffRow(BaseModel):
    user_id: int
    display_name: str | None = None
    admin_role: str
    role_label: str
    status: str


class AdminStaffResponse(BaseModel):
    items: list[AdminStaffRow]
    total: int


class AdminStaffGrantIn(BaseModel):
    user_id: int = Field(ge=1)
    admin_role: AdminRole
    username: str | None = Field(default=None, min_length=3, max_length=191)
    password: str | None = Field(default=None, min_length=12, max_length=128)


class AdminStaffRoleIn(BaseModel):
    admin_role: AdminRole


class AdminLoginIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str | None = Field(default=None, min_length=3, max_length=191)
    username: str | None = Field(default=None, min_length=3, max_length=191)
    password: str = Field(min_length=1, max_length=128)

    @model_validator(mode="after")
    def _require_identifier(self) -> "AdminLoginIn":
        ident = (self.email or self.username or "").strip()
        if len(ident) < 3:
            raise ValueError("Admin email is required")
        return self


class AdminLoginOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int
    user_id: int
    admin_role: str
    role_label: str
    permissions: list[str]


class AdminChangePasswordIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=12, max_length=128)


class AdminStaffCredentialsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str = Field(min_length=3, max_length=191)
    password: str = Field(min_length=12, max_length=128)


# --- Agent plans + admin-managed agent localities ----------------------------------

class AgentPlanStatusOut(BaseModel):
    """GET /broker/plan shape. Plan fields are null when has_plan is false."""

    has_plan: bool
    plan_code: str | None = None
    plan_id: str | None = None
    plan_name: str | None = None
    price_paise: int | None = None
    duration_days: int | None = None
    pin_count: int | None = None
    unit_price_paise: int | None = None
    total_price_paise: int | None = None
    locality_limit: int | None = None
    start_date: datetime | None = None
    valid_until: datetime | None = None
    localities: list[str] = Field(default_factory=list)
    # Agent Location Master PIN groups covered (stable ids; one slot each).
    location_groups: list[dict] = Field(default_factory=list)
    group_ids: list[int] = Field(default_factory=list)
    localities_remaining: int | None = None
    is_trial: bool = False
    free_slots_total: int = 1
    free_slots_used: int = 0
    free_slots_remaining: int = 0


class AgentPlanLocalitiesOut(AgentPlanStatusOut):
    """POST /broker/plan/localities: the plan after the add, plus what was
    added (canonical names), what is unknown and what an admin disabled."""

    added_localities: list[str]
    unmatched_localities: list[str]
    unavailable_localities: list[str]


class AgentTrialIn(BaseModel):
    """One area: an area_id (preferred) or a legacy locality name. PIN group_id is deprecated."""
    locality: str = Field(default="", max_length=255)
    area_id: int | None = Field(default=None, ge=1)
    group_id: int | None = Field(default=None, ge=1)


class AgentLocalitiesIn(BaseModel):
    """Locality names (older apps) and/or Agent Location Master group ids."""
    localities: list[str] = Field(default_factory=list, max_length=50)
    group_ids: list[int] = Field(default_factory=list, max_length=50)


class AdminAgentLocalityRow(BaseModel):
    locality_id: int
    name: str
    agent_enabled: bool
    pincodes: list[str]
    aliases: list[str]
    assigned_agent_count: int


class AdminAgentLocalitiesResponse(BaseModel):
    items: list[AdminAgentLocalityRow]
    page: int
    page_size: int
    total: int


class AdminAgentLocalityUpdateIn(BaseModel):
    agent_enabled: bool
    reason: str | None = Field(default=None, max_length=500)


class AdminAgentLocalityOut(BaseModel):
    locality_id: int
    name: str
    agent_enabled: bool


class AdminAgentCoverageRow(BaseModel):
    postcode_id: int
    pincode: str
    locality_id: int
    locality: str
    city: str
    expires_at: datetime | None = None
    agent_enabled: bool


class AdminAgentCoverageOut(BaseModel):
    user_id: int
    plan: AgentPlanStatusOut
    coverage: list[AdminAgentCoverageRow]


class AdminAgentAssignIn(BaseModel):
    localities: list[str] = Field(min_length=1, max_length=50)


class AdminAgentAssignOut(AdminAgentCoverageOut):
    added_localities: list[str]
    unmatched_localities: list[str]
    unavailable_localities: list[str]


class DealerPurchasedLocationOut(BaseModel):
    subscription_record_id: int
    subscription_id: int
    payment_id: int
    group_id: int
    pincode: str
    primary_name: str
    display_name: str
    zone: str
    localities: list[str] = Field(default_factory=list)
    locality_count: int
    duration_days: int
    unit_price_paise: int
    purchased_at: datetime
    expires_at: datetime
    remaining_days: int
    remaining_hours: int
    expiring_soon: bool
    status: Literal["ACTIVE", "EXPIRED"]
    selectable: bool


class DealerPurchasedLocationsResponse(BaseModel):
    active_count: int
    expired_count: int
    active: list[DealerPurchasedLocationOut]
    expired: list[DealerPurchasedLocationOut]


# --- In-app notifications (notification system Phase 1) ---------------------------
# Owner-scoped responses: every row belongs to the caller. Content is rendered
# server-side from fixed templates (no phones, names or message bodies).
# `target` is a fixed kind + the related id the caller can already open; the
# app maps the kind to its own screens (never a backend-supplied route).

NotificationAudience = Literal["BUYER", "OWNER", "ACCOUNT"]
NotificationCategory = Literal["PROPERTIES", "VISITS", "SYSTEM"]
NotificationTargetKind = Literal[
    "OWNER_LEAD", "BUYER_ENQUIRY", "OWNER_VISIT", "BUYER_VISIT", "OWNER_LISTING", "NONE"
]


class NotificationTarget(BaseModel):
    kind: NotificationTargetKind
    id: int | None = None


class NotificationOut(BaseModel):
    id: int
    type: str
    category: NotificationCategory
    audience: NotificationAudience
    title: str
    body: str
    entity_type: str | None = None
    entity_id: int | None = None
    property_listing_id: int | None = None
    cover_image_url: str | None = None
    target: NotificationTarget
    is_read: bool
    read_at: datetime | None = None
    created_at: datetime


class NotificationsResponse(BaseModel):
    items: list[NotificationOut]
    page: int
    page_size: int
    total: int
    unread_count: int


class NotificationUnreadCountOut(BaseModel):
    unread_count: int


class NotificationsReadAllOut(BaseModel):
    updated: int
    unread_count: int


# --- Email notifications (notification system Phase 3) ----------------------------
# The caller's own contact email, its verification state and optional-email
# preferences. Verification codes are never part of a response, except
# `debug_code` in an explicit development environment (same convention as the
# local login code); production and staging never return it.

class EmailPreferences(BaseModel):
    enquiries: bool = True
    visits: bool = True
    listings: bool = True


class EmailStatusOut(BaseModel):
    email: str | None = None
    verified: bool
    verified_at: datetime | None = None
    # False while no email provider is configured: the address is saved but
    # no verification email can be sent yet.
    delivery_available: bool
    preferences: EmailPreferences
    debug_code: str | None = None


class EmailSetIn(BaseModel):
    email: str = Field(min_length=3, max_length=254)


class EmailVerifyIn(BaseModel):
    code: str = Field(min_length=6, max_length=6, pattern=r"^[0-9]{6}$")


class EmailChangeRequestIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    new_email: str = Field(min_length=3, max_length=254)


class EmailChangeRequestOut(BaseModel):
    message: str
    new_email: str
    expires_in_seconds: int
    resend_cooldown_seconds: int


class EmailChangeVerifyIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    new_email: str = Field(min_length=3, max_length=254)
    code: str = Field(min_length=6, max_length=6, pattern=r"^[0-9]{6}$")


class EmailChangeVerifyOut(BaseModel):
    message: str
    email: str | None = None
    verified: bool
    verified_at: datetime | None = None
    delivery_available: bool
    preferences: EmailPreferences


EmailOutboxStatus = Literal["PENDING", "PROCESSING", "SENT", "FAILED"]
EmailCategory = Literal["VERIFICATION", "ENQUIRY", "VISIT", "LISTING", "ACCOUNT"]


class AdminEmailDeliveryOut(BaseModel):
    id: int
    user_id: int | None = None
    recipient: str | None = None  # masked address (a***@example.com)
    category: EmailCategory
    template: str
    status: EmailOutboxStatus
    attempts: int
    failure: str | None = None
    provider: str | None = None
    created_at: datetime
    sent_at: datetime | None = None
    failed_at: datetime | None = None
    next_attempt_at: datetime | None = None


class AdminEmailDeliveriesResponse(BaseModel):
    items: list[AdminEmailDeliveryOut]
    page: int
    page_size: int
    total: int


class AdminEmailTestOut(BaseModel):
    status: str
    provider: str
    host: str
    port: int
    security: str
    authenticated: bool
    recipient: str | None = None
    message_id: str | None = None
    note: str


# --- Push notifications (notification system Phase 4) ------------------------------
# The caller's own registered devices and push preferences (INDEPENDENT of
# email and in-app preferences). A device token is NEVER part of a response,
# a log or a payload sent to a client: only a masked prefix for recognition.

class PushPreferences(BaseModel):
    enquiries: bool = True
    visits: bool = True
    listings: bool = True


class PushDeviceOut(BaseModel):
    id: int
    platform: Literal["ios", "android"]
    status: Literal["ACTIVE", "INACTIVE", "INVALID"]
    invalid_reason: str | None = None
    token_prefix: str | None = None  # masked display form (never the token)
    app_version: str | None = None
    device_name: str | None = None
    registered_at: datetime
    refreshed_at: datetime


class PushStatusOut(BaseModel):
    # False while no push provider is configured: devices may be registered
    # but nothing is delivered yet (the mobile app shows its dormant state).
    available: bool
    devices: list[PushDeviceOut]
    preferences: PushPreferences


class PushDeviceCreateIn(BaseModel):
    token: str = Field(min_length=20, max_length=200)
    platform: Literal["ios", "android"]
    app_version: str | None = Field(default=None, max_length=50)
    device_name: str | None = Field(default=None, max_length=100)


PushOutboxStatus = Literal["PENDING", "PROCESSING", "SENT", "FAILED"]
PushCategory = Literal["ENQUIRY", "VISIT", "LISTING", "ACCOUNT"]


class AdminPushDeviceCounts(BaseModel):
    """Per-device outcomes of one push: accepted = Expo ticket ok (NOT yet
    confirmed), delivered = receipt ok, failed, pending (not final yet)."""
    pending: int = 0
    accepted: int = 0
    delivered: int = 0
    failed: int = 0


class AdminPushDeliveryOut(BaseModel):
    id: int
    user_id: int
    category: PushCategory
    template: str
    status: PushOutboxStatus
    attempts: int
    failure: str | None = None
    provider: str | None = None
    created_at: datetime
    sent_at: datetime | None = None
    failed_at: datetime | None = None
    next_attempt_at: datetime | None = None
    devices: AdminPushDeviceCounts = AdminPushDeviceCounts()


class AdminPushDeliveriesResponse(BaseModel):
    items: list[AdminPushDeliveryOut]
    page: int
    page_size: int
    total: int


# ---------------------------------------------------------------------------
# Online payments (Razorpay) — response models for routers/payments.py.
# Fields mirror services/payments.py exactly; secrets never appear here.
# ---------------------------------------------------------------------------
class PaymentConfigOut(BaseModel):
    provider: Literal["ccavenue", "none"]
    razorpay_key_id: str | None = None
    bypass_enabled: bool = False
    demo_mode: bool = False


class PaymentCheckoutPlanOut(BaseModel):
    kind: Literal["buyer", "agent", "owner", "credits"]
    code: str
    name: str
    price_paise: int
    duration_days: int
    locality_limit: int | None = None  # agent plans only
    pin_count: int | None = None
    area_count: int | None = None  # Dealer area checkouts
    unit_price_paise: int | None = None


class PaymentCheckoutOut(BaseModel):
    payment_id: int
    provider: Literal["razorpay"]
    razorpay_key_id: str
    razorpay_order_id: str
    amount_paise: int
    currency: str
    plan: PaymentCheckoutPlanOut
    unmatched_localities: list[str] | None = None  # agent plans only
    unavailable_localities: list[str] | None = None  # agent plans only
    area_ids: list[int] | None = None  # Dealer area checkouts


class CCAvenueCheckoutOut(BaseModel):
    payment_id: int
    provider: Literal["cca_avenue"]
    transaction_url: str
    access_code: str
    enc_request: str
    order_id: str
    amount_paise: int
    currency: str
    plan: PaymentCheckoutPlanOut
    unmatched_localities: list[str] | None = None
    unavailable_localities: list[str] | None = None


class CCAvenueVerifyIn(BaseModel):
    enc_resp: str = Field(min_length=1, max_length=32768)


class CCAvenueCallbackOut(BaseModel):
    payment_id: int
    order_id: str
    status: Literal["INITIATED", "SUCCESS", "FAILED"]


class CCAvenueStatusOut(BaseModel):
    payment_id: int
    order_id: str
    status: Literal["INITIATED", "SUCCESS", "FAILED"]
    gateway_status: str | None = None
    order_status: str | None = None
    activated: bool
    transaction_id: str | None = None
    amount_paise: int
    currency: str
    plan_code: str | None = None


class PaymentVerifyOut(BaseModel):
    """Activation result. The plan-status fields differ between buyer and
    agent plans (services/buyer_plans.status_for, agent_plans.status_for), so
    they pass through unchanged; the payment fields are always present."""

    model_config = ConfigDict(extra="allow")
    payment_id: int
    status: Literal["INITIATED", "SUCCESS", "FAILED"]
    activated: bool
    transaction_id: str | None = None
    amount_paise: int
    # Verified payment that could not be activated safely (e.g. Owner/Dealer
    # conflict): kept as SUCCESS and flagged for an admin. No plan granted.
    manual_review: bool = False
    review_reason: str | None = None


class PaymentRefundIn(BaseModel):
    reason: str = Field(min_length=1, max_length=500)


class PaymentRefundOut(BaseModel):
    id: int
    payment_id: int
    user_id: int
    status: Literal["REQUESTED", "PENDING", "PROCESSED", "FAILED"]
    amount_paise: int
    provider_refund_id: str | None = None
    gateway_status: str | None = None
    failure_code: str | None = None
    intended_poster_type: str | None = None
    original_payment_status: str
    review_reason: str | None = None
    admin_user_id: int
    admin_reason: str
    attempts: int
    requested_at: datetime
    processed_at: datetime | None = None


class AdminPaymentReviewOut(BaseModel):
    payment_id: int
    user_id: int
    provider: str
    status: str
    amount_paise: int
    provider_payment_id: str | None = None
    paid_at: datetime | None = None
    plan_code: str | None = None
    intended_poster_type: str | None = None
    review_status: str | None = None
    review_reason: str | None = None
    flagged_at: datetime | None = None
    refund: PaymentRefundOut | None = None


class AdminPaymentReviewsResponse(BaseModel):
    items: list[AdminPaymentReviewOut]
    page: int
    page_size: int
    total: int


class PaymentWebhookAckOut(BaseModel):
    status: Literal["ok"]
    ignored: bool | None = None
    duplicate: bool | None = None
    activation_failed: bool | None = None


class PaymentHistoryItemOut(BaseModel):
    payment_id: int
    provider: str
    status: str
    amount_paise: int
    currency: str
    plan_code: str | None = None
    plan_name: str | None = None
    plan_role: str | None = None
    paid: bool = True
    invoice_id: int | None = None
    invoice_number: str | None = None
    provider_payment_id: str | None = None
    provider_order_id: str | None = None
    created_at: datetime | None = None
    paid_at: datetime | None = None


class PaymentHistoryOut(BaseModel):
    items: list[PaymentHistoryItemOut]


class InvoiceSellerOut(BaseModel):
    name: str
    legal_name: str | None = None
    address: str | None = None
    phone: str | None = None
    gstin: str | None = None
    support: str | None = None


class InvoiceBuyerOut(BaseModel):
    user_id: int
    name: str | None = None
    email: str | None = None


class InvoicePlanOut(BaseModel):
    code: str | None = None
    name: str | None = None
    description: str | None = None


class InvoicePaymentOut(BaseModel):
    provider: str
    provider_payment_id: str | None = None
    provider_order_id: str | None = None
    paid_at: datetime | None = None


class PaymentInvoiceOut(BaseModel):
    id: int | None = None
    invoice_number: str
    issued_at: datetime
    plan_role: str | None = None
    seller: InvoiceSellerOut
    buyer: InvoiceBuyerOut
    plan: InvoicePlanOut
    payment: InvoicePaymentOut
    amount_paise: int
    taxable_paise: int | None = None
    cgst_rate: float | None = None
    sgst_rate: float | None = None
    cgst_paise: int | None = None
    sgst_paise: int | None = None
    is_gst_invoice: bool | None = None
    document_title: str | None = None
    template_version: int | None = None
    template_snapshot: dict | None = None
    subscription_period_start: str | None = None
    subscription_period_end: str | None = None
    currency: str
    note: str


# --- subscription management (services/subscriptions.py) ------------------------------

class SubscriptionPlanOut(BaseModel):
    """One admin-managed plan. status: DRAFT | ACTIVE | PAUSED | ARCHIVED. Limits: null = unlimited."""

    id: int
    code: str
    name: str
    description: str | None = None
    role: str
    price_paise: int
    mrp_paise: int | None = None
    badge: str | None = None
    duration_days: int | None = None
    billing_cycle: str
    listing_limit: int | None = None
    lead_limit: int | None = None
    location_limit: int | None = None
    features: list[str] = Field(default_factory=list)
    visible: bool
    recommended: bool
    status: str
    version: int
    is_free: bool
    has_draft: bool = False
    draft_payload: dict | None = None
    published_at: datetime | None = None
    active_subscribers: int = 0
    created_at: datetime | None = None
    updated_at: datetime | None = None
    updated_by_user_id: int | None = None


class SubscriptionPlansResponse(BaseModel):
    items: list[SubscriptionPlanOut]


class SubscriptionPlanCreate(BaseModel):
    code: str = Field(min_length=3, max_length=50)
    role: Literal["BUYER", "OWNER", "BROKER"]
    name: str = Field(min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=1000)
    price_paise: int = Field(ge=0, le=1_000_000_000)
    mrp_paise: int | None = Field(default=None, ge=0, le=1_000_000_000)
    badge: str | None = Field(default=None, max_length=60)
    duration_days: int | None = Field(default=None, ge=1, le=3650)
    billing_cycle: Literal["one_time", "monthly", "quarterly", "yearly"] = "one_time"
    listing_limit: int | None = Field(default=None, ge=-1, le=100000)
    lead_limit: int | None = Field(default=None, ge=-1, le=100000)
    location_limit: int | None = Field(default=None, ge=-1, le=100000)
    features: list[str] = Field(default_factory=list, max_length=30)
    visible: bool = True
    recommended: bool = False
    sort_order: int = 0
    status: Literal["DRAFT", "ACTIVE", "PAUSED"] = "ACTIVE"


class SubscriptionPlanUpdate(BaseModel):
    """Partial update; published changes bump plan version, draft edits stay unpublished."""

    name: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=1000)
    price_paise: int | None = Field(default=None, ge=0, le=1_000_000_000)
    mrp_paise: int | None = Field(default=None, ge=0, le=1_000_000_000)
    badge: str | None = Field(default=None, max_length=60)
    duration_days: int | None = Field(default=None, ge=1, le=3650)
    billing_cycle: Literal["one_time", "monthly", "quarterly", "yearly"] | None = None
    listing_limit: int | None = Field(default=None, ge=-1, le=100000)
    lead_limit: int | None = Field(default=None, ge=-1, le=100000)
    location_limit: int | None = Field(default=None, ge=-1, le=100000)
    features: list[str] | None = Field(default=None, max_length=30)
    visible: bool | None = None
    recommended: bool | None = None
    sort_order: int | None = None
    publish: bool | None = None
    change_note: str | None = Field(default=None, max_length=500)


class SubscriptionPlanPublishIn(BaseModel):
    change_note: str | None = Field(default=None, max_length=500)


class SubscriptionPlanStatusIn(BaseModel):
    status: Literal["DRAFT", "ACTIVE", "PAUSED", "ARCHIVED"]


class PlanVersionOut(BaseModel):
    id: int
    plan_id: int
    plan_code: str
    version: int
    snapshot: dict
    change_note: str | None = None
    changed_by_user_id: int | None = None
    created_at: datetime | None = None


class PlanHistoryResponse(BaseModel):
    items: list[PlanVersionOut]
    page: int
    page_size: int
    total: int


class UserSubscriptionOut(BaseModel):
    """A subscription with its plan. payment_verified is true ONLY for a real,
    successful gateway payment (never for ADMIN / BYPASS / SIMULATED)."""

    id: int
    user_id: int
    plan: SubscriptionPlanOut
    plan_version: int | None = None
    status: str
    start_date: datetime | None = None
    end_date: datetime | None = None
    source: str | None = None
    assigned_by_user_id: int | None = None
    ended_reason: str | None = None
    pin_count: int | None = None
    duration_days: int | None = None
    unit_price_paise: int | None = None
    total_price_paise: int | None = None
    payment_provider: str | None = None
    payment_status: str | None = None
    payment_verified: bool = False
    demo_mode: bool | None = None
    transaction_id: str | None = None
    already_active: bool | None = None
    credits_added: int | None = None
    credit_balance: int | None = None
    free_unlocks_remaining: int | None = None
    total_credits_remaining: int | None = None


class AdminAssignSubscriptionIn(BaseModel):
    plan_code: str = Field(min_length=1, max_length=50)
    reason: str = Field(min_length=1, max_length=500)
    validity_days: int | None = Field(default=None, ge=1, le=3650)


class AdminExtendSubscriptionIn(BaseModel):
    days: int = Field(ge=1, le=3650)
    reason: str = Field(min_length=1, max_length=500)


class AdminSubscriptionReasonIn(BaseModel):
    reason: str | None = Field(default=None, max_length=500)


class PaymentBypassIn(BaseModel):
    plan_code: str = Field(min_length=1, max_length=50)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=64)


class AdminFreeAllowanceItem(BaseModel):
    role: Literal["OWNER", "BUYER", "BROKER"]
    display_role: str
    label: str
    unit: str
    allowance_limit: int = Field(ge=0, le=1000)
    version: int
    updated_by_user_id: int | None = None
    updated_at: datetime | None = None
    accounts_with_usage: int = 0
    total_free_consumed: int = 0
    accounts_at_or_above_limit: int = 0
    accounts_exceeding_limit: int = 0


class AdminFreeAllowancesOut(BaseModel):
    items: list[AdminFreeAllowanceItem]


class AdminFreeAllowancesUpdateIn(BaseModel):
    owner_free_posts: int | None = Field(default=None, ge=0, le=1000)
    buyer_free_credits: int | None = Field(default=None, ge=0, le=1000)
    dealer_free_pin_slots: int | None = Field(default=None, ge=0, le=1000)
    reason: str | None = Field(default=None, max_length=500)


class MyRoleSubscription(BaseModel):
    subscription: UserSubscriptionOut | None = None
    usage: dict = Field(default_factory=dict)
    has_active_subscription: bool = False
    subscription_state: str = "NEVER_ACTIVATED"
    using_fallback_allowance: bool = False
    is_paid: bool = False


class MySubscriptionsOut(BaseModel):
    current_role: str | None = None
    subscriptions: dict[str, MyRoleSubscription]


# --- Conversation system schemas (Phase 4) --------------------------------------

class ConversationOut(BaseModel):
    """Response model for a conversation."""

    id: int
    conversation_type: str  # PROPERTY or DIRECT
    property_listing_id: int | None = None
    participant_a_user_id: int
    participant_b_user_id: int
    created_at: datetime | None = None
    updated_at: datetime | None = None
    other_user_id: int | None = None
    other_user_display_name: str | None = None
    property_info: dict | None = None
    latest_message: dict | None = None
    latest_message_at: datetime | None = None
    unread_count: int = 0


class ConversationsResponse(BaseModel):
    """Response model for listing conversations."""

    items: list[ConversationOut]
    page: int
    page_size: int
    total: int
    total_pages: int


class MessageOut(BaseModel):
    """Response model for a single message."""

    id: int
    conversation_id: int
    sender_user_id: int
    body: str
    message_type: str | None = None
    created_at: datetime | None = None


class MessagesResponse(BaseModel):
    """Response model for paginated messages."""

    items: list[MessageOut]
    page: int
    page_size: int
    total: int
    has_more: bool


class ConversationCreateIn(BaseModel):
    """Input for creating a conversation."""

    other_user_id: int = Field(ge=1, le=2**31 - 1)
    conversation_type: str = Field(pattern="^(PROPERTY|DIRECT)$")
    property_listing_id: int | None = Field(
        default=None,
        ge=None,
        le=None,
        description="Required for PROPERTY type; NULL for DIRECT type",
    )


class MessageCreateIn(BaseModel):
    """Input for sending a message."""

    body: str = Field(min_length=1, max_length=5000)
    message_type: str | None = Field(
        default=None,
        pattern="^(TEXT|IMAGE|SYSTEM)$",
    )


class MarkConversationReadIn(BaseModel):
    """Input for marking a conversation as read."""

    pass  # No input needed; user_id derived from auth token


class MarkMessageReadIn(BaseModel):
    """Input for marking a specific message as read."""

    message_id: int = Field(ge=1, le=2**31 - 1)


class UnreadCountOut(BaseModel):
    """Response model for unread count."""

    unread_count: int



class MyPaymentRow(BaseModel):
    """One of the caller's own payment records. `paid` is true ONLY for a real,
    successful gateway payment; BYPASS / ADMIN / SIMULATED / FREE_TRIAL rows are
    never paid and carry no transaction reference."""

    id: int
    plan_code: str | None = None
    plan_name: str | None = None
    plan_role: str | None = None
    provider: str
    paid: bool
    transaction_ref: str | None = None
    amount_paise: int
    currency: str
    status: str
    created_at: datetime | None = None
    paid_at: datetime | None = None
    subscription_id: int | None = None


class MyPaymentsResponse(BaseModel):
    items: list[MyPaymentRow]
    page: int
    page_size: int
    total: int


# --- Property location proxy (/owner/places/*) --------------------------------
# Responses carry only place data; the server Google key is never included.


class PlaceSuggestionOut(BaseModel):
    place_id: str
    primary_text: str
    secondary_text: str = ""
    full_text: str = ""
    types: list[str] = Field(default_factory=list)


class PlaceSuggestionsResponse(BaseModel):
    items: list[PlaceSuggestionOut]


class LocationAutocompleteItem(BaseModel):
    source: Literal["GOOGLE_PLACES", "DATABASE"]
    place_id: str | None = None
    primary_text: str
    secondary_text: str = ""
    full_text: str = ""
    location_level: Literal["STATE", "DISTRICT", "CITY", "LOCALITY", "PINCODE", "PROJECT", "LOCATION"] = "LOCATION"
    state: str | None = None
    district: str | None = None
    city: str | None = None
    locality: str | None = None
    pincode: str | None = None
    types: list[str] = Field(default_factory=list)


class LocationAutocompleteResponse(BaseModel):
    items: list[LocationAutocompleteItem]
    google_status: Literal["OK", "UNAVAILABLE", "ERROR"] = "OK"


class LocationResolveRequest(BaseModel):
    place_id: str | None = Field(default=None, max_length=255)
    session_token: str | None = Field(default=None, max_length=64)
    query: str | None = Field(default=None, max_length=200)
    state: str | None = Field(default=None, max_length=100)
    district: str | None = Field(default=None, max_length=255)
    city: str | None = Field(default=None, max_length=255)
    locality: str | None = Field(default=None, max_length=255)
    sub_locality: str | None = Field(default=None, max_length=255)
    pincode: str | None = Field(default=None, max_length=12)
    label: str | None = Field(default=None, max_length=255)
    formatted_address: str | None = Field(default=None, max_length=500)
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    use_google_for_query: bool = False


class LocationResolveOut(BaseModel):
    place_id: str | None = None
    label: str = ""
    formatted_address: str | None = None
    location_level: Literal["LOCALITY", "PINCODE", "CITY", "DISTRICT", "STATE", "PROJECT", "UNRESOLVED"] = "UNRESOLVED"
    state_id: int | None = None
    state: str | None = None
    state_code: str | None = None
    district_id: int | None = None
    district: str | None = None
    district_source: Literal["MASTER", "POSTCODE", "DISTRICT_MASTER", "GOOGLE", "UNRESOLVED"] = "UNRESOLVED"
    city_id: int | None = None
    city: str | None = None
    locality_id: int | None = None
    locality: str | None = None
    sub_locality: str | None = None
    pincode: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    source: Literal["DATABASE", "GOOGLE_PLACES", "HYBRID", "UNRESOLVED"] = "UNRESOLVED"


class PlaceStateOptionOut(BaseModel):
    place_id: str | None = None
    id: int | None = None
    name: str
    state_code: str | None = None
    secondary_text: str = ""
    full_text: str = ""


class PlaceStateSuggestionsResponse(BaseModel):
    items: list[PlaceStateOptionOut]


class PlaceDistrictOptionOut(BaseModel):
    place_id: str
    name: str
    state: str = ""
    secondary_text: str = ""
    full_text: str = ""
    types: list[str] = Field(default_factory=list)


class PlaceDistrictSuggestionsResponse(BaseModel):
    items: list[PlaceDistrictOptionOut]


class PlaceLocationOut(BaseModel):
    """A resolved location. google_place_id / formatted_address / address
    components are null when Google returned none for these coordinates."""

    latitude: float
    longitude: float
    google_place_id: str | None = None
    formatted_address: str | None = None
    establishment_name: str | None = None
    street_address: str | None = None
    locality: str | None = None
    sub_locality: str | None = None
    city: str | None = None
    district: str | None = None
    state: str | None = None
    state_code: str | None = None
    postal_code: str | None = None


# --- Hierarchical location autocomplete (GET /locations/*) ---------------------
class StateOption(BaseModel):
    id: int
    name: str
    code: str | None = None


class StateOptionsOut(BaseModel):
    items: list[StateOption]


class DistrictOption(BaseModel):
    """A district row of the India district master or location chain."""

    id: int
    name: str
    city_id: int | None = None
    city: str | None = None
    state_id: int
    state: str | None = None


class DistrictOptionsOut(BaseModel):
    items: list[DistrictOption]


class LocalityOption(BaseModel):
    id: int
    name: str
    district_id: int
    pincodes: list[str] = Field(default_factory=list)


class LocalityOptionsOut(BaseModel):
    items: list[LocalityOption]


class PincodeOption(BaseModel):
    id: int
    pincode: str
    locality_id: int
    locality: str
    district_id: int
    district: str


class PincodeOptionsOut(BaseModel):
    items: list[PincodeOption]


class DealerPinBypassIn(BaseModel):
    """POST /subscriptions/bypass/dealer-pins. Never carries a price: the
    amount is computed from the admin PIN pricing on the server.
    q3r4s5t6u7v8: Dealers buy AREAS (area_ids); new PIN group purchases are
    refused."""

    group_ids: list[int] = Field(default_factory=list, max_length=50)
    area_ids: list[int] = Field(default_factory=list, max_length=50)
    duration_days: Literal[30, 60]
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=64)


class DealerPinPurchaseOut(BaseModel):
    subscription_id: int
    duration_days: int
    pin_count: int
    unit_price_paise: int | None = None
    total_price_paise: int
    start_date: datetime | None = None
    expires_at: datetime | None = None
    group_ids: list[int] = Field(default_factory=list)
    pincodes: list[str] = Field(default_factory=list)
    # q3r4s5t6u7v8: Dealer AREA purchases (location_master_records ids / names).
    area_ids: list[int] = Field(default_factory=list)
    areas: list[str] = Field(default_factory=list)


class DealerPinBypassOut(AgentPlanStatusOut):
    already_active: bool = False
    bypass: bool = True
    demo_mode: bool = False
    payment_provider: str | None = None
    transaction_id: str
    amount_paise: int
    purchase: DealerPinPurchaseOut


class AdminInvoiceTemplateIn(BaseModel):
    title: str = Field(default="Invoice", min_length=1, max_length=80)
    brand_name: str = Field(default="RESTAMP", min_length=1, max_length=120)
    legal_name: str = Field(default="RESTAMP Real Estate Marketplace", min_length=1, max_length=180)
    address: str = Field(default="Chennai, Tamil Nadu, India", max_length=500)
    email: str = Field(default="support@restamp.in", max_length=160)
    phone: str = Field(default="", max_length=40)
    gstin: str = Field(default="", max_length=20)
    cgst_rate: float = Field(default=9.0, ge=0, le=28)
    sgst_rate: float = Field(default=9.0, ge=0, le=28)
    accent_color: str = Field(default="#111111", max_length=16)
    show_logo: bool = True
    show_transaction_id: bool = True
    show_payment_details: bool = True
    notes: str = Field(default="", max_length=1000)
    footer_text: str = Field(default="", max_length=1000)
    logo_url: str | None = Field(default=None, max_length=500)
    publish: bool = False


class AdminInvoiceTemplateOut(BaseModel):
    id: int
    version: int
    status: Literal["DRAFT", "PUBLISHED", "ARCHIVED"]
    title: str
    brand_name: str
    legal_name: str
    address: str
    email: str
    phone: str
    gstin: str
    cgst_rate: float
    sgst_rate: float
    accent_color: str
    show_logo: bool
    show_transaction_id: bool
    show_payment_details: bool
    notes: str
    footer_text: str
    logo_url: str | None = None
    updated_by_admin_id: int | None = None
    published_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class AdminInvoiceTemplateStateOut(BaseModel):
    published: AdminInvoiceTemplateOut
    draft: AdminInvoiceTemplateOut | None = None
    history: list[AdminInvoiceTemplateOut] = Field(default_factory=list)


class AdminInvoiceDeliveryIn(BaseModel):
    recipient_email: str | None = Field(default=None, max_length=254)


class AdminInvoiceDeliveryOut(BaseModel):
    id: int
    invoice_id: int
    channel: str
    recipient_email: str
    status: Literal["QUEUED", "SENT", "FAILED"]
    email_outbox_id: int | None = None
    provider_message_id: str | None = None
    error_message: str | None = None
    initiated_by_admin_id: int | None = None
    created_at: datetime
    delivered_at: datetime | None = None


class AdminInvoiceOut(BaseModel):
    id: int
    invoice_number: str
    payment_id: int
    user_id: int
    subscription_id: int | None = None
    template_id: int | None = None
    template_version: int
    issued_at: datetime
    transaction_id: str | None = None
    provider: str
    plan_code: str | None = None
    plan_name: str | None = None
    plan_description: str | None = None
    customer_name: str | None = None
    customer_phone: str | None = None
    customer_email: str | None = None
    currency: str
    gross_paise: int
    taxable_paise: int
    cgst_rate: float
    sgst_rate: float
    cgst_paise: int
    sgst_paise: int
    total_paise: int
    is_gst_invoice: bool
    document_title: str
    template_snapshot: dict
    snapshot_payload: dict
    created_at: datetime
    deliveries: list[AdminInvoiceDeliveryOut] = Field(default_factory=list)
    payment: dict | None = None


class AdminInvoiceListOut(BaseModel):
    items: list[AdminInvoiceOut]
    total: int
    page: int
    page_size: int


class AdminNotificationCreateIn(BaseModel):
    title: str = Field(min_length=1, max_length=160)
    message: str = Field(min_length=1, max_length=1000)
    kind: Literal["ANNOUNCEMENT", "OFFER", "ALERT"] = "ANNOUNCEMENT"
    target_type: Literal["ALL", "ROLE", "USERS"]
    target_role: Literal["OWNER", "BUYER", "BROKER", "DEALER"] | None = None
    user_ids: list[int] = Field(default_factory=list, max_length=500)
    send_push: bool = False
    send_email: bool = False
    link: str | None = Field(default=None, max_length=255)


class AdminNotificationCampaignStatsOut(BaseModel):
    push_total: int = 0
    push_pending: int = 0
    push_sent: int = 0
    push_delivered: int = 0
    push_failed: int = 0
    email_total: int = 0
    email_pending: int = 0
    email_sent: int = 0
    email_failed: int = 0


class AdminNotificationCampaignOut(BaseModel):
    id: int
    title: str
    message: str
    kind: str
    target_type: Literal["ALL", "ROLE", "USERS"]
    target_role: Literal["OWNER", "BUYER", "BROKER"] | None = None
    target_user_ids: list[int] = Field(default_factory=list)
    send_push: bool
    send_email: bool
    link: str | None = None
    status: Literal["QUEUED", "PARTIAL", "SENT", "FAILED"]
    total_recipients: int
    created_by_admin_id: int | None = None
    created_at: datetime
    updated_at: datetime
    stats: AdminNotificationCampaignStatsOut


class AdminNotificationListOut(BaseModel):
    items: list[AdminNotificationCampaignOut]
    total: int
    page: int
    page_size: int


class AdminNotificationDeliveryOut(BaseModel):
    id: int
    campaign_id: int
    user_id: int
    user_name: str
    channel: Literal["PUSH", "EMAIL"]
    recipient_ref: str | None = None
    status: Literal["PENDING", "SENT", "DELIVERED", "FAILED"]
    attempts: int
    provider_ref: str | None = None
    error_reason: str | None = None
    last_attempt_at: datetime | None = None
    sent_at: datetime | None = None
    delivered_at: datetime | None = None
    created_at: datetime


class AdminNotificationDeliveryListOut(BaseModel):
    campaign_id: int
    items: list[AdminNotificationDeliveryOut]
    total: int
    page: int
    page_size: int


class AdminNotificationRetryIn(BaseModel):
    channel: Literal["PUSH", "EMAIL"] | None = None


class AdminNotificationRetryOut(BaseModel):
    campaign: AdminNotificationCampaignOut
    attempted: int
    queued: int
    still_failed: int


class AccountDeletionPolicyCategoryOut(BaseModel):
    category: str
    handling: Literal["DELETED", "ANONYMIZED", "RETAINED"]
    retention_period: str
    reason: str


class AccountDeletionPolicyOut(BaseModel):
    app_name: str
    developer_name: str
    package_name: str
    deletion_url: str
    support_email: str
    summary: str
    categories: list[AccountDeletionPolicyCategoryOut]


class AuthenticatedDeleteRequestIn(BaseModel):
    channel: Literal["EMAIL"] = "EMAIL"


class AuthenticatedDeleteRequestOut(BaseModel):
    request_ref: str
    status: Literal["PENDING_VERIFICATION", "PROCESSING", "COMPLETED", "FAILED"]
    channel: Literal["EMAIL_OTP", "PHONE_OTP"]
    masked_destination: str
    expires_in_seconds: int
    message: str


class AuthenticatedDeleteConfirmIn(BaseModel):
    code: str = Field(min_length=4, max_length=12)
    confirmation_text: str = Field(min_length=1, max_length=32)
    request_ref: str | None = Field(default=None, max_length=40)


class ExternalDeleteRequestIn(BaseModel):
    channel: Literal["EMAIL", "PHONE"] = "EMAIL"
    identifier: str = Field(min_length=3, max_length=254)


class ExternalDeleteRequestOut(BaseModel):
    request_ref: str
    status: Literal["PENDING_VERIFICATION", "PROCESSING", "COMPLETED", "FAILED"]
    channel: Literal["EMAIL_OTP", "PHONE_OTP"]
    expires_in_seconds: int
    message: str


class ExternalDeleteConfirmIn(BaseModel):
    channel: Literal["EMAIL", "PHONE"] = "EMAIL"
    identifier: str = Field(min_length=3, max_length=254)
    code: str = Field(min_length=4, max_length=12)
    confirmation_text: str = Field(min_length=1, max_length=32)
    request_ref: str | None = Field(default=None, max_length=40)


class AccountDeletionCompleteOut(BaseModel):
    request_ref: str
    status: Literal["COMPLETED"]
    completed_at: datetime
    message: str


class AccountDeletionStatusOut(BaseModel):
    request_ref: str
    status: Literal["PENDING_VERIFICATION", "PROCESSING", "COMPLETED", "FAILED"]
    source: Literal["IN_APP", "WEBSITE"]
    created_at: datetime
    completed_at: datetime | None = None
