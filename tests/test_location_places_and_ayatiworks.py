"""Regression tests for Google Places State/District autocomplete,
Ayatiworks (ChIJ-XNgL6ZnUjoR6oqfxRzldcA) / Chennai Master PIN 600018
neighborhood handling, test-garbage district filtering, and Property Name title
round-trips. Completely offline using mocked Google HTTP fixtures.
"""
from __future__ import annotations

import uuid

from sqlalchemy import text

from app.models.location_master import (
    AgentLocationGroup,
    LocationMasterRecord,
    LocationMasterState,
)
from app.services.google_places import parse_indian_address_components
from tests.conftest import auth_header, grant_test_posting_plan, register_phone

SECRET_KEY = "AIzaSyTESTKEY_NEVER_LEAK_123456"

AYATIWORKS_PLACE_ID = "ChIJ-XNgL6ZnUjoR6oqfxRzldcA"
AYATIWORKS_DETAILS_FIXTURE = {
    "id": AYATIWORKS_PLACE_ID,
    "displayName": {"text": "Ayatiworks Technologies LLP", "languageCode": "en"},
    "formattedAddress": (
        "No.18/24, TTK Road, RK Nagar 1st Cross St, Cooperative Colony, "
        "Sri Ram Nagar, Alwarpet, Chennai, Tamil Nadu 600018, India"
    ),
    "location": {"latitude": 13.032887, "longitude": 80.2508512},
    "addressComponents": [
        {"longText": "18/24", "shortText": "18/24", "types": ["street_number"]},
        {"longText": "TTK Road", "shortText": "TTK Rd", "types": ["route"]},
        {"longText": "Cooperative Colony", "shortText": "Cooperative Colony", "types": ["sublocality_level_3", "sublocality", "political"]},
        {"longText": "Sri Ram Nagar", "shortText": "Sri Ram Nagar", "types": ["sublocality_level_2", "sublocality", "political"]},
        {"longText": "Alwarpet", "shortText": "Alwarpet", "types": ["sublocality_level_1", "sublocality", "political"]},
        {"longText": "Chennai", "shortText": "Chennai", "types": ["locality", "political"]},
        {"longText": "Mylapore", "shortText": "Mylapore", "types": ["administrative_area_level_4", "political"]},
        {"longText": "Chennai", "shortText": "Chennai", "types": ["administrative_area_level_3", "political"]},
        {"longText": "Tamil Nadu", "shortText": "TN", "types": ["administrative_area_level_1", "political"]},
        {"longText": "600018", "shortText": "600018", "types": ["postal_code"]},
        {"longText": "India", "shortText": "IN", "types": ["country", "political"]},
    ],
}


def _owner(c, phone: str) -> dict[str, str]:
    tok = register_phone(c, phone)["access_token"]
    h = auth_header(tok)
    assert c.post("/users/me/role", json={"role": "OWNER"}, headers=h).status_code == 200
    grant_test_posting_plan(c, h)
    return h


def _install_google_mock(monkeypatch, *, responses: list[tuple[int, dict]]):
    import httpx
    from app.config import settings
    from app.services import google_places as svc

    monkeypatch.setattr(settings, "GOOGLE_MAPS_SERVER_API_KEY", SECRET_KEY)
    calls: list[dict] = []
    queue = list(responses)

    def _fake_request(method, url, params=None, json=None, headers=None, **kwargs):
        calls.append({"method": method, "url": url, "params": params, "json": json, "headers": headers})
        code, body = queue.pop(0)
        return httpx.Response(code, json=body, request=httpx.Request(method, url))

    monkeypatch.setattr(svc.httpx, "request", _fake_request)
    return calls


