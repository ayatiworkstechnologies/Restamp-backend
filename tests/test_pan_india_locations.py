"""Phase A: Pan-India property location & buyer discovery regression tests."""
from __future__ import annotations

import uuid

from sqlalchemy import text

from app.models import City, Postcode, State
from app.models.location_master import AgentLocationGroup, LocationMasterRecord
from app.services.google_places import parse_indian_address_components
from tests.conftest import admin_verify, auth_header, grant_test_posting_plan, register_phone


def _owner(client, phone: str) -> tuple[str, int]:
    out = register_phone(client, phone)
    token = out["access_token"]
    r = client.post("/users/me/role", json={"role": "OWNER"}, headers=auth_header(token))
    assert r.status_code == 200, r.text
    grant_test_posting_plan(client, auth_header(token))
    return token, int(out["user_id"])


def _post_india_listing(
    client,
    token: str,
    *,
    title: str,
    state: str | None = None,
    state_code: str | None = None,
    district: str | None = None,
    city: str,
    locality: str,
    sub_locality: str | None = None,
    pincode: str,
    lat: float = 11.0168,
    lng: float = 76.9558,
):
    payload = {
        "title": title,
        "transaction_type": "BUY",
        "property_type": "APARTMENT",
        "price_rupees": 7500000,
        "price_period": "TOTAL",
        "state": state,
        "state_code": state_code,
        "district": district,
        "city": city,
        "locality": locality,
        "sub_locality": sub_locality,
        "pincode": pincode,
        "address_line": f"Plot 1, {locality}",
        "bedrooms": 3,
        "bathrooms": 2,
        "area_value": 1450,
        "area_unit": "sqft",
        "latitude": lat,
        "longitude": lng,
    }
    return client.post("/owner/listings", json=payload, headers=auth_header(token))


def test_states_seeded_and_public_endpoint(client):
    c, session = client
    total_states = session.query(State).count()
    assert total_states == 36
    r = c.get("/locations/states")
    assert r.status_code == 200, r.text
    items = r.json()["items"]
    assert len(items) == 36
    names = [item["name"] for item in items]
    assert names == sorted(names)
    by_name = {item["name"]: item["code"] for item in items}
    assert by_name["Tamil Nadu"] == "TN"
    assert by_name["Karnataka"] == "KA"
    assert by_name["Maharashtra"] == "MH"
    assert by_name["Delhi"] == "DL"
    assert by_name["Puducherry"] == "PY"
    assert by_name["Jammu and Kashmir"] == "JK"


def test_pincode_validation_pan_india_valid_and_invalid(client):
    c, _ = client
    token, _ = _owner(c, "+919876511001")
    for idx, (pin, city, state) in enumerate([
        ("110001", "New Delhi", "Delhi"),
        ("400001", "Mumbai", "Maharashtra"),
        ("560038", "Bengaluru", "Karnataka"),
        ("600119", "Chennai", "Tamil Nadu"),
        ("641001", "Coimbatore", "Tamil Nadu"),
        ("700001", "Kolkata", "West Bengal"),
    ]):
        r = _post_india_listing(
            c,
            token,
            title=f"ValidPIN-{idx}-{uuid.uuid4().hex[:5]}",
            state=state,
            district=city,
            city=city,
            locality=f"Area {idx}",
            pincode=pin,
        )
        assert r.status_code == 201, (pin, r.text)
        assert r.json()["pincode"] == pin

    for bad_pin in ("000001", "012345", "12345", "1234567", "abcdef", "", "   "):
        r = _post_india_listing(
            c,
            token,
            title=f"BadPIN-{bad_pin}",
            state="Karnataka",
            district="Bengaluru Urban",
            city="Bengaluru",
            locality="Indiranagar",
            pincode=bad_pin,
        )
        assert r.status_code == 422, (bad_pin, r.status_code, r.text)


