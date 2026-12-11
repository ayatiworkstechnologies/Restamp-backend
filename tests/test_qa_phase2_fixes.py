"""Focused QA Phase 2 tests:
- P3-005: Cross-listing media association (Cloudinary & local /media), per-photo
  moderation (PENDING/APPROVED/REJECTED), public buyer gallery filtering,
  admin media review endpoints + audit logs, auto-verify requiring APPROVED photo.
- P3-002: Isolated 3, 4, 5, 6 BHK contract tests (bedrooms=4 vs bedrooms_min=4).
"""
from __future__ import annotations

import pytest
from sqlalchemy import text

from app import config as config_module
from app.models import AuditLog, PropertyListing, PropertyMedia
from app.services import users_roles
from app.services.media_urls import validate_listing_image_url
from app.services.owner_listings import transition_verification_automatic
from tests.conftest import (
    admin_verify,
    auth_header,
    fresh_pincode,
    grant_test_posting_plan,
    mint_admin_headers,
    paired_locality,
    register_phone,
)
from tests.test_owner_photos import PNG_1PX, _mock_cloud


def _owner(c, phone: str) -> tuple[int, dict]:
    reg = register_phone(c, phone)
    h = auth_header(reg["access_token"])
    assert c.post("/users/me/role", json={"role": "OWNER"}, headers=h).status_code == 200
    grant_test_posting_plan(c, h, "OWNER")
    return reg["user_id"], h


def _create_listing(c, h, title: str, **overrides) -> int:
    pin = overrides.pop("pincode", None) or fresh_pincode(c)
    loc = overrides.pop("locality", None) or paired_locality(c, pin, "Mod")
    payload = {
        "title": title,
        "transaction_type": "BUY",
        "property_type": "APARTMENT",
        "price_rupees": 5500000,
        "price_period": "TOTAL",
        "locality": loc,
        "city": "Chennai",
        "district": "Chennai",
        "state": "Tamil Nadu",
        "state_code": "TN",
        "pincode": pin,
        "latitude": 13.0827,
        "longitude": 80.2707,
        "area_value": 1400,
        "area_unit": "sqft",
        "bedrooms": 3,
        "bathrooms": 2,
        "total_floors": 4,
        "floor_on": "2",
        "contact_phone": "+919840200001",
    }
    payload.update(overrides)
    r = c.post("/owner/listings", json=payload, headers=h)
    assert r.status_code == 201, r.text
    return r.json()["listing_id"]


def test_cross_listing_media_urls_rejected_on_post_and_patch(client, monkeypatch):
    c, session = client
    monkeypatch.setattr(config_module.settings, "CLOUDINARY_CLOUD_NAME", "restamp-cloud")
    monkeypatch.setattr(config_module.settings, "DEV_MEDIA_URL_PREFIXES", "https://t.test/")

    _, h = _owner(c, "+919840310001")
    lid1 = _create_listing(c, h, "Listing One")
    lid2 = _create_listing(c, h, "Listing Two")

    other_cloud = f"https://res.cloudinary.com/restamp-cloud/image/upload/v1/restamp/listings/{lid1}/photos/a.jpg"
    other_local = f"https://t.test/media/{lid1}/0123456789abcdef0123456789abcdef.jpg"

    # Path-level ownership checks
    with pytest.raises(ValueError, match="another listing"):
        validate_listing_image_url(other_cloud, target_listing_id=lid2)
    with pytest.raises(ValueError, match="another listing"):
        validate_listing_image_url(other_local, target_listing_id=None)

    # PATCH on lid2 cannot attach lid1's Cloudinary or local media URL
    r1 = c.patch(
        f"/owner/listings/{lid2}",
        json={"photos": [{"url": other_cloud, "category": "Living Room"}]},
        headers=h,
    )
    assert r1.status_code == 422

    r2 = c.patch(
        f"/owner/listings/{lid2}",
        json={"photos": [{"url": other_local, "category": "Living Room"}]},
        headers=h,
    )
    assert r2.status_code == 422

    # Same-listing URL survives PATCH reorder
    own_cloud = f"https://res.cloudinary.com/restamp-cloud/image/upload/v1/restamp/listings/{lid2}/photos/own1.jpg"
    own_cloud_2 = f"https://res.cloudinary.com/restamp-cloud/image/upload/v1/restamp/listings/{lid2}/photos/own2.jpg"
    ok = c.patch(
        f"/owner/listings/{lid2}",
        json={
            "photos": [
                {"url": own_cloud, "category": "Living Room"},
                {"url": own_cloud_2, "category": "Kitchen"},
            ]
        },
        headers=h,
    )
    assert ok.status_code == 200, ok.text
    # POST with URL already attached to lid2 must fail
    dup_post = _create_listing_res = c.post(
        "/owner/listings",
        json={
            "title": "Listing Three",
            "transaction_type": "BUY",
            "property_type": "APARTMENT",
            "price_rupees": 5500000,
            "price_period": "TOTAL",
            "locality": paired_locality(c, fresh_pincode(c), "Mod2"),
            "city": "Chennai",
            "district": "Chennai",
            "state": "Tamil Nadu",
            "state_code": "TN",
            "pincode": fresh_pincode(c),
            "latitude": 13.0827,
            "longitude": 80.2707,
            "contact_phone": "+919840200001",
            "photos": [{"url": own_cloud, "category": "Living Room"}],
        },
        headers=h,
    )
    assert dup_post.status_code == 422


