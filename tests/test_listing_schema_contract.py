"""Focused schema-contract regression tests for OwnerListingCreate, OwnerListingUpdate,
RentTermsIn, ListingPhotoIn, and _validation_error_summary.

These tests validate Pydantic request parsing, enum/alias normalization, numeric
boundaries, conditional requirements (RERA, floor_on/total_floors), and PII-safe
validation error summaries without requiring a live MySQL connection.
"""
from __future__ import annotations

import pytest
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError

from app.main import _validation_error_summary
from app.schemas import (
    ListingPhotoIn,
    OwnerListingCreate,
    OwnerListingUpdate,
    RentTermsIn,
)


def _valid_create(**overrides) -> dict:
    base = {
        "title": "3 BHK Apartment in Velachery",
        "transaction_type": "BUY",
        "property_type": "APARTMENT",
        "property_subtype": None,
        "price_rupees": 7500000,
        "price_period": "TOTAL",
        "construction_status": "READY_TO_MOVE",
        "locality": "Velachery",
        "city": "Chennai",
        "district": "Chennai",
        "state": "Tamil Nadu",
        "state_code": "TN",
        "pincode": "600042",
        "latitude": 12.9791,
        "longitude": 80.2206,
        "area_value": 1250,
        "area_unit": "sqft",
        "bedrooms": 3,
        "bathrooms": 2,
        "balconies": 1,
        "built_up_area": 1400,
        "super_built_up_area": 1600,
        "total_floors": 5,
        "floor_on": "3",
        "is_duplex": False,
        "property_age_band": "1–5 Years",
        "furnishing": "Semi-Furnished",
        "covered_parking": 1,
        "open_parking": 0,
        "open_sides": "2",
        "overlooking": "Park",
        "power_backup": "Full",
        "facing": "East",
        "ownership_type": "Freehold",
        "contact_phone": "9876543210",
        "contact_email": "owner@example.com",
        "has_rera": True,
        "rera_number": "TN/29/Building/0007/2026",
    }
    base.update(overrides)
    return base


@pytest.mark.parametrize("tx", ["BUY", "RESALE", "RENT", "LEASE", "buy", "rent"])
def test_transaction_types_accepted(tx):
    obj = OwnerListingCreate(**_valid_create(transaction_type=tx))
    assert obj.transaction_type == tx.upper()


@pytest.mark.parametrize(
    "prop_type",
    ["APARTMENT", "VILLA", "HOUSE", "COMMERCIAL", "PLOT", "AGRICULTURAL_LAND"],
)
def test_all_property_types_accepted(prop_type):
    obj = OwnerListingCreate(**_valid_create(property_type=prop_type))
    assert obj.property_type == prop_type


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0–1 Year", "0–1 Year"),
        ("1–5 Years", "1–5 Years"),
        ("5–10 Years", "5–10 Years"),
        ("10+ Years", "10+ Years"),
        ("0-1 Year", "0–1 Year"),
        ("1-5 Years", "1–5 Years"),
        ("5-10 Years", "5–10 Years"),
        ("0_1", "0–1 Year"),
        ("1_5", "1–5 Years"),
        ("5_10", "5–10 Years"),
        ("10_PLUS", "10+ Years"),
    ],
)
def test_property_age_bands_and_aliases(raw, expected):
    obj = OwnerListingCreate(**_valid_create(property_age_band=raw))
    assert obj.property_age_band == expected


@pytest.mark.parametrize("bad", ["5_11", "5-10", "new", "", "10 PLUS"])
def test_invalid_property_age_rejected(bad):
    with pytest.raises(ValidationError):
        OwnerListingCreate(**_valid_create(property_age_band=bad))


@pytest.mark.parametrize(
    "bad_kwargs",
    [
        {"transaction_type": "PG"},
        {"property_type": "FARMHOUSE"},
        {"price_period": "WEEKLY"},
        {"construction_status": "OLD"},
        {"furnishing": "Partially"},
        {"power_backup": "Always"},
        {"ownership_type": "Joint"},
        {"open_sides": "4"},
        {"overlooking": "Lake"},
        {"facing": "North-North"},
    ],
)
def test_invalid_enums_rejected(bad_kwargs):
    with pytest.raises(ValidationError):
        OwnerListingCreate(**_valid_create(**bad_kwargs))