def test_create_tamil_nadu_non_chennai_and_other_state_listings(client):
    c, session = client
    token, _ = _owner(c, "+919876511002")

    r_tn = _post_india_listing(
        c,
        token,
        title="Coimbatore Villa",
        state="Tamil Nadu",
        state_code="TN",
        district="Coimbatore",
        city="Coimbatore",
        locality="RS Puram",
        sub_locality="DB Road",
        pincode="641002",
        lat=11.0085,
        lng=76.9499,
    )
    assert r_tn.status_code == 201, r_tn.text
    d_tn = r_tn.json()
    assert d_tn["state"] == "Tamil Nadu"
    assert d_tn["state_code"] == "TN"
    assert d_tn["district"] == "Coimbatore"
    assert d_tn["city"] == "Coimbatore"
    assert d_tn["locality"] == "RS Puram"
    assert d_tn["sub_locality"] == "DB Road"
    assert d_tn["pincode"] == "641002"

    r_ka = _post_india_listing(
        c,
        token,
        title="Bengaluru Loft",
        state="Karnataka",
        state_code="KA",
        district="Bengaluru Urban",
        city="Bengaluru",
        locality="Indiranagar",
        sub_locality="100 Feet Road",
        pincode="560038",
        lat=12.9784,
        lng=77.6408,
    )
    assert r_ka.status_code == 201, r_ka.text
    d_ka = r_ka.json()
    assert d_ka["state"] == "Karnataka"
    assert d_ka["state_code"] == "KA"
    assert d_ka["district"] == "Bengaluru Urban"
    assert d_ka["city"] == "Bengaluru"
    assert d_ka["locality"] == "Indiranagar"
    assert d_ka["pincode"] == "560038"

    # Reject unknown state or mismatched state/state_code.
    r_bad_state = _post_india_listing(
        c,
        token,
        title="Bad State",
        state="Atlantis",
        district="X",
        city="X",
        locality="Y",
        pincode="560038",
    )
    assert r_bad_state.status_code == 422

    r_mismatch = _post_india_listing(
        c,
        token,
        title="State Code Mismatch",
        state="Karnataka",
        state_code="TN",
        district="Bengaluru Urban",
        city="Bengaluru",
        locality="Indiranagar",
        pincode="560038",
    )
    assert r_mismatch.status_code == 422

    row = session.execute(
        text(
            "SELECT s.code, c.name FROM property_listings l "
            "JOIN physical_properties pp ON pp.id = l.physical_property_id "
            "JOIN postcodes pc ON pc.id = pp.postcode_id "
            "JOIN localities loc ON loc.id = pc.locality_id "
            "JOIN villages v ON v.id = loc.village_id "
            "JOIN taluks t ON t.id = v.taluk_id "
            "JOIN districts d ON d.id = t.district_id "
            "JOIN cities c ON c.id = d.city_id "
            "JOIN states s ON s.id = c.state_id "
            "WHERE l.id = :lid"
        ),
        {"lid": d_ka["listing_id"]},
    ).fetchone()
    assert tuple(row) == ("KA", "Bengaluru")


def test_duplicate_city_names_across_different_states_stay_distinct(client):
    c, session = client
    token, _ = _owner(c, "+919876511003")
    tok = uuid.uuid4().hex[:6]

    r_mh = _post_india_listing(
        c,
        token,
        title=f"Aurangabad MH {tok}",
        state="Maharashtra",
        state_code="MH",
        district="Aurangabad",
        city="Aurangabad",
        locality="CIDCO",
        pincode="431003",
        lat=19.8762,
        lng=75.3433,
    )
    assert r_mh.status_code == 201, r_mh.text

    r_br = _post_india_listing(
        c,
        token,
        title=f"Aurangabad BR {tok}",
        state="Bihar",
        state_code="BR",
        district="Aurangabad",
        city="Aurangabad",
        locality="Maharajganj Road",
        pincode="824101",
        lat=24.7520,
        lng=84.3742,
    )
    assert r_br.status_code == 201, r_br.text

    cities = session.query(City).filter(City.name == "Aurangabad").all()
    state_ids = {city.state_id for city in cities}
    assert len(state_ids) >= 2

    admin_verify(c, r_mh.json()["listing_id"])
    admin_verify(c, r_br.json()["listing_id"])

    q_mh = c.get("/buyer/listings", params={"q": tok, "state": "Maharashtra", "city": "Aurangabad"})
    assert q_mh.status_code == 200
    assert [i["title"] for i in q_mh.json()["items"]] == [f"Aurangabad MH {tok}"]

    q_br = c.get("/buyer/listings", params={"q": tok, "state": "Bihar", "city": "Aurangabad"})
    assert q_br.status_code == 200
    assert [i["title"] for i in q_br.json()["items"]] == [f"Aurangabad BR {tok}"]


