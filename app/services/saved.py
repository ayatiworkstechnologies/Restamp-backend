"""RESTAMP Buyer V1 — saved/wishlist (Phase 6B-6).

Uses saved_properties exactly: composite PK makes duplicates impossible;
IntegrityError fallback keeps concurrent double-saves safe and idempotent.
Listings that lose visibility are excluded from list results (never leaked).
"""
from __future__ import annotations

from fastapi import HTTPException, status
from sqlalchemy import func as _func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..deps import ensure_not_own_listing
from ..models import PhysicalProperty, PropertyListing, SavedProperty
from . import listings as listing_svc


def _visible_saved_query(db: Session, buyer_id: int):
    return (
        listing_svc._visible(
            listing_svc._location_joins(
                db.query(*listing_svc._CARD_COLUMNS).join(
                    SavedProperty,
                    SavedProperty.property_listing_id == PropertyListing.id,
                )
            )
        ).filter(SavedProperty.buyer_user_id == buyer_id)
    )


def save_listing(db: Session, buyer_id: int, listing_id: int) -> tuple[dict, bool]:
    """Save; (card, created). Invisible listings 404. Duplicates return existing."""
    row = (
        listing_svc._visible(listing_svc._location_joins(db.query(*listing_svc._CARD_COLUMNS)))
        .filter(PropertyListing.id == listing_id)
        .first()
    )
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    # Authoritative ownership check: owners cannot wishlist their own listing.
    owner_row = (
        db.query(PropertyListing.user_id, PhysicalProperty.user_id)
        .join(PhysicalProperty, PhysicalProperty.id == PropertyListing.physical_property_id)
        .filter(PropertyListing.id == listing_id)
        .first()
    )
    if owner_row is None or owner_row[0] != owner_row[1]:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    ensure_not_own_listing(owner_row[1], buyer_id)
    try:
        # Savepoint: a concurrent duplicate rolls back only this INSERT,
        # never the caller's wider transaction (e.g. test seeds, prior reads).
        with db.begin_nested():
            db.add(SavedProperty(buyer_user_id=buyer_id, property_listing_id=listing_id))
            db.flush()
        created = True
    except IntegrityError:
        created = False  # concurrent duplicate won elsewhere; fall through to existing
    card = listing_svc._card_row(row)
    listing_svc.attach_media_metadata(db, [card])
    return card, created


def list_saved(db: Session, buyer_id: int, page: int, page_size: int) -> tuple[list[dict], int]:
    q = _visible_saved_query(db, buyer_id)
    total = q.with_entities(_func.count(_func.distinct(PropertyListing.id))).scalar() or 0
    rows = (
        q.order_by(SavedProperty.saved_at.desc(), SavedProperty.property_listing_id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    cards = [listing_svc._card_row(r) for r in rows]
    return (
        listing_svc.attach_media_metadata(db, cards),
        total,
    )


def unsave_listing(db: Session, buyer_id: int, listing_id: int) -> bool:
    """Delete own save; False when nothing was saved (idempotent)."""
    row = (
        db.query(SavedProperty)
        .filter(
            SavedProperty.buyer_user_id == buyer_id,
            SavedProperty.property_listing_id == listing_id,
        )
        .first()
    )
    if row is None:
        return False
    db.delete(row)
    db.flush()
    return True
