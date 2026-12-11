"""Exact property location (Google Maps pin) — owner rules and visibility.

Rules under test (services/owner_listings.validate_coordinates and the
buyer/broker detail routes):

- A new listing submission (POST /owner/listings) needs both latitude and
  longitude; one alone, none, or out-of-range values are 422 with nothing
  written. google_place_id / formatted_address persist (optional).
- PATCH merges supplied coordinates over stored ones; a pin can change but
  never be cleared; a legacy listing without a pin keeps working for
  unrelated edits and may gain a pin only as a complete pair.
- Drafts stay free-form (location optional / partial / complete).
- REJECTED -> PENDING resubmission requires a valid pin.
- Guests never receive exact location fields; signed-in buyers do; dealers
  do only after the existing 404 + 402 AGENT_AREA_NOT_IN_PLAN gates; an agent
  using the public buyer detail gets the pin only inside its plan area.
- Migration g3h4i5j6k7l8 columns exist and are nullable.

Chennai polygon enforcement is intentionally not tested: no authoritative
boundary dataset exists in the repository (see owner_listings comments).
Rollback-isolated.
"""
from __future__ import annotations

from sqlalchemy import text

from tests.conftest import auth_header, register_phone
from tests.test_agent_buyer_activity import _agent
from tests.test_owner_leads import seed_owner_listing
from tests.test_owner_update import _post_listing, _setup_owner_with_phone

LAT, LNG = 13.0418, 80.2341  # T. Nagar, Chennai
PLACE_ID = "ChIJYTN9T-plUjoRM9RjaAunYW4"
FORMATTED = "T. Nagar, Chennai, Tamil Nadu 600017, India"
LOC_KEYS = ("latitude", "longitude", "google_place_id", "formatted_address")

_n = {"i": 0}


def _owner(c) -> str:
    _n["i"] += 1
    return _setup_owner_with_phone(c, f"+91955000{_n['i']:04d}")


def _count(session) -> int:
    return session.execute(text("SELECT COUNT(*) FROM property_listings")).scalar()


# --- CREATE ------------------------------------------------------------------

def test_create_with_both_coordinates_persists_pin_and_google_metadata(client):
    c, session = client
    tok = _owner(c)
    r = _post_listing(c, tok, "Pin Flat", latitude=LAT, longitude=LNG,
                      google_place_id=f"  {PLACE_ID}  ", formatted_address=FORMATTED)
    assert r.status_code == 201, r.text
    d = r.json()
    assert (d["latitude"], d["longitude"]) == (LAT, LNG)
    assert d["google_place_id"] == PLACE_ID  # trimmed
    assert d["formatted_address"] == FORMATTED
    row = session.execute(text(
        "SELECT pp.latitude, pp.longitude, pp.google_place_id, pp.formatted_address, pp.address_line "
        "FROM property_listings pl JOIN physical_properties pp ON pp.id=pl.physical_property_id "
        "WHERE pl.id=:l"), {"l": d["listing_id"]}).fetchone()
    assert (float(row[0]), float(row[1]), row[2], row[3]) == (LAT, LNG, PLACE_ID, FORMATTED)
    # address_line stays the owner's own entry; Google's string never replaces it.
    assert row[4] != FORMATTED
    # Owner detail read returns the same saved location.
    got = c.get(f"/owner/listings/{d['listing_id']}", headers=auth_header(tok)).json()
    assert tuple(got[k] for k in LOC_KEYS) == (LAT, LNG, PLACE_ID, FORMATTED)


def test_create_place_fields_optional_and_blank_is_null(client):
    c, _ = client
    tok = _owner(c)
    r = _post_listing(c, tok, "Pin Only", latitude=LAT, longitude=LNG,
                      google_place_id="   ", formatted_address="")
    assert r.status_code == 201, r.text
    assert r.json()["google_place_id"] is None and r.json()["formatted_address"] is None


def _post_raw(c, tok, title, payload_mut):
    """POST bypassing the conftest default coordinates (raw client call)."""
    from tests.conftest import fresh_pincode, paired_locality

    pin = fresh_pincode(c)
    body = {
        "title": title, "transaction_type": "RENT", "property_type": "APARTMENT",
        "price_rupees": 25000, "price_period": "MONTHLY",
        "locality": paired_locality(c, pin, "Loc"), "city": "Chennai", "pincode": pin,
    }
    payload_mut(body)
    return c.post("/owner/listings", json=body, headers=auth_header(tok))


