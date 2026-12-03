"""Phase B regression: Home / Villa consolidation + Builder Floor / Studio Apartment subtypes."""
from sqlalchemy import text

from tests.conftest import admin_verify, auth_header, fresh_pincode, grant_test_posting_plan, register_phone
from tests.test_buyer_6b1 import seed_listing

_SEQ = {"n": 0}


def _owner(c):
    _SEQ["n"] += 1
    out = register_phone(c, f"+91918800{_SEQ['n']:04d}")
    token = out["access_token"]
    assert c.post("/users/me/role", json={"role": "OWNER"}, headers=auth_header(token)).status_code == 200
    grant_test_posting_plan(c, auth_header(token))
    return token


def test_home_villa_cross_matching_and_similar_pool(client):
    c, session = client
    house_id = seed_listing(session, title="HV-Scope Independent House", ptype="HOUSE")
    villa_id = seed_listing(session, title="HV-Scope Luxury Villa", ptype="VILLA")
    flat_id = seed_listing(session, title="HV-Scope Flat", ptype="APARTMENT")
    plot_id = seed_listing(session, title="HV-Scope Plot", ptype="PLOT")

    for req_type in ("HOUSE", "VILLA", "HOME", "HOME_VILLA"):
        r = c.get("/buyer/listings", params={"property_type": req_type, "q": "HV-Scope"})
        assert r.status_code == 200, (req_type, r.text)
        got = {item["listing_id"] for item in r.json()["items"]}
        assert got == {house_id, villa_id}, (req_type, got)
        assert flat_id not in got and plot_id not in got

    sim = c.get(f"/buyer/listings/{house_id}/similar")
    assert sim.status_code == 200
    sim_ids = {item["listing_id"] for item in sim.json()}
    assert villa_id in sim_ids
    assert flat_id not in sim_ids


def test_apartment_subtypes_preserved_across_create_edit_buyer(client):
    c, session = client
    token = _owner(c)

    r1 = c.post(
        "/owner/listings",
        json={
            "title": "Custom Corner Building",
            "transaction_type": "BUY",
            "property_type": "APARTMENT",
            "property_subtype": "Builder Floor",
            "price_rupees": 7500000,
            "locality": "Velachery",
            "city": "Chennai",
            "pincode": fresh_pincode(c),
            "latitude": 12.9791,
            "longitude": 80.2209,
        },
        headers=auth_header(token),
    )
    assert r1.status_code == 201, r1.text
    d1 = r1.json()
    assert d1["property_type"] == "APARTMENT"
    assert d1["property_subtype"] == "Builder Floor"

    r2 = c.post(
        "/owner/listings",
        json={
            "title": "Compact Micro Home",
            "transaction_type": "RENT",
            "property_type": "APARTMENT",
            "property_subtype": "Studio Apartment",
            "price_rupees": 18000,
            "price_period": "MONTHLY",
            "locality": "Adyar",
            "city": "Chennai",
            "pincode": fresh_pincode(c),
            "latitude": 13.0012,
            "longitude": 80.2565,
        },
        headers=auth_header(token),
    )
    assert r2.status_code == 201, r2.text
    d2 = r2.json()
    assert d2["property_type"] == "APARTMENT"
    assert d2["property_subtype"] == "Studio Apartment"

    # PATCH update subtype and verify edit persistence
    r_patch = c.patch(
        f"/owner/listings/{d1['listing_id']}",
        json={"property_subtype": "Studio Apartment"},
        headers=auth_header(token),
    )
    assert r_patch.status_code == 200, r_patch.text
    assert r_patch.json()["property_subtype"] == "Studio Apartment"

    # Restore Builder Floor, verify, and confirm Buyer search / detail exposure
    c.patch(
        f"/owner/listings/{d1['listing_id']}",
        json={"property_subtype": "Builder Floor"},
        headers=auth_header(token),
    )
    assert admin_verify(c, d1["listing_id"]).status_code == 200
    assert admin_verify(c, d2["listing_id"]).status_code == 200

    # Filtering by HOME_VILLA must NOT include Builder Floor / Studio Apartment
    hv_items = c.get("/buyer/listings", params={"property_type": "HOME_VILLA"}).json()["items"]
    hv_ids = {i["listing_id"] for i in hv_items}
    assert d1["listing_id"] not in hv_ids and d2["listing_id"] not in hv_ids

    # Filtering by APARTMENT includes both; search by subtype name finds exact match even with custom title
    bf_res = c.get("/buyer/listings", params={"property_type": "APARTMENT", "q": "Builder Floor"})
    assert bf_res.status_code == 200
    bf_ids = {i["listing_id"] for i in bf_res.json()["items"]}
    assert d1["listing_id"] in bf_ids and d2["listing_id"] not in bf_ids

    detail = c.get(f"/buyer/listings/{d1['listing_id']}").json()
    assert detail["property_type"] == "APARTMENT"
    assert detail["property_subtype"] == "Builder Floor"