def test_same_non_master_pincode_supports_multiple_locality_texts(client):
    c, session = client
    token, _ = _owner(c, "+919876511004")
    tok = uuid.uuid4().hex[:6]
    shared_pin = "625020"

    r1 = _post_india_listing(
        c,
        token,
        title=f"Madurai One {tok}",
        state="Tamil Nadu",
        district="Madurai",
        city="Madurai",
        locality="Anna Nagar Madurai",
        pincode=shared_pin,
    )
    r2 = _post_india_listing(
        c,
        token,
        title=f"Madurai Two {tok}",
        state="Tamil Nadu",
        district="Madurai",
        city="Madurai",
        locality="KK Nagar Madurai",
        pincode=shared_pin,
    )
    r3 = _post_india_listing(
        c,
        token,
        title=f"Madurai Three {tok}",
        state="Tamil Nadu",
        district="Madurai",
        city="Madurai",
        locality="Gomathipuram",
        pincode=shared_pin,
    )
    assert r1.status_code == 201 and r2.status_code == 201 and r3.status_code == 201

    assert r1.json()["locality"] == "Anna Nagar Madurai"
    assert r2.json()["locality"] == "KK Nagar Madurai"
    assert r3.json()["locality"] == "Gomathipuram"

    pc_count = session.query(Postcode).filter(Postcode.pincode == shared_pin).count()
    assert pc_count == 1

    # Stored physical_properties.locality_text preserves secondary localities.
    lt2 = session.execute(
        text(
            "SELECT pp.locality_text FROM property_listings l "
            "JOIN physical_properties pp ON pp.id = l.physical_property_id "
            "WHERE l.id = :lid"
        ),
        {"lid": r2.json()["listing_id"]},
    ).scalar()
    assert lt2 == "KK Nagar Madurai"


