"""RESTAMP Buyer V1 — audited contact reveal (Phase 6B-4).

Owner authority: the listing belongs to an owner only when BOTH
property_listings.user_id and its physical_properties.user_id agree;
a diverged row matches neither party (fail-closed 404, never a leak).
Phone authority: property_listings.contact_phone ONLY (never dynamically falls
back to auth_identities). Missing or invalid numbers raise 404 before any
credit consumption or audit write.
Every successful reveal inserts exactly one contact_reveal_audits row;
failed/invisible lookups return before any write, leaving no audit rows.
"""
from __future__ import annotations

from datetime import datetime, timezone

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from ..models import ContactRevealAudit, PhysicalProperty, PropertyListing
from ..schemas import normalize_indian_phone


def _resolve_listing_contact_phone(raw_phone: str | None) -> str:
    """Return normalized listing contact_phone or fail closed with 404."""
    if not raw_phone or not str(raw_phone).strip():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    try:
        normalized = normalize_indian_phone(raw_phone)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    if not normalized:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    return normalized


def reveal_contact(db: Session, buyer_id: int, listing_id: int) -> tuple[str, object]:
    """Return (listing contact phone, audit row). Raises 404 for invisible/uncontactable listings."""
    phone = find_owner_phone(db, listing_id)
    # Explicit UTC stamp (not the MySQL server clock) so buyer-plan lead
    # windows, which are computed in UTC, count reveals consistently.
    audit = ContactRevealAudit(
        user_id=buyer_id,
        property_listing_id=listing_id,
        revealed_at=datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0),
    )
    db.add(audit)
    db.flush()
    return phone, audit


def find_owner_phone(db: Session, listing_id: int) -> str:
    """Listing contact phone for a visible, contactable listing — NO audit, never
    returned to a client in full except through reveal_contact. Raises 404 otherwise."""
    return find_owner(db, listing_id)[1]


def find_owner(db: Session, listing_id: int) -> tuple[int, str]:
    """(owner user id, listing contact phone) for a visible, contactable listing. 404 otherwise."""
    listing = (
        db.query(PropertyListing)
        .filter(
            PropertyListing.id == listing_id,
            PropertyListing.verification_status == "VERIFIED",
            PropertyListing.listing_status == "AVAILABLE",
            PropertyListing.deleted_at.is_(None),
        )
        .first()
    )
    if listing is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    physical = db.get(PhysicalProperty, listing.physical_property_id)
    if physical is None or physical.user_id != listing.user_id:
        # Diverged ownership columns: fail closed, never attribute to anyone.
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    owner_id = physical.user_id
    contact_phone = _resolve_listing_contact_phone(listing.contact_phone)
    return owner_id, contact_phone


def listing_posted_as(db: Session, listing_id: int) -> str:
    """Return 'OWNER' or 'MEDIATOR' for a listing id."""
    row = (
        db.query(PropertyListing.posted_as)
        .filter(PropertyListing.id == listing_id)
        .first()
    )
    val = (row[0] if row else None) or "OWNER"
    return val if val in ("OWNER", "MEDIATOR") else "OWNER"