def test_create_without_or_with_partial_coordinates_is_rejected_atomically(client):
    c, session = client
    tok = _owner(c)
    before = _count(session)
    cases = [
        ("none", lambda b: None, "latitude and longitude are required"),
        ("lat-only", lambda b: b.update(latitude=LAT), "supplied together"),
        ("lng-only", lambda b: b.update(longitude=LNG), "supplied together"),
        ("null-pair", lambda b: b.update(latitude=None, longitude=None), "are required"),
    ]
    for name, mut, msg in cases:
        r = _post_raw(c, tok, f"No Pin {name}", mut)
        assert r.status_code == 422, (name, r.text)
        assert msg in r.json()["detail"], (name, r.text)
    assert _count(session) == before  # nothing written


def test_create_out_of_range_coordinates_rejected(client):
    c, session = client
    tok = _owner(c)
    before = _count(session)
    for lat, lng in ((90.0001, LNG), (-91, LNG), (LAT, 180.5), (LAT, -181)):
        r = _post_raw(c, tok, "Bad Range", lambda b: b.update(latitude=lat, longitude=lng))
        assert r.status_code == 422, r.text
    for over in ({"google_place_id": "x" * 256}, {"formatted_address": "y" * 501}):
        r = _post_raw(c, tok, "Too Long", lambda b: b.update(latitude=LAT, longitude=LNG, **over))
        assert r.status_code == 422, r.text
    assert _count(session) == before


def test_service_rejects_missing_coordinates_directly(client):
    """A direct service call cannot bypass the rule (mirrors the router)."""
    import pytest
    from app.services import owner_listings as svc

    with pytest.raises(ValueError, match="are required"):
        svc.validate_coordinates(None, None)
    with pytest.raises(ValueError, match="together"):
        svc.validate_coordinates(LAT, None)
    with pytest.raises(ValueError, match="out of range"):
        svc.validate_coordinates(float("nan"), LNG)
    assert svc.validate_coordinates("13.5", 80) == (13.5, 80.0)
    # WGS84 range boundaries are inclusive.
    assert svc.validate_coordinates(90, 180) == (90.0, 180.0)
    assert svc.validate_coordinates(-90, -180) == (-90.0, -180.0)


# --- UPDATE ------------------------------------------------------------------

def _legacy_listing(c, session, tok) -> int:
    """A listing created normally, then turned into a legacy (no pin) row."""
    lid = _post_listing(c, tok, "Legacy Flat").json()["listing_id"]
    session.execute(text(
        "UPDATE physical_properties pp JOIN property_listings pl ON pl.physical_property_id=pp.id "
        "SET pp.latitude=NULL, pp.longitude=NULL WHERE pl.id=:l"), {"l": lid})
    session.flush()
    return lid


def test_update_changes_pin_and_metadata(client):
    c, _ = client
    tok = _owner(c)
    lid = _post_listing(c, tok, "Move Pin").json()["listing_id"]
    r = c.patch(f"/owner/listings/{lid}", json={"latitude": LAT, "longitude": LNG,
                "google_place_id": PLACE_ID, "formatted_address": FORMATTED},
                headers=auth_header(tok))
    assert r.status_code == 200, r.text
    assert tuple(r.json()[k] for k in LOC_KEYS) == (LAT, LNG, PLACE_ID, FORMATTED)
    # One coordinate alone merges with the stored other one.
    r = c.patch(f"/owner/listings/{lid}", json={"latitude": 13.05}, headers=auth_header(tok))
    assert r.status_code == 200, r.text
    assert (r.json()["latitude"], r.json()["longitude"]) == (13.05, LNG)
    # Place metadata can be cleared without touching the pin.
    r = c.patch(f"/owner/listings/{lid}", json={"google_place_id": None}, headers=auth_header(tok))
    assert r.status_code == 200 and r.json()["google_place_id"] is None
    assert r.json()["latitude"] == 13.05