def _seed_master_pin(session, pincode: str, primary_name: str, zone: str, records: list[str]) -> None:
    st = session.query(LocationMasterState).filter(LocationMasterState.id == 1).first()
    if st is None:
        session.add(LocationMasterState(id=1, committed_version=1, published_version=1))
    else:
        st.committed_version = max(int(st.committed_version or 0), 1)
        st.published_version = max(int(st.published_version or 0), 1)

    if session.query(AgentLocationGroup).filter(AgentLocationGroup.pincode == pincode).first() is None:
        session.add(AgentLocationGroup(
            pincode=pincode,
            postcode_id=None,
            primary_name=primary_name,
            zone=zone,
            needs_review=False,
            is_active=True,
            created_version=1,
            updated_version=1,
        ))
    next_rec = (session.execute(text("SELECT COALESCE(MAX(record_no), 0) + 1 FROM location_master_records")).scalar() or 1)
    for idx, name in enumerate(records):
        exists = (
            session.query(LocationMasterRecord.id)
            .filter(LocationMasterRecord.pincode == pincode, LocationMasterRecord.display_name == name)
            .first()
        )
        if exists is None:
            session.add(LocationMasterRecord(
                record_no=int(next_rec) + idx,
                raw_name=name,
                display_name=name,
                pincode=pincode,
                zone=zone,
                source="SEED",
                version=1,
                is_active=True,
            ))
    session.flush()


def test_google_places_states_and_districts_endpoints_filter_and_scope(client, monkeypatch):
    c, _ = client
    h = _owner(c, "+919840910001")
    # Unauthorized check for guests / empty district state check
    assert c.get("/owner/places/states", params={"q": "t"}).status_code in (401, 403)
    assert c.get("/owner/places/districts", params={"state": "", "q": "c"}, headers=h).status_code == 422

    calls = _install_google_mock(
        monkeypatch,
        responses=[
            (
                200,
                {
                    "suggestions": [
                        {
                            "placePrediction": {
                                "placeId": "ChIJStateTN",
                                "text": {"text": "Tamil Nadu, India"},
                                "structuredFormat": {"mainText": {"text": "Tamil Nadu"}, "secondaryText": {"text": "India"}},
                                "types": ["administrative_area_level_1", "political"],
                            }
                        },
                        {
                            "placePrediction": {
                                "placeId": "ChIJNoiseSub",
                                "text": {"text": "T. Nagar, Chennai, Tamil Nadu"},
                                "structuredFormat": {"mainText": {"text": "T. Nagar"}, "secondaryText": {"text": "Chennai"}},
                                "types": ["sublocality_level_1", "political"],
                            }
                        },
                        {
                            "placePrediction": {
                                "placeId": "ChIJGarbage",
                                "text": {"text": "Seed State, India"},
                                "structuredFormat": {"mainText": {"text": "Seed State"}, "secondaryText": {"text": "India"}},
                                "types": ["administrative_area_level_1", "political"],
                            }
                        },
                    ]
                },
            ),
            (
                200,
                {
                    "suggestions": [
                        {
                            "placePrediction": {
                                "placeId": "ChIJCoimbatore",
                                "text": {"text": "Coimbatore, Tamil Nadu, India"},
                                "structuredFormat": {"mainText": {"text": "Coimbatore"}, "secondaryText": {"text": "Tamil Nadu, India"}},
                                "types": ["locality", "political"],
                            }
                        },
                        {
                            "placePrediction": {
                                "placeId": "ChIJChennai",
                                "text": {"text": "Chennai, Tamil Nadu, India"},
                                "structuredFormat": {"mainText": {"text": "Chennai"}, "secondaryText": {"text": "Tamil Nadu, India"}},
                                "types": ["locality", "political"],
                            }
                        },
                        {
                            "placePrediction": {
                                "placeId": "ChIJCuddalore",
                                "text": {"text": "Cuddalore, Tamil Nadu, India"},
                                "structuredFormat": {"mainText": {"text": "Cuddalore"}, "secondaryText": {"text": "Tamil Nadu, India"}},
                                "types": ["locality", "political"],
                            }
                        },
                        {
                            "placePrediction": {
                                "placeId": "ChIJChengalpattu",
                                "text": {"text": "Chengalpattu, Tamil Nadu, India"},
                                "structuredFormat": {"mainText": {"text": "Chengalpattu"}, "secondaryText": {"text": "Tamil Nadu, India"}},
                                "types": ["locality", "political"],
                            }
                        },
                        {
                            "placePrediction": {
                                "placeId": "ChIJE2E",
                                "text": {"text": "E2E District, Tamil Nadu, India"},
                                "structuredFormat": {"mainText": {"text": "E2E District"}, "secondaryText": {"text": "Tamil Nadu, India"}},
                                "types": ["administrative_area_level_2", "political"],
                            }
                        },
                        {
                            "placePrediction": {
                                "placeId": "ChIJChitoor",
                                "text": {"text": "Chittoor, Andhra Pradesh, India"},
                                "structuredFormat": {"mainText": "Chittoor", "mainText": {"text": "Chittoor"}, "secondaryText": {"text": "Andhra Pradesh, India"}},
                                "types": ["locality", "political"],
                            }
                        },
                        {
                            "placePrediction": {
                                "placeId": "ChIJPoi",
                                "text": {"text": "Chennai Central Station, Chennai, Tamil Nadu, India"},
                                "structuredFormat": {"mainText": {"text": "Chennai Central Station"}, "secondaryText": {"text": "Tamil Nadu, India"}},
                                "types": ["establishment", "point_of_interest"],
                            }
                        },
                    ]
                },
            ),
        ],
    )

    r_states = c.get("/owner/places/states", params={"q": "t"}, headers=h)
    assert r_states.status_code == 200, r_states.text
    st_items = r_states.json()["items"]
    assert [i["name"] for i in st_items] == ["Tamil Nadu"]
    assert st_items[0]["state_code"] == "TN"
    assert calls[0]["json"]["includedPrimaryTypes"] == ["administrative_area_level_1"]

    r_dist = c.get("/owner/places/districts", params={"state": "Tamil Nadu", "q": "c"}, headers=h)
    assert r_dist.status_code == 200, r_dist.text
    dist_names = [d["name"] for d in r_dist.json()["items"]]
    assert dist_names == ["Chengalpattu", "Chennai", "Coimbatore", "Cuddalore"]
    assert "E2E District" not in dist_names
    assert "Chittoor" not in dist_names
    assert "Chennai Central Station" not in dist_names
    assert calls[1]["json"]["input"] == "Tamil Nadu c"
    assert calls[1]["json"]["includedRegionCodes"] == ["in"]
    assert calls[1]["json"]["includedPrimaryTypes"] == ["(regions)"]