@pytest.mark.parametrize(
    "bad_kwargs",
    [
        {"price_rupees": 0},
        {"price_rupees": -1},
        {"price_rupees": 1_000_000_000_000},
        {"area_value": 0},
        {"area_value": 1250.5},
        {"built_up_area": 0},
        {"built_up_area": 300.25},
        {"super_built_up_area": 0},
        {"super_built_up_area": 900.75},
        {"bedrooms": -1},
        {"bedrooms": 100},
        {"covered_parking": 100},
        {"open_parking": -1},
        {"total_floors": 65536},
        {"total_floors": 3, "floor_on": "4"},
        {"pincode": "000001"},
        {"pincode": "60004"},
        {"contact_phone": ""},
        {"contact_phone": "+911234567890"},
        {"has_rera": True, "rera_number": None},
        {"has_rera": False, "rera_number": "TN/29/0007/2026"},
        {"photos_expected": 0},
        {"photos_expected": 21},
    ],
)
def test_numeric_boundaries_and_conditional_rules(bad_kwargs):
    with pytest.raises(ValidationError):
        OwnerListingCreate(**_valid_create(**bad_kwargs))


def test_rent_terms_valid_and_invalid():
    rt = RentTermsIn(
        security_deposit_rupees=50000,
        maintenance_rupees=2500,
        maintenance_period="Monthly",
        is_negotiable=True,
        available_from="Within 2 Months",
        tenant_preference="Family",
        lock_in_months="6 Months",
        agreement_months="11 Months",
    )
    assert rt.maintenance_period == "MONTHLY"
    assert rt.tenant_preference == "FAMILY"
    assert rt.lock_in_months == 6
    assert rt.agreement_months == 11
    assert rt.available_from is not None

    with pytest.raises(ValidationError):
        RentTermsIn(available_from="Next Diwali")


def test_listing_photo_categories():
    for cat in ["Living Room", "Bedroom", "Kitchen", "Bathroom", "Balcony", "Exterior", "Floor Plan"]:
        p = ListingPhotoIn(url="https://t.test/a.jpg", category=cat)
        assert p.category == cat
    with pytest.raises(ValidationError):
        ListingPhotoIn(url="https://t.test/a.jpg", category="Garage")


def test_partial_patch_preserves_unset_fields():
    patch = OwnerListingUpdate(price_rupees=8000000, property_age_band="5_10")
    dumped = patch.model_dump(exclude_unset=True)
    assert dumped == {"price_rupees": 8000000, "property_age_band": "5–10 Years"}


def test_validation_error_summary_never_leaks_values():
    try:
        OwnerListingCreate(**_valid_create(property_age_band="SECRET_AGE_5_11", contact_phone="12345"))
    except ValidationError as exc:
        rve = RequestValidationError(exc.errors())
        summary = _validation_error_summary(rve)
        assert "property_age_band" in summary
        assert "contact_phone" in summary
        assert "SECRET_AGE_5_11" not in summary
        assert "12345" not in summary
    else:
        pytest.fail("Expected ValidationError")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, "OWNER"),
        ("OWNER", "OWNER"),
        (" owner ", "OWNER"),
        ("MEDIATOR", "MEDIATOR"),
        ("mediator", "MEDIATOR"),
    ],
)
def test_posted_as_create_normalization(raw, expected):
    obj = OwnerListingCreate(**_valid_create(posted_as=raw))
    assert obj.posted_as == expected


@pytest.mark.parametrize("bad", ["", "BROKER", "AGENT", "DEALER", "OTHER"])
def test_posted_as_invalid_rejected(bad):
    with pytest.raises(ValidationError):
        OwnerListingCreate(**_valid_create(posted_as=bad))


def test_posted_as_patch_null_rejected():
    with pytest.raises(ValidationError):
        OwnerListingUpdate(posted_as=None)
    patch = OwnerListingUpdate(posted_as="MEDIATOR")
    assert patch.model_dump(exclude_unset=True) == {"posted_as": "MEDIATOR"}
