"""Focused DB integration tests on the disposable test database (`restamp_test`).

Covers:
1. All four previously confirmed 422 issues (property_age_band, address_line > 500,
   +91[0-5] phone rejection, parking > 99 / < 0, photos_expected = 0, zero areas).
2. BUY and RENT creation + POST and PATCH partial updates, null handling, omitted
   field preservation, and RENT -> BUY transition dropping stale rent_terms.
3. Owner and Dealer authorization and Dealer-to-Owner mode transition rules.
4. Atomicity: invalid 422 payloads never create partial listing/property rows.
"""
from __future__ import annotations

import pytest

from app.models import PhysicalProperty, PropertyListing
from tests.conftest import (
    auth_header,
    grant_test_posting_plan,
    register_phone,
)
from tests.test_add_property_reliability import _base_payload, _setup_owner


def _phone(seq: int) -> str:
    return f"+916395{seq:06d}"


def test_patch_preserves_omitted_and_handles_explicit_nulls(client):
    c, db = client
    h = auth_header(_setup_owner(c, _phone(100001)))
    payload = _base_payload(
        c,
        property_age_band="5_10",
        description="Initial spacious apartment",
        is_duplex=True,
        covered_parking=2,
        open_parking=1,
        rent_terms={
            "security_deposit_rupees": 60000,
            "maintenance_rupees": 3000,
            "maintenance_period": "Monthly",
            "is_negotiable": True,
            "available_from": "Within 2 Months",
            "tenant_preference": "Family",
            "lock_in_months": "6 Months",
            "agreement_months": "11 Months",
        },
    )
    created = c.post("/owner/listings", json=payload, headers=h)
    assert created.status_code == 201, created.text
    lid = created.json()["listing_id"]
    assert created.json()["property_age_band"] == "5–10 Years"

    # Partial PATCH: only update price_rupees; all other fields preserved
    p1 = c.patch(f"/owner/listings/{lid}", json={"price_rupees": 28000}, headers=h)
    assert p1.status_code == 200, p1.text
    b1 = p1.json()
    assert b1["price_paise"] == 2800000
    assert b1["property_age_band"] == "5–10 Years"
    assert b1["description"] == "Initial spacious apartment"
    assert b1["is_duplex"] is True
    assert b1["covered_parking"] == 2
    assert b1["open_parking"] == 1
    assert b1["rent_terms"]["security_deposit_paise"] == 6000000

    # Explicit null clears nullable fields
    p2 = c.patch(
        f"/owner/listings/{lid}",
        json={"description": None, "property_age_band": None, "is_duplex": None},
        headers=h,
    )
    assert p2.status_code == 200, p2.text
    b2 = p2.json()
    assert b2["description"] is None
    assert b2["property_age_band"] is None
    assert b2["is_duplex"] is False  # NOT NULL column falls back to False

    # Transition RENT -> BUY with rent_terms=None drops stale rent_terms
    p3 = c.patch(
        f"/owner/listings/{lid}",
        json={
            "transaction_type": "BUY",
            "price_rupees": 7500000,
            "price_period": "TOTAL",
            "rent_terms": None,
        },
        headers=h,
    )
    assert p3.status_code == 200, p3.text
    b3 = p3.json()
    assert b3["transaction_type"] == "BUY"
    assert b3["rent_terms"] is None


@pytest.mark.parametrize(
    "bad_overrides",
    [
        {"address_line": "A" * 501},
        {"locality": "L" * 256},
        {"city": "C" * 256},
        {"contact_phone": "+911234567890"},
        {"contact_phone": ""},
        {"covered_parking": 100},
        {"open_parking": -1},
        {"photos_expected": 0},
        {"built_up_area": 0},
        {"super_built_up_area": 0},
        {"area_value": 1200.5},
        {"total_floors": 3, "floor_on": "4"},
    ],
)
def test_confirmed_422_boundaries_and_no_partial_persist(client, bad_overrides):
    c, db = client
    h = auth_header(_setup_owner(c, _phone(100002)))
    before_listings = db.query(PropertyListing).count()
    before_phys = db.query(PhysicalProperty).count()

    r = c.post("/owner/listings", json=_base_payload(c, **bad_overrides), headers=h)
    assert r.status_code == 422, f"Expected 422 for {bad_overrides}, got {r.status_code}: {r.text}"
    assert r.json() == {"detail": "Invalid request"}
    assert db.query(PropertyListing).count() == before_listings
    assert db.query(PhysicalProperty).count() == before_phys


def test_dealer_to_owner_mode_transition_authorization(client):
    c, db = client
    # 1. Register a Dealer (BROKER) with an active BROKER plan
    dealer_reg = register_phone(c, _phone(100003))
    dealer_tok = dealer_reg["access_token"]
    dealer_h = auth_header(dealer_tok)
    grant_test_posting_plan(c, dealer_h, role="BROKER")
    r_broker = c.post("/users/me/role", json={"role": "BROKER"}, headers=dealer_h)
    assert r_broker.status_code == 200

    # In BROKER mode, POST /owner/listings is forbidden (403)
    payload = _base_payload(c)
    r_post_in_broker = c.post("/owner/listings", json=payload, headers=dealer_h)
    assert r_post_in_broker.status_code == 403

    # 2. Unentitled Dealers cannot switch to OWNER via /users/me/role (403);
    #    once granted OWNER entitlement, free_owner_allowance covers at most 1 free post,
    #    after which further posting without an active OWNER plan is refused (402).
    assert c.post("/users/me/role", json={"role": "OWNER"}, headers=dealer_h).status_code == 403
    from tests.conftest import grant_test_role

    grant_test_role(c, dealer_reg["user_id"], "OWNER")
    r_switch_owner = c.post("/users/me/role", json={"role": "OWNER"}, headers=dealer_h)
    assert r_switch_owner.status_code == 200
    from sqlalchemy import text
    db.execute(text("UPDATE free_plan_allowances SET allowance_limit=0 WHERE role='OWNER'"))
    db.flush()
    r_post_no_owner_plan = c.post("/owner/listings", json=payload, headers=dealer_h)
    assert r_post_no_owner_plan.status_code == 402
    assert r_post_no_owner_plan.json()["detail"]["code"] == "POSTER_PLAN_REQUIRED"

    # 3. Once Dealer also acquires a paid OWNER plan and is in OWNER mode, POST & PATCH succeed.
    grant_test_posting_plan(c, dealer_h, role="OWNER")
    r_create = c.post("/owner/listings", json=payload, headers=dealer_h)
    assert r_create.status_code == 201, r_create.text
    lid = r_create.json()["listing_id"]

    # Switching back to BROKER mode blocks PATCH (402 because ensure_can_post requires OWNER mode)
    assert c.post("/users/me/role", json={"role": "BROKER"}, headers=dealer_h).status_code == 200
    r_patch_in_broker = c.patch(f"/owner/listings/{lid}", json={"price_rupees": 26000}, headers=dealer_h)
    assert r_patch_in_broker.status_code == 402

    # Switching back to OWNER mode allows PATCH
    assert c.post("/users/me/role", json={"role": "OWNER"}, headers=dealer_h).status_code == 200
    r_patch_owner = c.patch(f"/owner/listings/{lid}", json={"price_rupees": 26000}, headers=dealer_h)
    assert r_patch_owner.status_code == 200
    assert r_patch_owner.json()["price_paise"] == 2600000

    # Another owner cannot PATCH this listing (404)
    other_h = auth_header(_setup_owner(c, _phone(100004)))
    r_other = c.patch(f"/owner/listings/{lid}", json={"price_rupees": 27000}, headers=other_h)
    assert r_other.status_code == 404
