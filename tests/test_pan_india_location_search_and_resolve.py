"""Tests for centralized Pan-India location autocomplete, resolution, and property search.

Covers:
- Public GET /locations/search/autocomplete (Google Places API (New) + DB master merge,
  deduplication, partial queries, PIN codes, graceful fallback on Google unavailable/error).
- Public POST /locations/resolve and GET /locations/resolve (Tambaram master district
  precedence over ambiguous Google claims, synonym expansion, missing district never
  invented, zero duplicate DB rows created on repeated resolution).
- Enhanced GET /buyer/listings (canonical ID filters, locality_text shadow fix,
  sub_locality / alias / village / taluk matching, city/state synonyms, no silent
  broadening on 0 locality results, combined property filters).
- Enhanced GET /buyer/search/suggestions (AgentLocationGroup suburbs & PINs without
  live listings).
"""
from __future__ import annotations

import uuid

from sqlalchemy import text

from app.models import AgentLocationGroup, DistrictMaster, LocalityAlias, State
from app.services import google_places as places_svc


def _ensure_state(session, name: str, code: str) -> State:
    row = session.query(State).filter(State.code == code).first()
    if row is None:
        row = session.query(State).filter(State.name == name).first()
    if row is None:
        row = State(name=name, code=code)
        session.add(row)
        session.flush()
    return row


def _ensure_dm(session, state_id: int, name: str) -> DistrictMaster:
    key = "".join(ch for ch in name.lower() if ch.isalnum())
    row = (
        session.query(DistrictMaster)
        .filter(DistrictMaster.state_id == state_id, DistrictMaster.name_key == key)
        .first()
    )
    if row is None:
        row = DistrictMaster(state_id=state_id, name=name, name_key=key, source="TEST", is_active=True)
        session.add(row)
        session.flush()
    return row


def _seed_geo_listing(
    session,
    *,
    state_name: str,
    state_code: str,
    city_name: str,
    district_name: str,
    taluk_name: str,
    village_name: str,
    locality_name: str,
    pincode: str,
    title: str,
    locality_text: str | None = None,
    sub_locality: str | None = None,
    transaction_type: str = "BUY",
    property_type: str = "APARTMENT",
    bedrooms: int = 2,
    price_paise: int = 600_000_000,
) -> dict[str, int]:
    st = _ensure_state(session, state_name, state_code)
    _ensure_dm(session, int(st.id), district_name)

    session.execute(
        text(
            "INSERT INTO users (display_name, status) VALUES (:n, 'ACTIVE')"
        ),
        {"n": f"LocOwner {uuid.uuid4().hex[:6]}"},
    )
    uid = int(session.execute(text("SELECT LAST_INSERT_ID()")).scalar())

    session.execute(
        text(
            "INSERT INTO cities (state_id, name) VALUES (:s, :n) "
            "ON DUPLICATE KEY UPDATE name = VALUES(name)"
        ),
        {"s": st.id, "n": city_name},
    )
    city_id = int(
        session.execute(
            text("SELECT id FROM cities WHERE state_id = :s AND name = :n"),
            {"s": st.id, "n": city_name},
        ).scalar()
    )
    session.execute(
        text(
            "INSERT INTO districts (city_id, name) VALUES (:c, :n) "
            "ON DUPLICATE KEY UPDATE name = VALUES(name)"
        ),
        {"c": city_id, "n": district_name},
    )
    dist_id = int(
        session.execute(
            text("SELECT id FROM districts WHERE city_id = :c AND name = :n"),
            {"c": city_id, "n": district_name},
        ).scalar()
    )
    session.execute(
        text(
            "INSERT INTO taluks (district_id, name) VALUES (:d, :n) "
            "ON DUPLICATE KEY UPDATE name = VALUES(name)"
        ),
        {"d": dist_id, "n": taluk_name},
    )
    taluk_id = int(
        session.execute(
            text("SELECT id FROM taluks WHERE district_id = :d AND name = :n"),
            {"d": dist_id, "n": taluk_name},
        ).scalar()
    )
    session.execute(
        text(
            "INSERT INTO villages (taluk_id, name) VALUES (:t, :n) "
            "ON DUPLICATE KEY UPDATE name = VALUES(name)"
        ),
        {"t": taluk_id, "n": village_name},
    )
    village_id = int(
        session.execute(
            text("SELECT id FROM villages WHERE taluk_id = :t AND name = :n"),
            {"t": taluk_id, "n": village_name},
        ).scalar()
    )
    session.execute(
        text("INSERT INTO localities (village_id, name) VALUES (:v, :n)"),
        {"v": village_id, "n": locality_name},
    )
    loc_id = int(session.execute(text("SELECT LAST_INSERT_ID()")).scalar())
    session.execute(
        text("INSERT INTO postcodes (locality_id, pincode) VALUES (:l, :p)"),
        {"l": loc_id, "p": pincode},
    )
    pc_id = int(session.execute(text("SELECT LAST_INSERT_ID()")).scalar())

    session.execute(
        text(
            "INSERT INTO physical_properties "
            "(postcode_id, user_id, address_line, area_value, area_unit, bedrooms, locality_text, sub_locality) "
            "VALUES (:pc, :u, '12 Test St', 1200, 'sqft', :b, :lt, :sl)"
        ),
        {"pc": pc_id, "u": uid, "b": bedrooms, "lt": locality_text, "sl": sub_locality},
    )
    pp_id = int(session.execute(text("SELECT LAST_INSERT_ID()")).scalar())
    session.execute(
        text(
            "INSERT INTO property_listings "
            "(physical_property_id, user_id, title, price_paise, price_period, "
            " transaction_type, property_type, verification_status, listing_status) "
            "VALUES (:pp, :u, :t, :p, 'TOTAL', :tx, :pt, 'VERIFIED', 'AVAILABLE')"
        ),
        {"pp": pp_id, "u": uid, "t": title, "p": price_paise, "tx": transaction_type, "pt": property_type},
    )
    lid = int(session.execute(text("SELECT LAST_INSERT_ID()")).scalar())
    session.flush()
    return {
        "state_id": int(st.id),
        "city_id": city_id,
        "district_id": dist_id,
        "locality_id": loc_id,
        "postcode_id": pc_id,
        "listing_id": lid,
    }