def test_per_photo_moderation_lifecycle_and_admin_endpoints(client, monkeypatch):
    c, session = client
    calls = []
    _mock_cloud(monkeypatch, calls)
    _, oh = _owner(c, "+919840310002")
    lid = _create_listing(c, oh, "Moderated Listing")

    # Upload 2 photos -> both enter PENDING
    up1 = c.post(
        f"/owner/listings/{lid}/photos",
        files={"file": ("a.png", PNG_1PX, "image/png")},
        data={"category": "Living Room"},
        headers=oh,
    )
    up2 = c.post(
        f"/owner/listings/{lid}/photos",
        files={"file": ("b.png", PNG_1PX, "image/png")},
        data={"category": "Bedroom"},
        headers=oh,
    )
    assert up1.status_code == 201 and up1.json()["moderation_status"] == "PENDING"
    assert up2.status_code == 201 and up2.json()["moderation_status"] == "PENDING"
    m1_id, m2_id = up1.json()["id"], up2.json()["id"]

    # Auto-verify refuses listing with only PENDING photos
    listing_row = session.get(PropertyListing, lid)
    listing_row.submitted_at = listing_row.submitted_at.replace(year=2025)
    session.flush()
    assert transition_verification_automatic(session, lid) is None

    # Admin verifies listing manually -> public buyer sees 0 photos while PENDING
    assert admin_verify(c, lid).status_code == 200
    buyer = register_phone(c, "+919840310003")
    bh = auth_header(buyer["access_token"])

    pub_before = c.get(f"/buyer/listings/{lid}", headers=bh)
    assert pub_before.status_code == 200
    assert pub_before.json()["cover_image_url"] is None
    assert pub_before.json()["gallery"] == []
    assert pub_before.json()["photo_count"] == 0

    # Non-admin cannot access /admin/media
    assert c.get("/admin/media", headers=bh).status_code in (401, 403)

    # Admin lists PENDING media and rejects m1, approves m2
    admin_reg = register_phone(c, "+919840310004")
    users_roles.grant_admin(session, admin_reg["user_id"], "SUPER_ADMIN")
    session.flush()
    ah = mint_admin_headers(session, admin_reg["user_id"])

    listed = c.get("/admin/media", params={"listing_id": lid, "moderation_status": "PENDING"}, headers=ah)
    assert listed.status_code == 200
    assert {item["id"] for item in listed.json()["items"]} == {m1_id, m2_id}

    rej = c.post(
        f"/admin/media/{m1_id}/reject",
        json={"reason": "Screenshot of file manager, not a property photo"},
        headers=ah,
    )
    assert rej.status_code == 200
    assert rej.json()["moderation_status"] == "REJECTED"
    assert "Screenshot" in rej.json()["moderation_reason"]
    # Rejected media row is preserved (not deleted)
    assert session.get(PropertyMedia, m1_id) is not None

    app = c.post(f"/admin/media/{m2_id}/approve", headers=ah)
    assert app.status_code == 200
    assert app.json()["moderation_status"] == "APPROVED"

    # Public buyer now sees ONLY approved photo m2
    pub_after = c.get(f"/buyer/listings/{lid}", headers=bh)
    assert pub_after.status_code == 200
    assert pub_after.json()["cover_image_url"] == up2.json()["url"]
    assert pub_after.json()["gallery"] == [up2.json()["url"]]
    assert pub_after.json()["photo_count"] == 1

    # Owner sees both statuses and rejection reason
    own_detail = c.get(f"/owner/listings/{lid}", headers=oh).json()
    by_id = {p["id"]: p for p in own_detail["photos"]}
    assert by_id[m1_id]["moderation_status"] == "REJECTED"
    assert by_id[m2_id]["moderation_status"] == "APPROVED"

    # Audit logs recorded both actions
    actions = {
        r.action
        for r in session.query(AuditLog)
        .filter(AuditLog.entity == "property_media")
        .all()
    }
    assert {"ADMIN_MEDIA_REJECTED", "ADMIN_MEDIA_APPROVED"} <= actions