def test_update_cannot_clear_coordinates(client):
    c, _ = client
    tok = _owner(c)
    lid = _post_listing(c, tok, "Keep Pin", latitude=LAT, longitude=LNG).json()["listing_id"]
    for body in ({"latitude": None}, {"longitude": None}, {"latitude": None, "longitude": None},
                 {"latitude": None, "longitude": LNG}):
        r = c.patch(f"/owner/listings/{lid}", json=body, headers=auth_header(tok))
        assert r.status_code == 422, (body, r.text)
        assert "cannot be cleared" in r.json()["detail"]
    got = c.get(f"/owner/listings/{lid}", headers=auth_header(tok)).json()
    assert (got["latitude"], got["longitude"]) == (LAT, LNG)
    r = c.patch(f"/owner/listings/{lid}", json={"latitude": 95}, headers=auth_header(tok))
    assert r.status_code == 422


def test_legacy_listing_unrelated_edit_and_new_pin(client):
    c, session = client
    tok = _owner(c)
    lid = _legacy_listing(c, session, tok)
    # Unrelated edit on a legacy (no pin) listing still works.
    r = c.patch(f"/owner/listings/{lid}", json={"title": "Legacy Renamed", "bedrooms": 3},
                headers=auth_header(tok))
    assert r.status_code == 200, r.text
    assert r.json()["title"] == "Legacy Renamed" and r.json()["latitude"] is None
    # Half a pin on a legacy listing is a pair error; a full pair is accepted.
    r = c.patch(f"/owner/listings/{lid}", json={"latitude": LAT}, headers=auth_header(tok))
    assert r.status_code == 422 and "together" in r.json()["detail"]
    r = c.patch(f"/owner/listings/{lid}", json={"latitude": LAT, "longitude": LNG},
                headers=auth_header(tok))
    assert r.status_code == 200, r.text
    assert (r.json()["latitude"], r.json()["longitude"]) == (LAT, LNG)


# --- DRAFTS ------------------------------------------------------------------

def test_drafts_save_with_empty_partial_or_complete_location(client):
    c, _ = client
    tok = _owner(c)
    h = auth_header(tok)
    for form in ({}, {"latitude": LAT}, {"latitude": LAT, "longitude": LNG,
                 "google_place_id": PLACE_ID, "formatted_address": FORMATTED}):
        r = c.post("/owner/drafts", json={"transaction_type": "RENT", "form_data": form}, headers=h)
        assert r.status_code == 201, r.text
        did = r.json()["id"]
        assert r.json()["form_data"] == form
        r = c.put(f"/owner/drafts/{did}", json={"form_data": {**form, "landmark": "x"}}, headers=h)
        assert r.status_code == 200, r.text


# --- RESUBMISSION --------------------------------------------------------------

def _reject(session, lid):
    session.execute(text("UPDATE property_listings SET verification_status='REJECTED' WHERE id=:l"),
                    {"l": lid})
    session.flush()


def test_rejected_listing_without_pin_cannot_resubmit(client):
    c, session = client
    tok = _owner(c)
    lid = _legacy_listing(c, session, tok)
    _reject(session, lid)
    r = c.post(f"/owner/listings/{lid}/submit", headers=auth_header(tok))
    assert r.status_code == 422, r.text
    assert "are required" in r.json()["detail"]
    assert session.execute(text("SELECT verification_status FROM property_listings WHERE id=:l"),
                           {"l": lid}).scalar() == "REJECTED"


def test_rejected_listing_with_pin_resubmits(client):
    c, session = client
    tok = _owner(c)
    lid = _legacy_listing(c, session, tok)
    _reject(session, lid)
    assert c.patch(f"/owner/listings/{lid}", json={"latitude": LAT, "longitude": LNG},
                   headers=auth_header(tok)).status_code == 200
    r = c.post(f"/owner/listings/{lid}/submit", headers=auth_header(tok))
    assert r.status_code == 200, r.text
    assert r.json()["verification_status"] == "PENDING"


# --- VISIBILITY ----------------------------------------------------------------

def _pinned_listing(session) -> int:
    lid, _, _ = seed_owner_listing(session)
    session.execute(text(
        "UPDATE physical_properties pp JOIN property_listings pl ON pl.physical_property_id=pp.id "
        "SET pp.latitude=:a, pp.longitude=:b, pp.google_place_id=:p, pp.formatted_address=:f "
        "WHERE pl.id=:l"), {"a": LAT, "b": LNG, "p": PLACE_ID, "f": FORMATTED, "l": lid})
    session.flush()
    return lid


def test_guest_never_receives_exact_location(client):
    c, session = client
    lid = _pinned_listing(session)
    r = c.get(f"/buyer/listings/{lid}")
    assert r.status_code == 200, r.text
    d = r.json()
    assert all(d[k] is None for k in LOC_KEYS)
    body = r.text
    assert str(LAT) not in body and str(LNG) not in body and PLACE_ID not in body
    assert FORMATTED not in body
    # Lists and similar never carry the pin either.
    assert "latitude" not in c.get("/buyer/listings").text