def test_ayatiworks_place_details_and_600018_alwarpet_post_and_guards(client, monkeypatch):
    c, session = client
    h = _owner(c, "+919840910002")

    # Seed Chennai 600018 Master (Teynampet + 6 sub-areas WITHOUT "Alwarpet") and 600040 Master (Anna Nagar)
    _seed_master_pin(
        session,
        "600018",
        "Teynampet",
        "Central Chennai",
        ["Abiramapuram", "Chamiers Road", "Eldams Road", "Ms Accountant General", "Teynampet", "Teynampet South"],
    )
    _seed_master_pin(session, "600040", "Anna Nagar", "North Chennai", ["Anna Nagar", "Anna Nagar West"])

    # Direct component check confirms establishment/street stay out of locality
    parsed = parse_indian_address_components(AYATIWORKS_DETAILS_FIXTURE["addressComponents"])
    assert parsed["locality"] == "Alwarpet"
    assert parsed["sub_locality"] == "Sri Ram Nagar"
    assert parsed["city"] == "Chennai"
    assert parsed["district"] == "Chennai"
    assert parsed["state"] == "Tamil Nadu"
    assert parsed["state_code"] == "TN"
    assert parsed["postal_code"] == "600018"
    assert parsed["street_address"] == "18/24, TTK Road"

    ra_place_id = "ChIJ_RAPuram_600018"
    ra_fixture = {
        "id": ra_place_id,
        "displayName": {"text": "R.A. Puram Apartment"},
        "formattedAddress": "RA Puram, Chennai, Tamil Nadu 600018, India",
        "location": {"latitude": 13.025, "longitude": 80.258},
        "addressComponents": [
            {"longText": "R.A. Puram", "types": ["sublocality_level_1", "sublocality", "political"]},
            {"longText": "Chennai", "types": ["locality", "political"]},
            {"longText": "Chennai", "types": ["administrative_area_level_3", "political"]},
            {"longText": "Tamil Nadu", "shortText": "TN", "types": ["administrative_area_level_1", "political"]},
            {"longText": "600018", "types": ["postal_code"]},
        ],
    }

    _install_google_mock(
        monkeypatch,
        responses=[
            (200, AYATIWORKS_DETAILS_FIXTURE),
            (200, ra_fixture),
        ],
    )

    r_place = c.get(f"/owner/places/{AYATIWORKS_PLACE_ID}", headers=h)
    assert r_place.status_code == 200, r_place.text
    p_data = r_place.json()
    assert p_data["establishment_name"] == "Ayatiworks Technologies LLP"
    assert p_data["locality"] == "Alwarpet"
    assert p_data["sub_locality"] == "Sri Ram Nagar"
    assert p_data["postal_code"] == "600018"

    base_listing = {
        "title": "Sunrise Residency",
        "transaction_type": "RENT",
        "property_type": "APARTMENT",
        "price_rupees": 45000,
        "price_period": "MONTHLY",
        "state": "Tamil Nadu",
        "state_code": "TN",
        "district": "Chennai",
        "city": "Chennai",
        "locality": "Alwarpet",
        "sub_locality": "Sri Ram Nagar",
        "pincode": "600018",
        "latitude": 13.032887,
        "longitude": 80.2508512,
        "google_place_id": AYATIWORKS_PLACE_ID,
        "formatted_address": p_data["formatted_address"],
        "area_value": 1400,
        "area_unit": "sqft",
        "bedrooms": 2,
        "bathrooms": 2,
        "contact_phone": "+919840910002",
    }

    # First ensure Teynampet postcode row exists for 600018 (just like production catalog)
    r_teyn = c.post("/owner/listings", json={**base_listing, "title": "Teynampet Anchor", "locality": "Teynampet", "google_place_id": None}, headers=h)
    assert r_teyn.status_code == 201, r_teyn.text

    # 1. Verified Ayatiworks Alwarpet + 600018 succeeds!
    r_alw = c.post("/owner/listings", json=base_listing, headers=h)
    assert r_alw.status_code == 201, r_alw.text
    d_alw = r_alw.json()
    assert d_alw["title"] == "Sunrise Residency"
    assert d_alw["locality"] == "Alwarpet"
    assert d_alw["pincode"] == "600018"

    # 2. Another verified neighborhood in 600018 (R.A. Puram) also succeeds & stores its own locality
    assert c.get(f"/owner/places/{ra_place_id}", headers=h).status_code == 200
    r_ra = c.post(
        "/owner/listings",
        json={**base_listing, "title": "RA Puram Homes", "locality": "R.A. Puram", "google_place_id": ra_place_id},
        headers=h,
    )
    assert r_ra.status_code == 201, r_ra.text
    assert r_ra.json()["locality"] == "R.A. Puram"

    # 3. Conflicting locality belonging exclusively to Master PIN 600040 is STILL refused on 600018 even with google_place_id
    r_conflict = c.post("/owner/listings", json={**base_listing, "locality": "Anna Nagar"}, headers=h)
    assert r_conflict.status_code == 422

    # 4. Wrong PIN (600040) paired with Alwarpet + Ayatiworks place_id is refused
    r_wrong_pin = c.post("/owner/listings", json={**base_listing, "pincode": "600040"}, headers=h)
    assert r_wrong_pin.status_code == 422

    # 5. Manual unverified unknown locality without verified place_id on Master PIN 600018 is STILL refused
    r_manual_bad = c.post(
        "/owner/listings",
        json={**base_listing, "locality": f"RandomUnverified-{uuid.uuid4().hex[:5]}", "google_place_id": None},
        headers=h,
    )
    assert r_manual_bad.status_code == 422

    # 6. Cross-state and cross-city mismatches on 600018 are refused
    r_cross_state = c.post("/owner/listings", json={**base_listing, "state": "Karnataka", "state_code": "KA"}, headers=h)
    assert r_cross_state.status_code == 422
    r_cross_city = c.post("/owner/listings", json={**base_listing, "city": "Coimbatore"}, headers=h)
    assert r_cross_city.status_code == 422

    # 7. Title updates cleanly on PATCH and Master catalog rows remain completely untouched
    r_patch = c.patch(f"/owner/listings/{d_alw['listing_id']}", json={"title": "Sunrise Residency Block B"}, headers=h)
    assert r_patch.status_code == 200, r_patch.text
    assert r_patch.json()["title"] == "Sunrise Residency Block B"
    assert session.query(AgentLocationGroup).filter(AgentLocationGroup.pincode == "600018").one().primary_name == "Teynampet"


