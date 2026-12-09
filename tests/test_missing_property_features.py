"""Tests for RERA Approved and Brand New Construction FEATURE catalog parity."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from sqlalchemy import text

from app.services import owner_listings as svc
from tests.conftest import auth_header
from tests.test_owner_listings import _setup_owner_with_phone

_MIGRATION_PATH = (
    Path(__file__).resolve().parent.parent
    / "alembic"
    / "versions"
    / "n0o1p2q3r4s5_add_missing_property_features.py"
)
_SPEC = importlib.util.spec_from_file_location("mig_n0o1p2q3r4s5", _MIGRATION_PATH)
assert _SPEC and _SPEC.loader
_MIGRATION = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MIGRATION)


def _free_pan_india_pin(session) -> str:
    """Allocate a non-master Coimbatore pincode absent from `postcodes`."""
    for n in range(641901, 641999):
        cand = str(n)
        in_postcodes = session.execute(
            text("SELECT 1 FROM postcodes WHERE pincode = :p LIMIT 1"),
            {"p": cand},
        ).fetchone()
        if not in_postcodes:
            return cand
    raise RuntimeError("No free non-master Pan-India pincode available in 641901-641998")


def _create_payload(pincode: str, features: list[str]) -> dict:
    return {
        "title": "Feature Test Apartment",
        "transaction_type": "RESALE",
        "property_type": "APARTMENT",
        "price_rupees": 7500000,
        "price_period": "TOTAL",
        "locality": "RS Puram Test",
        "city": "Coimbatore",
        "district": "Coimbatore",
        "state": "Tamil Nadu",
        "state_code": "TN",
        "pincode": pincode,
        "bedrooms": 3,
        "bathrooms": 2,
        "area_value": 1350,
        "area_unit": "sqft",
        "latitude": 11.0168,
        "longitude": 76.9558,
        "amenities": ["Lift"],
        "property_features": features,
        "other_rooms": ["Pooja Room"],
        "images": ["https://t.test/feature1.jpg"],
    }


def test_resolve_missing_features_as_feature_kind(client):
    _c, session = client
    ids = svc._resolve_amenity_ids(
        session,
        ["RERA Approved", "Brand New Construction"],
        "FEATURE",
    )
    assert len(ids) == 2

    # Case-insensitive resolution also works without duplicates
    ci_ids = svc._resolve_amenity_ids(
        session,
        ["rera approved", "BRAND NEW CONSTRUCTION", "RERA Approved"],
        "FEATURE",
    )
    assert ci_ids == ids


def test_create_listing_with_rera_approved_and_brand_new_construction(client):
    c, session = client
    token = _setup_owner_with_phone(c, "+919876543901")
    pin = _free_pan_india_pin(session)

    res = c.post(
        "/owner/listings",
        headers=auth_header(token),
        json=_create_payload(
            pin,
            ["RERA Approved", "Brand New Construction", "Vastu Compliant"],
        ),
    )
    assert res.status_code == 201, res.text
    data = res.json()
    assert set(data["property_features"]) == {
        "RERA Approved",
        "Brand New Construction",
        "Vastu Compliant",
    }

    stored = session.execute(
        text(
            "SELECT m.name, m.kind FROM listing_amenities la "
            "JOIN amenity_master m ON m.id = la.amenity_id "
            "WHERE la.property_listing_id = :lid AND m.kind = 'FEATURE'"
        ),
        {"lid": data["listing_id"]},
    ).fetchall()
    assert {name for name, _kind in stored} == {
        "RERA Approved",
        "Brand New Construction",
        "Vastu Compliant",
    }


def test_update_listing_with_new_and_existing_features(client):
    c, session = client
    token = _setup_owner_with_phone(c, "+919876543902")
    pin = _free_pan_india_pin(session)

    created = c.post(
        "/owner/listings",
        headers=auth_header(token),
        json=_create_payload(pin, ["Vastu Compliant"]),
    )
    assert created.status_code == 201, created.text
    lid = created.json()["listing_id"]

    updated = c.patch(
        f"/owner/listings/{lid}",
        headers=auth_header(token),
        json={
            "property_features": [
                "RERA Approved",
                "Brand New Construction",
                "Pet Friendly",
                "Modular Kitchen",
            ]
        },
    )
    assert updated.status_code == 200, updated.text
    assert set(updated.json()["property_features"]) == {
        "RERA Approved",
        "Brand New Construction",
        "Pet Friendly",
        "Modular Kitchen",
    }


def test_unknown_feature_name_still_rejected(client):
    c, session = client
    token = _setup_owner_with_phone(c, "+919876543903")
    pin = _free_pan_india_pin(session)

    with pytest.raises(ValueError, match="Unknown feature"):
        svc._resolve_amenity_ids(session, ["Not A Real Feature"], "FEATURE")

    res = c.post(
        "/owner/listings",
        headers=auth_header(token),
        json=_create_payload(pin, ["RERA Approved", "Not A Real Feature"]),
    )
    assert res.status_code == 422, res.text
    assert "Unknown feature" in res.json()["detail"]

    # Update endpoint also continues to reject unknown feature names
    created = c.post(
        "/owner/listings",
        headers=auth_header(token),
        json=_create_payload(pin, ["Vastu Compliant"]),
    )
    assert created.status_code == 201, created.text
    lid = created.json()["listing_id"]

    bad_patch = c.patch(
        f"/owner/listings/{lid}",
        headers=auth_header(token),
        json={"property_features": ["Brand New Construction", "Unknown Feature X"]},
    )
    assert bad_patch.status_code == 422, bad_patch.text


def test_migration_seed_idempotent_and_safe_downgrade(client):
    c, session = client
    before_rows = session.execute(
        text("SELECT id, name FROM amenity_master WHERE kind = 'FEATURE' ORDER BY id")
    ).fetchall()
    before_ids = {name: row_id for row_id, name in before_rows}
    assert "RERA Approved" in before_ids
    assert "Brand New Construction" in before_ids

    # Running seed helper twice preserves IDs and adds zero duplicate records
    _MIGRATION.seed_missing_features(session)
    _MIGRATION.seed_missing_features(session)
    after_rows = session.execute(
        text("SELECT id, name FROM amenity_master WHERE kind = 'FEATURE' ORDER BY id")
    ).fetchall()
    assert after_rows == before_rows

    # Safe downgrade deletes unreferenced target rows, preserves all others
    sp = session.begin_nested()
    try:
        _MIGRATION.remove_missing_features_if_unreferenced(session)
        remaining_names = {
            r[0]
            for r in session.execute(
                text("SELECT name FROM amenity_master WHERE kind = 'FEATURE'")
            ).fetchall()
        }
        assert "RERA Approved" not in remaining_names
        assert "Brand New Construction" not in remaining_names
        assert "Vastu Compliant" in remaining_names

        # Re-seeding inside savepoint restores both cleanly
        _MIGRATION.seed_missing_features(session)
        restored_names = {
            r[0]
            for r in session.execute(
                text("SELECT name FROM amenity_master WHERE kind = 'FEATURE'")
            ).fetchall()
        }
        assert "RERA Approved" in restored_names
        assert "Brand New Construction" in restored_names
    finally:
        sp.rollback()

    # Safe downgrade refuses to delete referenced rows when attached to a listing
    token = _setup_owner_with_phone(c, "+919876543904")
    pin = _free_pan_india_pin(session)
    created = c.post(
        "/owner/listings",
        headers=auth_header(token),
        json=_create_payload(pin, ["RERA Approved", "Brand New Construction"]),
    )
    assert created.status_code == 201, created.text
    _MIGRATION.remove_missing_features_if_unreferenced(session)
    kept_names = {
        r[0]
        for r in session.execute(
            text("SELECT name FROM amenity_master WHERE kind = 'FEATURE'")
        ).fetchall()
    }
    assert "RERA Approved" in kept_names
    assert "Brand New Construction" in kept_names