def test_buyer_bhk_exact_4_vs_bedrooms_min_4(client):
    c, session = client
    _, oh = _owner(c, "+919840310005")
    pin = fresh_pincode(c)
    created = {}
    for bhk in (3, 4, 5, 6):
        lid = _create_listing(c, oh, f"BHK-{bhk} Test", bedrooms=bhk, pincode=pin)
        assert admin_verify(c, lid).status_code == 200
        created[bhk] = lid

    buyer = register_phone(c, "+919840310006")
    bh = auth_header(buyer["access_token"])

    exact_4 = c.get("/buyer/listings", params={"q": "BHK-", "bedrooms": 4, "page_size": 50}, headers=bh)
    assert exact_4.status_code == 200
    exact_ids = {item["listing_id"] for item in exact_4.json()["items"]}
    assert created[4] in exact_ids
    assert created[3] not in exact_ids
    assert created[5] not in exact_ids
    assert created[6] not in exact_ids

    min_4 = c.get("/buyer/listings", params={"q": "BHK-", "bedrooms_min": 4, "page_size": 50}, headers=bh)
    assert min_4.status_code == 200
    min_ids = {item["listing_id"] for item in min_4.json()["items"]}
    assert {created[4], created[5], created[6]} <= min_ids
    assert created[3] not in min_ids


def test_public_media_filtering_across_similar_and_broker_paths(client, monkeypatch):
    c, session = client
    _mock_cloud(monkeypatch, [])
    _, oh = _owner(c, "+919840310007")
    pin = fresh_pincode(c)
    lid_a = _create_listing(c, oh, "Similar Anchor", pincode=pin, bedrooms=3)
    lid_b = _create_listing(c, oh, "Similar Candidate", pincode=pin, bedrooms=3)

    r1 = c.post(
        f"/owner/listings/{lid_b}/photos",
        files={"file": ("p1.png", PNG_1PX, "image/png")},
        headers=oh,
    )
    r2 = c.post(
        f"/owner/listings/{lid_b}/photos",
        files={"file": ("p2.png", PNG_1PX, "image/png")},
        headers=oh,
    )
    r3 = c.post(
        f"/owner/listings/{lid_b}/photos",
        files={"file": ("p3.png", PNG_1PX, "image/png")},
        headers=oh,
    )
    assert r1.status_code == 201 and r2.status_code == 201 and r3.status_code == 201
    m1 = r1.json()["id"]
    m2 = r2.json()["id"]
    p1_url = r1.json()["url"]

    assert admin_verify(c, lid_a).status_code == 200
    assert admin_verify(c, lid_b).status_code == 200

    admin_reg = register_phone(c, "+919840310008")
    users_roles.grant_admin(session, admin_reg["user_id"], "SUPER_ADMIN")
    ah = mint_admin_headers(session, admin_reg["user_id"])

    # Non-admin cannot access moderation endpoints
    assert c.get("/admin/media", headers=oh).status_code in (401, 403)
    assert c.post(f"/admin/media/{m1}/approve", headers=oh).status_code in (401, 403)

    # Approve m1, reject m2, leave m3 PENDING
    assert c.post(f"/admin/media/{m1}/approve", headers=ah).status_code == 200
    assert (
        c.post(f"/admin/media/{m2}/reject", json={"reason": "Screenshot not a property photo"}, headers=ah).status_code
        == 200
    )

    # Buyer similar listings only exposes APPROVED photo
    buyer = register_phone(c, "+919840310009")
    bh = auth_header(buyer["access_token"])
    sim = c.get(f"/buyer/listings/{lid_a}/similar", headers=bh)
    assert sim.status_code == 200
    sim_b = next((item for item in sim.json() if item["listing_id"] == lid_b), None)
    assert sim_b is not None
    assert sim_b["photo_count"] == 1
    assert sim_b["cover_image_url"] == p1_url

    # Broker list, detail, and similar endpoints only expose APPROVED photo
    broker = register_phone(c, "+919840310010")
    dh = auth_header(broker["access_token"])
    assert c.post("/users/me/role", json={"role": "BROKER"}, headers=dh).status_code == 200
    grant_test_posting_plan(c, dh, "BROKER")
    pc_id = session.execute(text("SELECT id FROM postcodes WHERE pincode = :p"), {"p": pin}).scalar()
    session.execute(
        text(
            "INSERT INTO broker_postcode_access_current (broker_user_id, postcode_id, granted_by) "
            "VALUES (:u, :pc, :u)"
        ),
        {"u": broker["user_id"], "pc": pc_id},
    )
    session.flush()

    blist = c.get("/broker/listings", params={"q": "Similar Candidate", "page_size": 20}, headers=dh)
    assert blist.status_code == 200
    b_item = next((i for i in blist.json()["items"] if i["listing_id"] == lid_b), None)
    assert b_item is not None
    assert b_item["photo_count"] == 1
    assert b_item["cover_image_url"] == p1_url

    bdetail = c.get(f"/broker/listings/{lid_b}", headers=dh)
    assert bdetail.status_code == 200
    assert bdetail.json()["photo_count"] == 1
    assert bdetail.json()["gallery"] == [p1_url]

    bsim = c.get(f"/broker/listings/{lid_a}/similar", headers=dh)
    assert bsim.status_code == 200
    bsim_b = next((item for item in bsim.json() if item["listing_id"] == lid_b), None)
    assert bsim_b is not None
    assert bsim_b["photo_count"] == 1
    assert bsim_b["cover_image_url"] == p1_url

    # Rejected photo remains preserved in property_media for admin review
    rej = c.get("/admin/media", params={"listing_id": lid_b, "moderation_status": "REJECTED"}, headers=ah)
    assert rej.status_code == 200
    rej_items = rej.json()["items"]
    assert len(rej_items) == 1
    assert rej_items[0]["id"] == m2
    assert rej_items[0]["moderation_reason"] == "Screenshot not a property photo"


