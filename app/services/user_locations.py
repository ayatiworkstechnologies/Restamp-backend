"""Authenticated user location storage service (personalization only, never search gating)."""
from __future__ import annotations

from sqlalchemy.orm import Session

from .. import schemas
from ..models import UserLocation


def to_user_location_out(row: UserLocation | None) -> schemas.UserLocationOut | None:
    if row is None:
        return None
    return schemas.UserLocationOut(
        user_id=int(row.user_id),
        latitude=float(row.latitude) if row.latitude is not None else None,
        longitude=float(row.longitude) if row.longitude is not None else None,
        formatted_address=row.formatted_address,
        house_or_building=row.house_or_building,
        street=row.street,
        locality=row.locality,
        sub_locality=row.sub_locality,
        city=row.city,
        district=row.district,
        state=row.state,
        postal_code=row.postal_code,
        country=row.country or "India",
        location_source=row.location_source or "MANUAL",
        permission_status=row.permission_status or "UNKNOWN",
        is_verified=bool(row.is_verified),
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def get_user_location(db: Session, user_id: int) -> schemas.UserLocationOut | None:
    row = db.query(UserLocation).filter(UserLocation.user_id == user_id).first()
    return to_user_location_out(row)


def upsert_user_location(
    db: Session, user_id: int, payload: schemas.UserLocationIn
) -> schemas.UserLocationOut:
    """Create or explicitly update the authenticated caller's saved location."""
    row = db.query(UserLocation).filter(UserLocation.user_id == user_id).first()
    if row is None:
        row = UserLocation(user_id=user_id)
        db.add(row)

    row.latitude = payload.latitude
    row.longitude = payload.longitude
    row.formatted_address = payload.formatted_address
    row.house_or_building = payload.house_or_building
    row.street = payload.street
    row.locality = payload.locality
    row.sub_locality = payload.sub_locality
    row.city = payload.city
    row.district = payload.district
    row.state = payload.state
    row.postal_code = payload.postal_code
    row.country = payload.country or "India"
    row.location_source = payload.location_source
    row.permission_status = payload.permission_status
    row.is_verified = bool(payload.is_verified)

    db.flush()
    db.refresh(row)
    return to_user_location_out(row)


def delete_user_location(db: Session, user_id: int) -> bool:
    deleted = (
        db.query(UserLocation)
        .filter(UserLocation.user_id == user_id)
        .delete(synchronize_session=False)
    )
    db.flush()
    return bool(deleted)