def test_place_details_without_locality_or_postal_code_does_not_crash_or_invent(client, monkeypatch):
    c, _ = client
    h = _owner(c, "+919840910003")
    sparse_id = "ChIJ_Sparse_Place"
    _install_google_mock(
        monkeypatch,
        responses=[
            (
                200,
                {
                    "id": sparse_id,
                    "displayName": {"text": "Unnamed Road Landmark"},
                    "formattedAddress": "ECR Road, Tamil Nadu, India",
                    "location": {"latitude": 12.85, "longitude": 80.24},
                    "addressComponents": [
                        {"longText": "Tamil Nadu", "shortText": "TN", "types": ["administrative_area_level_1", "political"]},
                    ],
                },
            )
        ],
    )
    r = c.get(f"/owner/places/{sparse_id}", headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["locality"] is None
    assert body["postal_code"] is None
    assert body["state"] == "Tamil Nadu"
    assert body["establishment_name"] == "Unnamed Road Landmark"


def test_db_district_suggest_excludes_e2e_and_seed_test_rows(client):
    c, session = client
    h = _owner(c, "+919840910004")
    tn_id = session.execute(text("SELECT id FROM states WHERE code = 'TN'")).scalar()
    if tn_id:
        for bad_name in ("E2E District", "Seed Central"):
            session.execute(
                text("INSERT INTO cities (state_id, name) VALUES (:sid, :n)"),
                {"sid": tn_id, "n": bad_name},
            )
            cid = session.execute(text("SELECT LAST_INSERT_ID()")).scalar()
            session.execute(
                text("INSERT INTO districts (city_id, name) VALUES (:cid, :n)"),
                {"cid": cid, "n": bad_name},
            )
        session.flush()
        r = c.get("/locations/districts", params={"state_id": tn_id, "q": "e"}, headers=h)
        assert r.status_code == 200
        names = [item["name"] for item in r.json()["items"]]
        assert "E2E District" not in names
        assert "Seed Central" not in names


def test_verified_place_cache_hit_miss_ttl_and_cross_worker_resilience(client, monkeypatch):
    from app.config import settings
    from app.services import google_places as svc

    svc.clear_verified_place_cache()
    c, session = client
    h = _owner(c, "+919840910005")

    _seed_master_pin(session, "600018", "Teynampet", "Central Chennai", ["Teynampet", "Chamiers Road"])
    _seed_master_pin(session, "600040", "Anna Nagar", "North Chennai", ["Anna Nagar"])

    calls = _install_google_mock(
        monkeypatch,
        responses=[
            (200, AYATIWORKS_DETAILS_FIXTURE),  # Worker 1 GET /owner/places/{pid}
            (200, AYATIWORKS_DETAILS_FIXTURE),  # Worker 2 POST /owner/listings after cache clear
            (200, AYATIWORKS_DETAILS_FIXTURE),  # After TTL expiry re-fetch
            (404, {"error": {"code": 404, "status": "NOT_FOUND", "message": f"Unknown id key={SECRET_KEY}"}}),
        ],
    )

    # Anchor Master 600018 in postcodes cleanly
    base = {
        "title": "Sunrise Residency",
        "transaction_type": "RENT",
        "property_type": "APARTMENT",
        "price_rupees": 38000,
        "price_period": "MONTHLY",
        "state": "Tamil Nadu",
        "state_code": "TN",
        "district": "Chennai",
        "city": "Chennai",
        "locality": "Alwarpet",
        "pincode": "600018",
        "latitude": 13.032887,
        "longitude": 80.2508512,
        "google_place_id": AYATIWORKS_PLACE_ID,
        "area_value": 1200,
        "area_unit": "sqft",
        "bedrooms": 2,
        "bathrooms": 2,
        "contact_phone": "+919840910005",
    }
    assert c.post("/owner/listings", json={**base, "locality": "Teynampet", "google_place_id": None}, headers=h).status_code == 201

    # 1. Cache HIT path (Worker 1 resolves Place Details, then reuses cached verification with 0 extra HTTP calls)
    assert c.get(f"/owner/places/{AYATIWORKS_PLACE_ID}", headers=h).status_code == 200
    assert len(calls) == 1
    r_hit = c.post("/owner/listings", json=base, headers=h)
    assert r_hit.status_code == 201, r_hit.text
    assert len(calls) == 1  # served strictly from cache hit

    # 2. Cross-worker / process restart simulation (Worker 2 has empty cache -> misses and re-fetches Google Place Details)
    svc.clear_verified_place_cache()
    r_worker2 = c.post("/owner/listings", json={**base, "title": "Worker 2 Listing"}, headers=h)
    assert r_worker2.status_code == 201, r_worker2.text
    assert len(calls) == 2
    assert f"places/{AYATIWORKS_PLACE_ID}" in calls[1]["url"]
    assert r_worker2.json()["locality"] == "Alwarpet"
    assert r_worker2.json()["pincode"] == "600018"

    # Subsequent lookup on Worker 2 hits cache cleanly (0 extra HTTP calls)
    lid2 = r_worker2.json()["listing_id"]
    assert c.patch(f"/owner/listings/{lid2}", json={"locality": "Alwarpet", "pincode": "600018"}, headers=h).status_code == 200
    assert len(calls) == 2

    # 3. TTL expiry triggers clean server-side refresh from Google
    with svc._VERIFIED_PLACE_LOCK:
        _, snap = svc._VERIFIED_PLACES[AYATIWORKS_PLACE_ID]
        svc._VERIFIED_PLACES[AYATIWORKS_PLACE_ID] = (0.0, snap)
    assert svc.lookup_verified_place(AYATIWORKS_PLACE_ID)["postal_code"] == "600018"
    assert len(calls) == 3

    # 4. Malformed Place ID never hits Google and fails closed (422)
    r_bad_fmt = c.post("/owner/listings", json={**base, "google_place_id": "bad place id!"}, headers=h)
    assert r_bad_fmt.status_code == 422
    assert len(calls) == 3

    # 5. Spoofed / nonexistent Place ID rejected by Google fails closed (422) and NEVER leaks API key
    r_not_found = c.post("/owner/listings", json={**base, "google_place_id": "ChIJ_Fake_NotFound"}, headers=h)
    assert r_not_found.status_code == 422
    assert SECRET_KEY not in r_not_found.text
    assert len(calls) == 4

    # 6. Untrusted frontend claims rejected even with valid Worker-2 verified Place ID (cache hit or miss):
    assert c.post("/owner/listings", json={**base, "pincode": "600040"}, headers=h).status_code == 422
    assert c.post("/owner/listings", json={**base, "state": "Karnataka", "state_code": "KA"}, headers=h).status_code == 422
    assert c.post("/owner/listings", json={**base, "city": "Madurai"}, headers=h).status_code == 422
    assert c.post("/owner/listings", json={**base, "locality": "Anna Nagar"}, headers=h).status_code == 422
    assert c.post("/owner/listings", json={**base, "locality": "SpoofedArea"}, headers=h).status_code == 422

    # 7. Unconfigured server API key on cache miss fails closed cleanly without calling Google
    svc.clear_verified_place_cache()
    monkeypatch.setattr(settings, "GOOGLE_MAPS_SERVER_API_KEY", "")
    r_no_key = c.post("/owner/listings", json=base, headers=h)
    assert r_no_key.status_code == 422
    assert len(calls) == 4