def test_migration_backfill_semantics_for_verified_pending_and_zero_photo_listings(client, monkeypatch):
    c, session = client
    _mock_cloud(monkeypatch, [])
    _, oh = _owner(c, "+919840310011")
    pin = fresh_pincode(c)
    lid_verified = _create_listing(c, oh, "Backfill Verified", pincode=pin)
    lid_pending = _create_listing(c, oh, "Backfill Pending", pincode=pin)
    lid_zero_photos = _create_listing(c, oh, "Backfill No Photos", pincode=pin)

    r_v = c.post(
        f"/owner/listings/{lid_verified}/photos",
        files={"file": ("v.png", PNG_1PX, "image/png")},
        headers=oh,
    )
    r_p = c.post(
        f"/owner/listings/{lid_pending}/photos",
        files={"file": ("p.png", PNG_1PX, "image/png")},
        headers=oh,
    )
    assert r_v.status_code == 201 and r_p.status_code == 201
    mv = r_v.json()["id"]
    mp = r_p.json()["id"]

    assert admin_verify(c, lid_verified).status_code == 200
    assert admin_verify(c, lid_zero_photos).status_code == 200

    # Reset moderation_status to PENDING to simulate pre-migration rows, then run
    # the exact backfill SQL from x0y1z2a3b4c5_add_property_media_moderation.py.
    session.execute(
        text("UPDATE property_media SET moderation_status = 'PENDING' WHERE id IN (:mv, :mp)"),
        {"mv": mv, "mp": mp},
    )
    session.execute(
        text(
            """
            UPDATE property_media pm
            JOIN property_listings pl ON pl.id = pm.property_listing_id
            SET pm.moderation_status = 'APPROVED'
            WHERE pl.verification_status = 'VERIFIED'
              AND pm.property_listing_id <> 2
              AND pm.id IN (:mv, :mp)
            """
        ),
        {"mv": mv, "mp": mp},
    )
    session.commit()

    session.expire_all()
    assert session.get(PropertyMedia, mv).moderation_status == "APPROVED"
    assert session.get(PropertyMedia, mp).moderation_status == "PENDING"
    assert session.get(PropertyListing, lid_zero_photos).verification_status == "VERIFIED"
