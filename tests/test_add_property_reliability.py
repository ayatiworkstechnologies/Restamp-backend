"""End-to-end backend Add Property reliability tests (disposable DB only).

Verifies:
1. Numeric overflow inputs return clean HTTP 422 validation errors (never HTTP 500 DataError).
2. Whitespace-only required text (title, locality, city) is rejected with HTTP 422; whitespace
   in optional `floor_on` normalizes to NULL.
3. All supported PropertyType & TransactionType combinations (including Studio Apartment, Builder
   Floor, Commercial Land, Agricultural Land, Plot + Lease) create and fetch cleanly via
   POST /owner/listings and GET /owner/listings/{id}.
4. Unicode / special characters in titles, descriptions, and Pan-India addresses persist verbatim.
5. Multipart photo uploads preserve cover invariant (`order_index == 0`) and PATCH reorder updates
   persisted photo sequence cleanly.
"""
from __future__ import annotations

import io
import pytest
from sqlalchemy import text
from tests.conftest import (
    auth_header,
    fresh_pincode,
    grant_test_posting_plan,
    paired_locality,
    register_phone,
)
from tests.test_owner_photos import JPEG_BYTES, PNG_1PX, _mock_cloud


def _setup_owner(client, phone: str) -> str:
    tok = register_phone(client, phone)["access_token"]
    r = client.post("/users/me/role", json={"role": "OWNER"}, headers=auth_header(tok))
    assert r.status_code == 200, r.text
    grant_test_posting_plan(client, auth_header(tok))
    return tok


def _base_payload(client, **overrides) -> dict:
    pin = overrides.pop("pincode", None) or fresh_pincode(client)
    locality = overrides.pop("locality", None) or paired_locality(client, pin, "Rel")
    payload = {
        "title": "Reliable 2BHK Apartment",
        "transaction_type": "RENT",
        "property_type": "APARTMENT",
        "price_rupees": 25000,
        "price_period": "MONTHLY",
        "locality": locality,
        "city": "Chennai",
        "state": "Tamil Nadu",
        "state_code": "TN",
        "district": "Chennai",
        "pincode": pin,
        "latitude": 13.0827,
        "longitude": 80.2707,
        "area_value": 1200,
        "area_unit": "sqft",
        "bedrooms": 2,
        "bathrooms": 2,
        "total_floors": 8,
        "floor_on": "3",
        "contact_phone": "+919840100099",
    }
    payload.update(overrides)
    return payload


@pytest.mark.parametrize(
    "bad_fields",
    [
        {"total_floors": 70000},
        {"area_value": 5_000_000_000},
        {"built_up_area": 5_000_000_000},
        {"super_built_up_area": 5_000_000_000},
        {"price_rupees": 1_000_000_000_000},
        {"rent_terms": {"security_deposit_rupees": 1_000_000_000_000}},
        {"rent_terms": {"maintenance_rupees": 1_000_000_000_000}},
        {"rent_terms": {"agreement_months": "70000"}},
        {"rent_terms": {"lock_in_months": "70000"}},
    ],
)
def test_numeric_overflow_returns_422_never_500(client, bad_fields):
    c, _ = client
    token = _setup_owner(c, "+919840199001")
    payload = _base_payload(c, **bad_fields)
    r = c.post("/owner/listings", json=payload, headers=auth_header(token))
    assert r.status_code == 422, f"Expected 422 for {bad_fields}, got {r.status_code}: {r.text}"


@pytest.mark.parametrize("field", ["title", "locality", "city"])
def test_whitespace_only_required_text_rejected_with_422(client, field):
    c, _ = client
    token = _setup_owner(c, "+919840199002")
    payload = _base_payload(c, **{field: "   \t  "})
    r = c.post("/owner/listings", json=payload, headers=auth_header(token))
    assert r.status_code == 422, f"Expected 422 for blank {field}, got {r.status_code}: {r.text}"


def test_whitespace_floor_on_normalizes_to_none(client):
    c, _ = client
    token = _setup_owner(c, "+919840199003")
    payload = _base_payload(c, floor_on="   ")
    r = c.post("/owner/listings", json=payload, headers=auth_header(token))
    assert r.status_code == 201, r.text
    assert r.json()["floor_on"] is None