def test_signed_in_buyer_receives_exact_location(client):
    c, session = client
    lid = _pinned_listing(session)
    tok = register_phone(c, "+919550100001")
    r = c.get(f"/buyer/listings/{lid}", headers=auth_header(tok["access_token"]))
    assert r.status_code == 200, r.text
    assert tuple(r.json()[k] for k in LOC_KEYS) == (LAT, LNG, PLACE_ID, FORMATTED)


def test_invalid_token_is_not_downgraded_to_guest(client):
    c, session = client
    lid = _pinned_listing(session)
    r = c.get(f"/buyer/listings/{lid}", headers={"Authorization": "Bearer not-a-token"})
    assert r.status_code == 401


def test_dealer_in_plan_receives_location_out_of_plan_withholds_location_and_contact(client):
    c, session = client
    lid = _pinned_listing(session)
    other = _pinned_listing(session)  # different postcode, outside the trial area
    h, _ = _agent(c, session, lid)
    r = c.get(f"/broker/listings/{lid}", headers=h)
    assert r.status_code == 200, r.text
    assert tuple(r.json()[k] for k in LOC_KEYS) == (LAT, LNG, PLACE_ID, FORMATTED)
    assert r.json()["contact_accessible"] is True
    r = c.get(f"/broker/listings/{other}", headers=h)
    assert r.status_code == 200
    assert all(r.json()[k] is None for k in LOC_KEYS)
    assert r.json()["contact_accessible"] is False
    assert r.json()["contact_access_reason"] == "AREA_NOT_PURCHASED"
    assert str(LAT) not in r.text
    # Contact reveal outside purchased/trial area is refused with 402 AREA_NOT_PURCHASED.
    cr = c.post(f"/broker/listings/{other}/contact", headers=h)
    assert cr.status_code == 402 and cr.json()["detail"]["code"] == "AREA_NOT_PURCHASED"
    # Public buyer detail used by the same agent: the listing stays readable,
    # but the pin is withheld outside the plan area and given inside it.
    r = c.get(f"/buyer/listings/{other}", headers=h)
    assert r.status_code == 200 and all(r.json()[k] is None for k in LOC_KEYS)
    assert r.json()["contact_accessible"] is False
    r = c.get(f"/buyer/listings/{lid}", headers=h)
    assert r.status_code == 200 and r.json()["latitude"] == LAT


def test_hidden_listing_still_404_for_every_caller(client):
    c, session = client
    lid, _, _ = seed_owner_listing(session, verification="PENDING")
    tok = register_phone(c, "+919550100002")
    assert c.get(f"/buyer/listings/{lid}").status_code == 404
    assert c.get(f"/buyer/listings/{lid}", headers=auth_header(tok["access_token"])).status_code == 404


def test_legacy_listing_without_pin_remains_readable(client):
    c, session = client
    lid, _, _ = seed_owner_listing(session)  # seeded rows have no pin
    tok = register_phone(c, "+919550100003")
    for headers in ({}, auth_header(tok["access_token"])):
        r = c.get(f"/buyer/listings/{lid}", headers=headers)
        assert r.status_code == 200, r.text
        assert all(r.json()[k] is None for k in LOC_KEYS)
    h, _ = _agent(c, session, lid)
    r = c.get(f"/broker/listings/{lid}", headers=h)
    assert r.status_code == 200 and r.json()["latitude"] is None


# --- MIGRATION -------------------------------------------------------------------

def test_google_location_columns_exist_and_are_nullable(client):
    _, session = client
    cols = {
        r[0]: (r[1], r[2], r[3])
        for r in session.execute(text(
            "SELECT COLUMN_NAME, IS_NULLABLE, DATA_TYPE, CHARACTER_MAXIMUM_LENGTH "
            "FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
            "AND TABLE_NAME = 'physical_properties'")).fetchall()
    }
    assert cols["google_place_id"] == ("YES", "varchar", 255)
    assert cols["formatted_address"] == ("YES", "varchar", 500)
    # Reused, not recreated: still the original DECIMAL(10,7) pair.
    assert cols["latitude"][1] == "decimal" and cols["longitude"][1] == "decimal"
