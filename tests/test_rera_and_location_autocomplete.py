"""RERA registration (create/edit/detail) and hierarchical location autocomplete.

Disposable test DB only. Location rows are created inside the rolled-back test
transaction; the shared location master is only read.
"""
from __future__ import annotations

import pytest
from sqlalchemy import text

from tests.conftest import (
    admin_verify,
    auth_header,
    fresh_pincode,
    grant_test_posting_plan,
    register_phone,
)

_SEQ = {"n": 0}


def _owner(c):
    _SEQ["n"] += 1
    tok = register_phone(c, f"+91915500{_SEQ['n']:04d}")["access_token"]
    assert c.post("/users/me/role", json={"role": "OWNER"}, headers=auth_header(tok)).status_code == 200
    grant_test_posting_plan(c, auth_header(tok))
    return tok


def _payload(c, **extra):
    _SEQ["n"] += 1
    body = {
        "title": f"RERA Flat {_SEQ['n']}",
        "transaction_type": "BUY",
        "property_type": "APARTMENT",
        "price_rupees": 9000000,
        "locality": f"Rera Nagar {_SEQ['n']}",
        "city": "Chennai",
        "pincode": fresh_pincode(c),
        "latitude": 13.0827,
        "longitude": 80.2707,
    }
    body.update(extra)
    return body


# --- RERA -------------------------------------------------------------------------

@pytest.mark.parametrize("number,stored", [
    ("TN/29/Building/0007/2017", "TN/29/BUILDING/0007/2017"),
    ("  p51700000001 ", "P51700000001"),
    ("PRM/KA/RERA/1251/309/PR/171014/000287", "PRM/KA/RERA/1251/309/PR/171014/000287"),
    ("RC/REP/HARERA/GGM/123/2019", "RC/REP/HARERA/GGM/123/2019"),
])
def test_rera_yes_with_valid_number_is_stored_normalised(client, number, stored):
    c, _s = client
    tok = _owner(c)
    r = c.post("/owner/listings", json=_payload(c, has_rera=True, rera_number=number), headers=auth_header(tok))
    assert r.status_code == 201, r.text
    assert r.json()["has_rera"] is True and r.json()["rera_number"] == stored


@pytest.mark.parametrize("body", [
    {"has_rera": True},                                  # Yes + empty
    {"has_rera": True, "rera_number": "   "},            # Yes + blank
    {"has_rera": True, "rera_number": "ABC"},            # too short
    {"has_rera": True, "rera_number": "NODIGITSHERE"},   # no digit
    {"has_rera": True, "rera_number": "TN//29/0001"},    # doubled separator
    {"has_rera": True, "rera_number": "TN/29/<script>1"},# bad chars
    {"has_rera": True, "rera_number": "/TN/29/0001"},    # leading separator
    {"has_rera": True, "rera_number": "P" + "1" * 60},   # too long
    {"has_rera": False, "rera_number": "P51700000001"},  # No + number
    {"rera_number": "P51700000001"},                     # unanswered + number
])
def test_rera_invalid_combinations_are_rejected(client, body):
    c, s = client
    tok = _owner(c)
    before = s.execute(text("SELECT COUNT(*) FROM property_listings")).scalar()
    r = c.post("/owner/listings", json=_payload(c, **body), headers=auth_header(tok))
    assert r.status_code == 422
    assert s.execute(text("SELECT COUNT(*) FROM property_listings")).scalar() == before


def test_rera_no_and_unanswered_persist(client):
    c, _s = client
    tok = _owner(c)
    r = c.post("/owner/listings", json=_payload(c, has_rera=False), headers=auth_header(tok))
    assert r.status_code == 201 and r.json()["has_rera"] is False and r.json()["rera_number"] is None
    r = c.post("/owner/listings", json=_payload(c), headers=auth_header(tok))
    assert r.status_code == 201 and r.json()["has_rera"] is None