def test_shared_master_pincode_stores_locality_text_and_keeps_master_strictness(client):
    c, session = client
    token, _ = _owner(c, "+919876511005")

    # Seed or reuse Chennai shared PIN 600053 / or create test master PIN if missing in DB.
    has_600053 = (
        session.query(AgentLocationGroup).filter(AgentLocationGroup.pincode == "600053").first()
        is not None
    )
    pin = "600053" if has_600053 else "600099"
    if has_600053:
        records = [
            r[0]
            for r in session.execute(
                text(
                    "SELECT display_name FROM location_master_records "
                    "WHERE pincode = :p AND is_active = 1 ORDER BY id"
                ),
                {"p": pin},
            ).fetchall()
        ]
        first_loc = records[0]
        second_loc = next((n for n in records if n.lower() != first_loc.lower()), records[-1])
    else:
        from app.models.location_master import LocationMasterState

        state_row = session.query(LocationMasterState).filter(LocationMasterState.id == 1).first()
        if state_row is None:
            session.add(LocationMasterState(id=1, committed_version=1, published_version=1))
        else:
            state_row.committed_version = max(int(state_row.committed_version or 0), 1)
            state_row.published_version = max(int(state_row.published_version or 0), 1)
        if session.query(AgentLocationGroup).filter(AgentLocationGroup.pincode == pin).first() is None:
            session.add(AgentLocationGroup(
                pincode=pin,
                postcode_id=None,
                primary_name="Ambattur",
                zone="North Chennai",
                needs_review=False,
                is_active=True,
                created_version=1,
                updated_version=1,
            ))
        next_rec = (session.execute(text("SELECT COALESCE(MAX(record_no), 0) + 1 FROM location_master_records")).scalar() or 1)
        for offset, name in enumerate(("Ambattur", "Athipet", "Pudur")):
            session.add(LocationMasterRecord(
                record_no=int(next_rec) + offset,
                raw_name=name,
                display_name=name,
                pincode=pin,
                zone="North Chennai",
                source="SEED",
                version=1,
                is_active=True,
            ))
        session.flush()
        first_loc, second_loc = "Ambattur", "Athipet"

    r_amb = _post_india_listing(
        c, token, title=f"{first_loc} Property", state="Tamil Nadu", district="Chennai", city="Chennai",
        locality=first_loc, pincode=pin, lat=13.1143, lng=80.1548,
    )
    assert r_amb.status_code == 201, r_amb.text

    r_ath = _post_india_listing(
        c, token, title=f"{second_loc} Property", state="Tamil Nadu", district="Chennai", city="Chennai",
        locality=second_loc, pincode=pin, lat=13.1000, lng=80.1450,
    )
    assert r_ath.status_code == 201, r_ath.text
    assert r_ath.json()["locality"] == second_loc

    # Unrelated locality on a Dealer Master PIN is still refused with 422.
    r_bad = _post_india_listing(
        c, token, title="Unrelated Master Locality", state="Tamil Nadu", district="Chennai", city="Chennai",
        locality=f"InvalidArea-{uuid.uuid4().hex[:5]}", pincode=pin,
    )
    assert r_bad.status_code == 422


def test_update_preserves_state_city_district_locality_pincode(client):
    c, _ = client
    token, _ = _owner(c, "+919876511006")
    created = _post_india_listing(
        c,
        token,
        title="Editable Coimbatore Home",
        state="Tamil Nadu",
        state_code="TN",
        district="Coimbatore",
        city="Coimbatore",
        locality="Saibaba Colony",
        sub_locality="NSR Road",
        pincode="641011",
    )
    assert created.status_code == 201, created.text
    lid = created.json()["listing_id"]

    patched = c.patch(
        f"/owner/listings/{lid}",
        json={
            "state": "Karnataka",
            "state_code": "KA",
            "district": "Mysuru",
            "city": "Mysuru",
            "locality": "Vijayanagar",
            "sub_locality": "2nd Stage",
            "pincode": "570017",
        },
        headers=auth_header(token),
    )
    assert patched.status_code == 200, patched.text
    d = patched.json()
    assert d["state"] == "Karnataka"
    assert d["state_code"] == "KA"
    assert d["district"] == "Mysuru"
    assert d["city"] == "Mysuru"
    assert d["locality"] == "Vijayanagar"
    assert d["sub_locality"] == "2nd Stage"
    assert d["pincode"] == "570017"

    # Unrelated price update keeps location untouched.
    re_patched = c.patch(
        f"/owner/listings/{lid}",
        json={"price_rupees": 8100000},
        headers=auth_header(token),
    )
    assert re_patched.status_code == 200
    d2 = re_patched.json()
    assert d2["state"] == "Karnataka"
    assert d2["city"] == "Mysuru"
    assert d2["locality"] == "Vijayanagar"
    assert d2["pincode"] == "570017"