@pytest.mark.parametrize(
    "case",
    [
        {"transaction_type": "BUY", "property_type": "APARTMENT", "property_subtype": "Builder Floor", "price_rupees": 9500000, "price_period": "TOTAL"},
        {"transaction_type": "RESALE", "property_type": "APARTMENT", "property_subtype": "Studio Apartment", "price_rupees": 4500000, "price_period": "TOTAL", "bedrooms": 1},
        {"transaction_type": "LEASE", "property_type": "PLOT", "price_rupees": 50000, "price_period": "MONTHLY", "bedrooms": None, "bathrooms": None, "total_floors": None, "floor_on": None, "rent_terms": {"security_deposit_rupees": 0, "maintenance_rupees": 0}},
        {"transaction_type": "RESALE", "property_type": "AGRICULTURAL_LAND", "price_rupees": 12000000, "price_period": "TOTAL", "bedrooms": None, "bathrooms": None, "total_floors": None, "floor_on": None},
        {"transaction_type": "BUY", "property_type": "COMMERCIAL", "property_subtype": "Commercial Land", "price_rupees": 25000000, "price_period": "TOTAL", "bedrooms": None, "bathrooms": None, "total_floors": None, "floor_on": None},
    ],
)
def test_supported_property_type_and_transaction_matrix(client, case):
    c, _ = client
    token = _setup_owner(c, "+919840199004")
    payload = _base_payload(c, **case)
    r = c.post("/owner/listings", json=payload, headers=auth_header(token))
    assert r.status_code == 201, r.text
    created = r.json()
    fetched = c.get(f"/owner/listings/{created['listing_id']}", headers=auth_header(token))
    assert fetched.status_code == 200
    body = fetched.json()
    assert body["transaction_type"] == case["transaction_type"]
    assert body["property_type"] == case["property_type"]
    if "property_subtype" in case:
        assert body["property_subtype"] == case["property_subtype"]


def test_unicode_special_chars_and_pan_india_round_trip(client):
    c, session = client
    token = _setup_owner(c, "+919840199005")
    pin = next(
        f"682{n:03d}"
        for n in range(99, 0, -1)
        if session.execute(text("SELECT id FROM postcodes WHERE pincode=:p"), {"p": f"682{n:03d}"}).fetchone() is None
    )
    title = "Kāveri Enclave & Co. — ₹45L / Near Metro"
    desc = "Spacious corner flat • 100% Vastu compliant — East facing & airy."
    payload = _base_payload(
        c,
        title=title,
        description=desc,
        city="Kochi",
        district="Ernakulam",
        state="Kerala",
        state_code="KL",
        pincode=pin,
        locality="Fort Kochi",
        latitude=9.9658,
        longitude=76.2421,
    )
    r = c.post("/owner/listings", json=payload, headers=auth_header(token))
    assert r.status_code == 201, r.text
    lid = r.json()["listing_id"]
    fetched = c.get(f"/owner/listings/{lid}", headers=auth_header(token)).json()
    assert fetched["title"] == title
    assert fetched["description"] == desc
    assert fetched["state"] == "Kerala"
    assert fetched["city"] == "Kochi"
    assert fetched["pincode"] == pin


def test_patch_overflow_returns_422_and_cover_reorder_persists(client, monkeypatch):
    from app import config as config_module
    from app.services import photo_storage as photo_svc

    monkeypatch.setattr(config_module.settings, "CLOUDINARY_CLOUD_NAME", "test-cloud")
    counter = {"n": 0}

    def fake_upload(listing_id, data, extension, mime_type):
        counter["n"] += 1
        pid = f"restamp/listings/{listing_id}/photos/p{counter['n']}"
        return f"https://res.cloudinary.com/demo/image/upload/{pid}{extension}", pid, len(data)

    monkeypatch.setattr(photo_svc, "upload_listing_image", fake_upload)
    monkeypatch.setattr(photo_svc, "delete_uploaded_image", lambda public_id: None)
    c, _ = client
    token = _setup_owner(c, "+919840199006")
    r = c.post("/owner/listings", json=_base_payload(c), headers=auth_header(token))
    assert r.status_code == 201, r.text
    lid = r.json()["listing_id"]

    # Overflow on PATCH must return 422, not 500
    bad_patch = c.patch(
        f"/owner/listings/{lid}",
        json={"price_rupees": 1_000_000_000_000},
        headers=auth_header(token),
    )
    assert bad_patch.status_code == 422, bad_patch.text

    # Upload 2 photos; first uploaded becomes cover_index 0
    up1 = c.post(
        f"/owner/listings/{lid}/photos",
        files={"file": ("first.png", io.BytesIO(PNG_1PX), "image/png")},
        data={"category": "Living Room"},
        headers=auth_header(token),
    )
    up2 = c.post(
        f"/owner/listings/{lid}/photos",
        files={"file": ("second.jpg", io.BytesIO(JPEG_BYTES), "image/jpeg")},
        data={"category": "Exterior"},
        headers=auth_header(token),
    )
    assert up1.status_code == 201 and up2.status_code == 201
    p1, p2 = up1.json(), up2.json()
    assert p1["order_index"] == 0 and p1["is_cover"] is True
    assert p2["order_index"] == 1 and p2["is_cover"] is False

    # Reorder via PATCH so second photo becomes cover (index 0)
    reordered = c.patch(
        f"/owner/listings/{lid}",
        json={"photos": [{"url": p2["url"], "category": "Exterior"}, {"url": p1["url"], "category": "Living Room"}]},
        headers=auth_header(token),
    )
    assert reordered.status_code == 200, reordered.text
    photos = reordered.json()["photos"]
    assert photos[0]["url"] == p2["url"] and photos[0]["is_cover"] is True
    assert reordered.json()["cover_image_url"] == p2["url"]