def test_rera_edit_yes_to_no_clears_and_no_to_yes_requires_number(client):
    c, s = client
    tok = _owner(c)
    lid = c.post("/owner/listings", json=_payload(c, has_rera=True, rera_number="P51700000001"),
                 headers=auth_header(tok)).json()["listing_id"]
    got = c.get(f"/owner/listings/{lid}", headers=auth_header(tok)).json()
    assert got["has_rera"] is True and got["rera_number"] == "P51700000001"

    r = c.patch(f"/owner/listings/{lid}", json={"has_rera": False, "rera_number": None}, headers=auth_header(tok))
    assert r.status_code == 200 and r.json()["has_rera"] is False and r.json()["rera_number"] is None
    row = s.execute(text("SELECT rera_status, rera_number FROM property_listings WHERE id=:i"), {"i": lid}).fetchone()
    assert tuple(row) == ("NO", None)

    assert c.patch(f"/owner/listings/{lid}", json={"has_rera": True}, headers=auth_header(tok)).status_code == 422
    assert c.patch(f"/owner/listings/{lid}", json={"has_rera": True, "rera_number": "x"},
                   headers=auth_header(tok)).status_code == 422
    r = c.patch(f"/owner/listings/{lid}", json={"has_rera": True, "rera_number": "tn/29/building/0001/2020"},
                headers=auth_header(tok))
    assert r.status_code == 200 and r.json()["rera_number"] == "TN/29/BUILDING/0001/2020"
    # unrelated edits leave RERA untouched
    r = c.patch(f"/owner/listings/{lid}", json={"title": "Renamed"}, headers=auth_header(tok))
    assert r.json()["rera_number"] == "TN/29/BUILDING/0001/2020"


def test_rera_shown_on_buyer_detail(client):
    c, _s = client
    tok = _owner(c)
    lid = c.post("/owner/listings", json=_payload(c, has_rera=True, rera_number="P51700000009"),
                 headers=auth_header(tok)).json()["listing_id"]
    admin_verify(c, lid)
    d = c.get(f"/buyer/listings/{lid}").json()
    assert d["has_rera"] is True and d["rera_number"] == "P51700000009"
    lid2 = c.post("/owner/listings", json=_payload(c), headers=auth_header(tok)).json()["listing_id"]
    admin_verify(c, lid2)
    d2 = c.get(f"/buyer/listings/{lid2}").json()
    assert d2["has_rera"] is None and d2["rera_number"] is None


# --- PIN <-> state consistency ----------------------------------------------------

@pytest.mark.parametrize("state_code,pin,ok", [
    ("TN", "641002", True), ("KA", "560038", True), ("MH", "400050", True),
    ("KL", "682001", True), ("PY", "605001", True), ("GA", "403001", True),
    ("KL", "600040", False), ("KA", "641002", False), ("DL", "560038", False),
    ("TN", "903001", False),
])
def test_pincode_region_rule(state_code, pin, ok):
    from app.services.pincode_regions import pincode_matches_state

    assert pincode_matches_state(pin, state_code) is ok


def test_create_rejects_pin_from_another_state(client):
    c, _s = client
    tok = _owner(c)
    r = c.post("/owner/listings", json=_payload(
        c, city="Kochi", district="Ernakulam", state="Kerala", state_code="KL", pincode="641002",
        latitude=9.93, longitude=76.26), headers=auth_header(tok))
    assert r.status_code == 422 and "state" in r.json()["detail"].lower()


def test_existing_pin_row_of_another_state_is_never_reused(client):
    c, _s = client
    tok = _owner(c)
    # 682001 is created under Kerala first ...
    r = c.post("/owner/listings", json=_payload(
        c, locality="Fort Kochi", city="Kochi", district="Ernakulam", state="Kerala",
        state_code="KL", pincode="682001", latitude=9.96, longitude=76.24), headers=auth_header(tok))
    assert r.status_code == 201, r.text
    # ... then claimed for Lakshadweep (same postal prefix 682) -> refused,
    # the PIN row belongs to Kerala.
    r = c.post("/owner/listings", json=_payload(
        c, locality="Kavaratti", city="Kavaratti", district="Lakshadweep", state="Lakshadweep",
        state_code="LD", pincode="682001", latitude=10.56, longitude=72.64), headers=auth_header(tok))
    assert r.status_code == 422