def test_google_places_address_components_parsing_and_endpoints(client, monkeypatch):
    c, _ = client
    token, _ = _owner(c, "+919876511007")

    parsed_chennai = parse_indian_address_components([
        {"longText": "Chennai Division", "types": ["administrative_area_level_3", "political"]},
        {"longText": "Anna Nagar", "types": ["sublocality_level_1", "sublocality", "political"]},
        {"longText": "2nd Avenue", "types": ["sublocality_level_2", "sublocality", "political"]},
        {"longText": "Chennai", "types": ["locality", "political"]},
        {"longText": "Chennai", "types": ["administrative_area_level_2", "political"]},
        {"longText": "Tamil Nadu", "shortText": "TN", "types": ["administrative_area_level_1", "political"]},
        {"longText": "600040", "types": ["postal_code"]},
    ])
    assert parsed_chennai == {
        "street_address": None,
        "locality": "Anna Nagar",
        "sub_locality": "2nd Avenue",
        "city": "Chennai",
        "district": "Chennai",
        "state": "Tamil Nadu",
        "state_code": "TN",
        "postal_code": "600040",
    }

    parsed_bengaluru = parse_indian_address_components([
        {"longText": "Indiranagar", "types": ["sublocality_level_1", "sublocality", "political"]},
        {"longText": "100 Feet Road", "types": ["sublocality_level_2", "sublocality", "political"]},
        {"longText": "Bengaluru Urban Division", "types": ["administrative_area_level_3", "political"]},
        {"longText": "Bengaluru", "types": ["locality", "political"]},
        {"longText": "Bengaluru Urban", "types": ["administrative_area_level_2", "political"]},
        {"longText": "Karnataka", "shortText": "KA", "types": ["administrative_area_level_1", "political"]},
        {"longText": "560038", "types": ["postal_code"]},
    ])
    assert parsed_bengaluru["city"] == "Bengaluru"
    assert parsed_bengaluru["district"] == "Bengaluru Urban"
    assert parsed_bengaluru["state"] == "Karnataka"
    assert parsed_bengaluru["state_code"] == "KA"
    assert parsed_bengaluru["locality"] == "Indiranagar"
    assert parsed_bengaluru["sub_locality"] == "100 Feet Road"
    assert parsed_bengaluru["postal_code"] == "560038"

    # Malformed components never crash parser.
    assert parse_indian_address_components(None)["state"] is None
    assert parse_indian_address_components(["bad", {"longText": "", "types": "bad"}])["postal_code"] is None

    from app.services import google_places as places_svc

    monkeypatch.setattr(
        places_svc,
        "place_location",
        lambda place_id, session_token=None: {
            "latitude": 12.9784,
            "longitude": 77.6408,
            "google_place_id": place_id,
            "formatted_address": "100 Feet Rd, Indiranagar, Bengaluru, Karnataka 560038, India",
            **parsed_bengaluru,
        },
    )
    r_det = c.get("/owner/places/ChIJ_indiranagar", headers=auth_header(token))
    assert r_det.status_code == 200, r_det.text
    det = r_det.json()
    assert det["state"] == "Karnataka"
    assert det["state_code"] == "KA"
    assert det["city"] == "Bengaluru"
    assert det["district"] == "Bengaluru Urban"
    assert det["locality"] == "Indiranagar"
    assert det["postal_code"] == "560038"