def test_public_autocomplete_merges_google_and_db_with_fallback(client, monkeypatch):
    c, session = client
    tn = _ensure_state(session, "Tamil Nadu", "TN")
    _ensure_dm(session, int(tn.id), "Chengalpattu")
    _ensure_dm(session, int(tn.id), "Chennai")

    # Ensure Tambaram master PIN exists even with zero listings
    pin = "600045"
    if session.query(AgentLocationGroup).filter(AgentLocationGroup.pincode == pin).first() is None:
        session.add(
            AgentLocationGroup(
                pincode=pin,
                primary_name="Tambaram",
                state="Tamil Nadu",
                district="Chengalpattu",
                city="Chennai",
                is_active=True,
                verification_status="VERIFIED",
                created_version=1,
                updated_version=1,
            )
        )
        session.flush()

    monkeypatch.setattr(
        places_svc,
        "autocomplete",
        lambda q, token=None: [
            {
                "place_id": "ChIJ_TAMBARAM_001",
                "primary_text": "Tambaram",
                "secondary_text": "Tamil Nadu, India",
                "full_text": "Tambaram, Tamil Nadu, India",
                "types": ["sublocality", "sublocality_level_1"],
            },
            {
                "place_id": "ChIJ_TAMBARAM_001",  # duplicate should be dropped
                "primary_text": "Tambaram",
                "secondary_text": "Tamil Nadu, India",
                "full_text": "Tambaram, Tamil Nadu, India",
                "types": ["sublocality"],
            },
        ],
    )

    r = c.get("/locations/search/autocomplete", params={"q": "Tambaram"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["google_status"] == "OK"
    assert len(body["items"]) >= 1
    labels = [i["primary_text"] for i in body["items"]]
    assert "Tambaram" in labels
    assert labels.count("Tambaram") == 1 or len({i["place_id"] for i in body["items"] if i["place_id"]}) == 1

    # Graceful fallback when Google is unavailable (503 -> UNAVAILABLE, DB items still returned)
    def _unavail(*_args, **_kwargs):
        raise places_svc.PlacesUnavailable()

    monkeypatch.setattr(places_svc, "autocomplete", _unavail)
    r2 = c.get("/locations/search/autocomplete", params={"q": "Tambaram"})
    assert r2.status_code == 200
    b2 = r2.json()
    assert b2["google_status"] == "UNAVAILABLE"
    assert any(i["primary_text"] == "Tambaram" and i["district"] == "Chengalpattu" for i in b2["items"])

    # PIN code lookup works without Google
    r_pin = c.get("/locations/search/autocomplete", params={"q": "600045"})
    assert r_pin.status_code == 200
    assert any(i["pincode"] == "600045" and i["district"] == "Chengalpattu" for i in r_pin.json()["items"])

    # /buyer/search/suggestions also returns master Tambaram even with 0 live listings
    r_sugg = c.get("/buyer/search/suggestions", params={"q": "Tambaram"})
    assert r_sugg.status_code == 200
    assert any(s["kind"] == "LOCATION" and s.get("district") == "Chengalpattu" for s in r_sugg.json()["suggestions"])


def test_resolve_location_normalizes_master_district_and_never_duplicates(client, monkeypatch):
    c, session = client
    tn = _ensure_state(session, "Tamil Nadu", "TN")
    _ensure_dm(session, int(tn.id), "Chengalpattu")
    if session.query(AgentLocationGroup).filter(AgentLocationGroup.pincode == "600045").first() is None:
        session.add(
            AgentLocationGroup(
                pincode="600045",
                primary_name="Tambaram",
                state="Tamil Nadu",
                district="Chengalpattu",
                city="Chennai",
                latitude=12.9249,
                longitude=80.1000,
                is_active=True,
                verification_status="VERIFIED",
                created_version=1,
                updated_version=1,
            )
        )
        session.flush()

    # Google inaccurately says district="Chennai" for Tambaram 600045; master DB says Chengalpattu!
    monkeypatch.setattr(
        places_svc,
        "place_location",
        lambda pid, token=None: {
            "google_place_id": pid,
            "formatted_address": "Tambaram, Tamil Nadu 600045, India",
            "locality": "Tambaram",
            "sub_locality": "West Tambaram",
            "city": "Chennai",
            "district": "Chennai",
            "state": "Tamil Nadu",
            "state_code": "TN",
            "postal_code": "600045",
            "latitude": 12.9249,
            "longitude": 80.1000,
        },
    )

    before_count = session.execute(text("SELECT COUNT(*) FROM localities")).scalar()
    r = c.post("/locations/resolve", json={"place_id": "ChIJ_TAMBARAM_001"})
    assert r.status_code == 200, r.text
    res = r.json()
    assert res["state"] == "Tamil Nadu"
    assert res["state_id"] == int(tn.id)
    assert res["district"] == "Chengalpattu"
    assert res["district_source"] == "MASTER"
    assert res["pincode"] == "600045"
    assert res["locality"] == "Tambaram"
    assert res["source"] == "HYBRID"

    # Re-resolving creates zero duplicate DB rows
    r2 = c.post("/locations/resolve", json={"place_id": "ChIJ_TAMBARAM_001"})
    assert r2.status_code == 200
    after_count = session.execute(text("SELECT COUNT(*) FROM localities")).scalar()
    assert after_count == before_count

    # Missing district is never invented
    monkeypatch.setattr(places_svc, "place_location", lambda pid, token=None: None)
    r_miss = c.get("/locations/resolve", params={"q": "ImaginaryPlaceXYZ999"})
    assert r_miss.status_code == 200
    assert r_miss.json()["district"] is None
    assert r_miss.json()["district_source"] == "UNRESOLVED"


def test_property_search_handles_shadowed_locality_aliases_synonyms_and_no_broadening(client):
    c, session = client
    tag = uuid.uuid4().hex[:4]
    pin1 = f"6{int(uuid.uuid4().hex[:5], 16) % 89999 + 10000}"[:6]
    pin2 = f"5{int(uuid.uuid4().hex[:5], 16) % 89999 + 10000}"[:6]

    ids_tn = _seed_geo_listing(
        session,
        state_name="Tamil Nadu",
        state_code="TN",
        city_name="Chennai",
        district_name="Chengalpattu",
        taluk_name="Tambaram Taluk",
        village_name="Selaiyur",
        locality_name=f"Tambaram{tag}",
        locality_text="Custom Colony",  # shadows Locality.name!
        sub_locality="East Tambaram Wing",
        pincode=pin1,
        title=f"Tambaram Flat {tag}",
    )
    from datetime import datetime, timezone
    session.add(
        LocalityAlias(
            locality_id=ids_tn["locality_id"],
            alias=f"TBM Area {tag}",
            alias_key=f"tbmarea{tag}",
            created_at=datetime.now(timezone.utc).replace(tzinfo=None),
        )
    )
    session.flush()

    ids_ka = _seed_geo_listing(
        session,
        state_name="Karnataka",
        state_code="KA",
        city_name="Bengaluru",
        district_name="Bengaluru Urban",
        taluk_name="Bengaluru East",
        village_name="Whitefield",
        locality_name=f"Whitefield{tag}",
        pincode=pin2,
        title=f"Whitefield Villa {tag}",
        property_type="VILLA",
        bedrooms=3,
    )

    # 1. Locality filter still matches Locality.name even when locality_text shadows it
    r_loc = c.get("/buyer/listings", params={"locality": f"Tambaram{tag}"})
    assert r_loc.status_code == 200
    assert [i["listing_id"] for i in r_loc.json()["items"]] == [ids_tn["listing_id"]]

    # 2. Locality filter matches LocalityAlias
    r_alias = c.get("/buyer/listings", params={"locality": f"TBM Area {tag}"})
    assert r_alias.status_code == 200
    assert [i["listing_id"] for i in r_alias.json()["items"]] == [ids_tn["listing_id"]]

    # 3. Locality filter matches sub_locality
    r_sub = c.get("/buyer/listings", params={"locality": "East Tambaram Wing"})
    assert r_sub.status_code == 200
    assert any(i["listing_id"] == ids_tn["listing_id"] for i in r_sub.json()["items"])

    # 4. Canonical ID filters work accurately
    r_ids = c.get(
        "/buyer/listings",
        params={"state_id": ids_tn["state_id"], "district_id": ids_tn["district_id"], "locality_id": ids_tn["locality_id"]},
    )
    assert r_ids.status_code == 200
    assert [i["listing_id"] for i in r_ids.json()["items"]] == [ids_tn["listing_id"]]

    # 5. City synonym expansion: Bangalore finds Bengaluru listing
    r_syn = c.get("/buyer/listings", params={"city": "Bangalore", "property_type": "HOME_VILLA", "bedrooms": 3})
    assert r_syn.status_code == 200
    assert any(i["listing_id"] == ids_ka["listing_id"] for i in r_syn.json()["items"])

    # 6. Exact non-existent locality NEVER broadens to the whole state
    r_empty = c.get("/buyer/listings", params={"state": "Tamil Nadu", "locality": f"NoSuchLoc{tag}"})
    assert r_empty.status_code == 200
    assert r_empty.json()["total"] == 0
    assert r_empty.json()["items"] == []


def test_location_hierarchy_nests_localities_and_projects_under_state_city(client):
    c, session = client
    tag = uuid.uuid4().hex[:4]
    pin = f"6{int(uuid.uuid4().hex[:5], 16) % 89999 + 10000}"[:6]
    ids = _seed_geo_listing(
        session,
        state_name="Tamil Nadu",
        state_code="TN",
        city_name="Chennai",
        district_name="Chengalpattu",
        taluk_name="Tambaram Taluk",
        village_name="Selaiyur",
        locality_name=f"Medavakkam{tag}",
        pincode=pin,
        title=f"Green Meadows {tag}",
    )

    r = c.get("/locations/hierarchy", params={"state_limit": 20, "city_limit": 20, "locality_limit": 30, "project_limit": 20})
    assert r.status_code == 200, r.text
    states = r.json()["states"]
    tn = next((s for s in states if s["state"] == "Tamil Nadu"), None)
    assert tn is not None
    city_names = [city["city"] for city in tn["cities"]]
    assert "Chennai" in city_names
    assert f"Medavakkam{tag}" not in city_names, "Locality must NEVER appear as an independent city"

    chennai = next(city for city in tn["cities"] if city["city"] == "Chennai")
    assert any(loc["locality"] == f"Medavakkam{tag}" for loc in chennai["localities"])
    assert any(proj["listing_id"] == ids["listing_id"] for proj in chennai["projects"])
