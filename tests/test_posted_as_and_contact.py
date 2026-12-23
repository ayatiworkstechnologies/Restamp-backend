"""Integration tests for OWNER / MEDIATOR classification (`posted_as`) and
property-specific contact_phone reveal security."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from tests.conftest import (
    admin_verify,
    auth_header,
    fixture_admin_headers,
    fresh_pincode,
    grant_test_posting_plan,
    make_postcode,
    paired_locality,
    register_phone,
)


def _setup_owner(client, phone: str):
    tok = register_phone(client, phone)
    h = auth_header(tok["access_token"])
    grant_test_posting_plan(client, h)
    r = client.post("/users/me/role", json={"role": "OWNER"}, headers=h)
    assert r.status_code == 200, r.text
    return tok["user_id"], h


def _create_listing(client, headers, title: str, **overrides):
    pin = overrides.pop("pincode", None) or fresh_pincode(client)
    locality = overrides.pop("locality", None) or paired_locality(client, pin, "Cls")
    payload = {
        "title": title,
        "transaction_type": "BUY",
        "property_type": "APARTMENT",
        "price_rupees": 7_500_000,
        "area_value": 1250,
        "area_unit": "SQFT",
        "bedrooms": 3,
        "bathrooms": 2,
        "locality": locality,
        "city": "Chennai",
        "district": "Chennai",
        "state": "Tamil Nadu",
        "state_code": "TN",
        "pincode": pin,
        "latitude": 13.0827,
        "longitude": 80.2707,
        "contact_phone": "+919840100011",
    }
    payload.update(overrides)
    return client.post("/owner/listings", json=payload, headers=headers)


def test_single_owner_posts_owner_and_mediator_with_immutable_classification(client):
    c, session = client
    _uid, h = _setup_owner(c, "+919700000001")

    r_own = _create_listing(c, h, "Direct Owner Flat", posted_as="OWNER", contact_phone="9876543210")
    assert r_own.status_code == 201, r_own.text
    own_data = r_own.json()
    assert own_data["posted_as"] == "OWNER"
    assert own_data["contact_phone"] == "+919876543210"

    r_med = _create_listing(c, h, "Mediator Managed Flat", posted_as="MEDIATOR", contact_phone="9876500002")
    assert r_med.status_code == 201, r_med.text
    med_data = r_med.json()
    assert med_data["posted_as"] == "MEDIATOR"
    assert med_data["contact_phone"] == "+919876500002"

    # Both listings appear together in GET /owner/listings
    my_list = c.get("/owner/listings", headers=h)
    assert my_list.status_code == 200
    by_id = {item["listing_id"]: item for item in my_list.json()["items"]}
    assert by_id[own_data["listing_id"]]["posted_as"] == "OWNER"
    assert by_id[med_data["listing_id"]]["posted_as"] == "MEDIATOR"

    # Attempting to mutate posted_as via PATCH is rejected with 422
    for lid, target in ((own_data["listing_id"], "MEDIATOR"), (med_data["listing_id"], "OWNER")):
        bad = c.patch(f"/owner/listings/{lid}", json={"posted_as": target}, headers=h)
        assert bad.status_code == 422, bad.text

    # Same-value PATCH also rejected or unchanged; editing other fields (including contact_phone) succeeds
    ok = c.patch(
        f"/owner/listings/{med_data['listing_id']}",
        json={"title": "Mediator Updated Title", "contact_phone": "9811122233"},
        headers=h,
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["posted_as"] == "MEDIATOR"
    assert ok.json()["contact_phone"] == "+919811122233"


def test_buyer_discovery_enquiries_visits_admin_and_strict_contact_phone(client):
    c, session = client
    owner_id, owner_h = _setup_owner(c, "+919700000002")

    # Property 1: MEDIATOR with dedicated property contact_phone != account login phone
    r_med = _create_listing(
        c, owner_h, "Mediator Villa Spec", property_type="VILLA", posted_as="MEDIATOR", contact_phone="9840998877"
    )
    assert r_med.status_code == 201, r_med.text
    lid_med = r_med.json()["listing_id"]
    assert admin_verify(c, lid_med).status_code == 200

    # Property 2: Legacy/missing contact_phone (NULL in DB)
    r_null = _create_listing(c, owner_h, "Missing Phone Apt", posted_as="OWNER", contact_phone=None)
    assert r_null.status_code == 201, r_null.text
    lid_null = r_null.json()["listing_id"]
    assert admin_verify(c, lid_null).status_code == 200

    # Public search & detail expose posted_as without exposing contact_phone
    search = c.get("/buyer/listings", params={"q": "Mediator Villa Spec"})
    assert search.status_code == 200
    card = next(i for i in search.json()["items"] if i["listing_id"] == lid_med)
    assert card["posted_as"] == "MEDIATOR"
    assert "9840998877" not in str(card)

    detail = c.get(f"/buyer/listings/{lid_med}")
    assert detail.status_code == 200
    assert detail.json()["posted_as"] == "MEDIATOR"
    assert "9840998877" not in str(detail.json())

    # Buyer account checks credits, reveal, enquiry, visit
    buyer_tok = register_phone(c, "+919700000003")
    bh = auth_header(buyer_tok["access_token"])

    # Missing contact_phone -> 404, 0 credits deducted, 0 audits, 0 enquiries
    credits_before = c.get("/buyer/contact-credits", headers=bh).json()
    miss = c.post(f"/buyer/listings/{lid_null}/contact", headers=bh)
    assert miss.status_code == 404
    credits_after = c.get("/buyer/contact-credits", headers=bh).json()
    assert credits_after["free_unlocks_used"] == credits_before["free_unlocks_used"]
    assert session.execute(
        text("SELECT COUNT(*) FROM contact_reveal_audits WHERE property_listing_id = :l"),
        {"l": lid_null},
    ).scalar() == 0
    assert session.execute(
        text("SELECT COUNT(*) FROM enquiries WHERE property_listing_id = :l"),
        {"l": lid_null},
    ).scalar() == 0

    # Reveal on MEDIATOR returns property-specific contact_phone, NOT account phone +919700000002
    rev = c.post(f"/buyer/listings/{lid_med}/contact", headers=bh)
    assert rev.status_code == 200, rev.text
    assert rev.json()["phone"] == "+919840998877"
    assert rev.json()["posted_as"] == "MEDIATOR"

    # Saved, viewed, enquiries, visits carry posted_as
    assert c.post(f"/buyer/saved/{lid_med}", headers=bh).status_code in (200, 201)
    saved = c.get("/buyer/saved", headers=bh).json()["items"]
    assert next(i for i in saved if i["listing_id"] == lid_med)["posted_as"] == "MEDIATOR"

    assert c.post(f"/buyer/viewed/{lid_med}", headers=bh).status_code in (200, 201)
    viewed = c.get("/buyer/viewed", headers=bh).json()["items"]
    assert next(i for i in viewed if i["property_listing_id"] == lid_med)["listing"]["posted_as"] == "MEDIATOR"

    enq = c.post("/buyer/enquiries", json={"property_listing_id": lid_med, "message": "Details?"}, headers=bh)
    assert enq.status_code in (200, 201)
    assert enq.json()["listing"]["posted_as"] == "MEDIATOR"

    future_dt = (datetime.now(timezone.utc) + timedelta(days=2)).replace(microsecond=0).isoformat()
    vis = c.post("/buyer/visits", json={"property_listing_id": lid_med, "scheduled_at": future_dt}, headers=bh)
    assert vis.status_code == 201, vis.text
    assert vis.json()["listing"]["posted_as"] == "MEDIATOR"

    # Admin filter by posted_as
    ah = fixture_admin_headers(c)
    adm_med = c.get("/admin/listings", params={"posted_as": "MEDIATOR"}, headers=ah)
    assert adm_med.status_code == 200
    assert any(i["listing_id"] == lid_med and i["posted_as"] == "MEDIATOR" for i in adm_med.json()["items"])