def test_buyer_discovery_pan_india_filters_and_discovery_options(client):
    c, _ = client
    token, _ = _owner(c, "+919876511008")
    tok = uuid.uuid4().hex[:6]

    cbe = _post_india_listing(
        c, token, title=f"CBE Home {tok}",
        state="Tamil Nadu", state_code="TN", district="Coimbatore",
        city="Coimbatore", locality="RS Puram", sub_locality="Lawley Rd", pincode="641002",
    ).json()["listing_id"]
    blr = _post_india_listing(
        c, token, title=f"BLR Home {tok}",
        state="Karnataka", state_code="KA", district="Bengaluru Urban",
        city="Bengaluru", locality="Indiranagar", pincode="560038",
    ).json()["listing_id"]
    bom = _post_india_listing(
        c, token, title=f"BOM Home {tok}",
        state="Maharashtra", state_code="MH", district="Mumbai Suburban",
        city="Mumbai", locality="Bandra West", pincode="400050",
    ).json()["listing_id"]
    pending_jpr = _post_india_listing(
        c, token, title=f"Pending JPR {tok}",
        state="Rajasthan", state_code="RJ", district="Jaipur",
        city="Jaipur", locality="Malviya Nagar", pincode="302017",
    ).json()["listing_id"]

    admin_verify(c, cbe)
    admin_verify(c, blr)
    admin_verify(c, bom)
    # Deliberately leave pending_jpr unverified.
    assert pending_jpr > 0

    # Guest search with state, district, city, locality, pincode + combined filters.
    r_tn = c.get("/buyer/listings", params={"q": tok, "state": "Tamil Nadu"})
    assert r_tn.status_code == 200
    assert [x["listing_id"] for x in r_tn.json()["items"]] == [cbe]

    r_ka_code = c.get("/buyer/listings", params={"q": tok, "state": "KA"})
    assert [x["listing_id"] for x in r_ka_code.json()["items"]] == [blr]

    r_pin = c.get("/buyer/listings", params={"q": tok, "pincode": "400050"})
    assert [x["listing_id"] for x in r_pin.json()["items"]] == [bom]

    r_combo = c.get("/buyer/listings", params={
        "q": tok,
        "state": "Tamil Nadu",
        "district": "Coimbatore",
        "city": "Coimbatore",
        "locality": "RS Puram",
        "pincode": "641002",
    })
    assert [x["listing_id"] for x in r_combo.json()["items"]] == [cbe]
    card = r_combo.json()["items"][0]
    assert card["state"] == "Tamil Nadu"
    assert card["state_code"] == "TN"
    assert card["district"] == "Coimbatore"
    assert card["sub_locality"] == "Lawley Rd"
    assert "RS Puram" in card["location_label"]

    # Unverified listing never appears in buyer listings or discovery options.
    r_jpr = c.get("/buyer/listings", params={"q": tok, "pincode": "302017"})
    assert r_jpr.json()["items"] == []

    r_opts = c.get("/locations/discovery-options", params={"state": "Karnataka"})
    assert r_opts.status_code == 200
    opts = r_opts.json()
    assert "Karnataka" in opts["states"]
    assert "Bengaluru" in opts["cities"]
    assert "560038" in opts["pincodes"]
    assert "302017" not in opts["pincodes"]


def test_dealer_location_master_and_access_unchanged(client):
    c, session = client
    token, _ = _owner(c, "+919876511009")

    before_groups = session.execute(
        text("SELECT id, pincode, postcode_id FROM agent_location_groups ORDER BY id")
    ).fetchall()
    before_subs = session.execute(
        text("SELECT COUNT(*) FROM dealer_pin_subscriptions")
    ).scalar()
    before_pricing = session.execute(
        text("SELECT * FROM agent_pin_pricing ORDER BY id")
    ).fetchall()

    r = _post_india_listing(
        c, token,
        title="Pan-India Dealer Isolation Test",
        state="Karnataka", state_code="KA",
        district="Bengaluru Urban", city="Bengaluru",
        locality="Koramangala", pincode="560034",
    )
    assert r.status_code == 201, r.text

    after_groups = session.execute(
        text("SELECT id, pincode, postcode_id FROM agent_location_groups ORDER BY id")
    ).fetchall()
    after_subs = session.execute(
        text("SELECT COUNT(*) FROM dealer_pin_subscriptions")
    ).scalar()
    after_pricing = session.execute(
        text("SELECT * FROM agent_pin_pricing ORDER BY id")
    ).fetchall()

    assert after_groups == before_groups
    assert after_subs == before_subs
    assert after_pricing == before_pricing
    assert (
        session.query(AgentLocationGroup).filter(AgentLocationGroup.pincode == "560034").first()
        is None
    )