def test_city_is_derived_from_district_when_omitted(client):
    c, _s = client
    tok = _owner(c)
    body = _payload(c, district="Coimbatore", state="Tamil Nadu", state_code="TN", pincode="641002",
                    locality="RS Puram", latitude=11.0, longitude=76.95)
    body.pop("city")
    r = c.post("/owner/listings", json=body, headers=auth_header(tok))
    assert r.status_code == 201, r.text
    assert r.json()["city"] == "Coimbatore" and r.json()["district"] == "Coimbatore"
    body = _payload(c)
    body.pop("city")
    assert c.post("/owner/listings", json=body, headers=auth_header(tok)).status_code == 422
    assert c.post("/owner/listings", json=_payload(c, city="   "), headers=auth_header(tok)).status_code == 422


# --- autocomplete endpoints -------------------------------------------------------

def _state_id(c, name):
    items = c.get("/locations/states", params={"q": name}).json()["items"]
    return next(i["id"] for i in items if i["name"] == name)


def test_state_autocomplete_partial_and_full_list(client):
    c, _s = client
    all_items = c.get("/locations/states").json()["items"]
    assert len(all_items) == 36
    items = c.get("/locations/states", params={"q": "tamil"}).json()["items"]
    assert [i["name"] for i in items] == ["Tamil Nadu"] and isinstance(items[0]["id"], int)
    items = c.get("/locations/states", params={"q": "PRADESH"}).json()["items"]
    assert {"Andhra Pradesh", "Arunachal Pradesh", "Himachal Pradesh", "Madhya Pradesh",
            "Uttar Pradesh"} <= {i["name"] for i in items}
    assert c.get("/locations/states", params={"q": "ka"}).json()["items"][0]["name"] == "Karnataka"


def test_district_locality_pincode_cascade_is_scoped(client):
    c, _s = client
    tok = _owner(c)
    # Two "Aurangabad" districts in two states.
    for st, code, pin, lat, lng in (("Maharashtra", "MH", "431001", 19.88, 75.34),
                                    ("Bihar", "BR", "824101", 24.75, 84.37)):
        r = c.post("/owner/listings", json=_payload(
            c, locality=f"Cantonment {code}", city="Aurangabad", district="Aurangabad",
            state=st, state_code=code, pincode=pin, latitude=lat, longitude=lng),
            headers=auth_header(tok))
        assert r.status_code == 201, r.text
    mh, br = _state_id(c, "Maharashtra"), _state_id(c, "Bihar")

    d_mh = c.get("/locations/districts", params={"state_id": mh, "q": "auran"}).json()["items"]
    d_br = c.get("/locations/districts", params={"state_id": br, "q": "auran"}).json()["items"]
    assert len(d_mh) >= 1 and len(d_br) >= 1
    assert all(d["state_id"] == mh for d in d_mh) and all(d["state_id"] == br for d in d_br)
    assert {d["id"] for d in d_mh}.isdisjoint({d["id"] for d in d_br})
    tn = _state_id(c, "Tamil Nadu")
    assert all(d["state_id"] == tn for d in c.get("/locations/districts", params={"state_id": tn}).json()["items"])

    mh_district = d_mh[0]["id"]
    locs = c.get("/locations/localities", params={"district_id": mh_district, "q": "canton"}).json()["items"]
    assert [l["name"] for l in locs] == ["Cantonment MH"] and locs[0]["pincodes"] == ["431001"]
    assert c.get("/locations/localities", params={"district_id": mh_district, "q": "Cantonment BR"}).json()["items"] == []

    pins = c.get("/locations/pincodes", params={"district_id": mh_district, "q": "43"}).json()["items"]
    assert [p["pincode"] for p in pins] == ["431001"] and pins[0]["locality"] == "Cantonment MH"
    assert c.get("/locations/pincodes", params={"district_id": mh_district, "q": "824"}).json()["items"] == []
    assert [p["pincode"] for p in c.get("/locations/pincodes", params={"state_id": br}).json()["items"]] == ["824101"]
    assert c.get("/locations/pincodes", params={"q": "43"}).status_code == 422


def test_autocomplete_input_limits_and_like_escaping(client):
    c, _s = client
    assert c.get("/locations/districts").status_code == 422
    assert c.get("/locations/districts", params={"state_id": 0}).status_code == 422
    assert c.get("/locations/localities", params={"district_id": 1, "limit": 51}).status_code == 422
    tn = _state_id(c, "Tamil Nadu")
    assert c.get("/locations/districts", params={"state_id": tn, "q": "%"}).json()["items"] == []
