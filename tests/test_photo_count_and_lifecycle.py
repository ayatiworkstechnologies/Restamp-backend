"""Regression tests for property photo counts (Buyer & Dealer) and Add Property photo lifecycle."""
from __future__ import annotations

from sqlalchemy import text

from app.models import PropertyMedia
from tests.conftest import (
    admin_verify,
    auth_header,
    fresh_pincode,
    grant_test_posting_plan,
    register_phone,
)

_SEQ = {"n": 0}


_MINIMAL_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\xc9\xfe\x92\xef\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _make_png_bytes(_color=None) -> bytes:
    return _MINIMAL_PNG


def _create_verified_listing(c, session, owner_headers, pin: str, photo_count: int) -> int:
    _SEQ["n"] += 1
    r = c.post(
        "/owner/listings",
        headers=owner_headers,
        json={
            "latitude": 13.0827,
            "longitude": 80.2707,
            "title": f"Photo Count Test {_SEQ['n']}",
            "transaction_type": "RENT",
            "property_type": "APARTMENT",
            "price_rupees": 22000 + _SEQ["n"],
            "price_period": "MONTHLY",
            "locality": "Photo Count Nagar",
            "city": "Chennai",
            "pincode": pin,
        },
    )
    assert r.status_code == 201, r.text
    lid = r.json()["listing_id"]
    for idx in range(photo_count):
        session.add(
            PropertyMedia(
                property_listing_id=lid,
                url=f"https://t.test/listing-{lid}-photo-{idx}.png",
                media_type="IMAGE",
                category="Living Room",
                order_index=idx,
                moderation_status="APPROVED",
            )
        )
    session.flush()
    assert admin_verify(c, lid).status_code == 200
    return lid


def test_buyer_and_dealer_cards_return_exact_photo_counts(client):
    c, session = client
    owner = register_phone(c, "+919840111001")
    oh = auth_header(owner["access_token"])
    assert c.post("/users/me/role", json={"role": "OWNER"}, headers=oh).status_code == 200
    grant_test_posting_plan(c, oh, "OWNER")

    pin = fresh_pincode(c)
    expected = {
        _create_verified_listing(c, session, oh, pin, 2): 2,
        _create_verified_listing(c, session, oh, pin, 5): 5,
        _create_verified_listing(c, session, oh, pin, 0): 0,
        _create_verified_listing(c, session, oh, pin, 10): 10,
    }

    # Buyer search cards match detail gallery length
    buyer = register_phone(c, "+919840111002")
    bh = auth_header(buyer["access_token"])
    r = c.get("/buyer/listings", params={"q": "Photo Count Test", "page_size": 50}, headers=bh)
    assert r.status_code == 200, r.text
    by_id = {item["listing_id"]: item for item in r.json()["items"]}
    for lid, cnt in expected.items():
        assert lid in by_id
        assert by_id[lid]["photo_count"] == cnt
        detail = c.get(f"/buyer/listings/{lid}", headers=bh).json()
        assert len(detail["gallery"]) == cnt
        assert detail["photo_count"] == cnt

    # Dealer search cards match detail gallery length
    dealer = register_phone(c, "+919840111003")
    dh = auth_header(dealer["access_token"])
    assert c.post("/users/me/role", json={"role": "BROKER"}, headers=dh).status_code == 200
    grant_test_posting_plan(c, dh, "BROKER")
    pc_id = session.execute(
        text("SELECT id FROM postcodes WHERE pincode = :p"), {"p": pin}
    ).scalar()
    session.execute(
        text(
            "INSERT INTO broker_postcode_access_current (broker_user_id, postcode_id, granted_by) "
            "VALUES (:u, :pc, :u)"
        ),
        {"u": dealer["user_id"], "pc": pc_id},
    )
    session.flush()

    dr = c.get("/broker/listings", params={"q": "Photo Count Test", "page_size": 50}, headers=dh)
    assert dr.status_code == 200, dr.text
    d_by_id = {item["listing_id"]: item for item in dr.json()["items"]}
    for lid, cnt in expected.items():
        assert lid in d_by_id
        assert d_by_id[lid]["photo_count"] == cnt
        d_detail = c.get(f"/broker/listings/{lid}", headers=dh).json()
        assert len(d_detail["gallery"]) == cnt


def test_add_property_draft_and_two_photo_upload_persistence(client, tmp_path, monkeypatch):
    c, session = client
    monkeypatch.setenv("RESTAMP_PHOTO_STORAGE", "local")
    monkeypatch.setenv("RESTAMP_MEDIA_ROOT", str(tmp_path / "media"))

    owner = register_phone(c, "+919840111004")
    oh = auth_header(owner["access_token"])
    assert c.post("/users/me/role", json={"role": "OWNER"}, headers=oh).status_code == 200
    grant_test_posting_plan(c, oh, "OWNER")

    # Save and resume draft with photo metadata
    draft_res = c.post(
        "/owner/drafts",
        headers=oh,
        json={
            "transaction_type": "RENT",
            "title": "Draft With Photos",
            "current_step": 5,
            "form_data": {
                "photosList": [
                    {"id": "p1", "url": "file:///tmp/1.png", "category": "Living Room", "isCover": True},
                    {"id": "p2", "url": "file:///tmp/2.png", "category": "Bedroom", "isCover": False},
                ]
            },
        },
    )
    assert draft_res.status_code == 201, draft_res.text
    draft_id = draft_res.json()["id"]
    fetched_draft = c.get(f"/owner/drafts/{draft_id}", headers=oh)
    assert fetched_draft.status_code == 200
    assert len(fetched_draft.json()["form_data"]["photosList"]) == 2

    # Submit listing & upload two photos in order
    pin = fresh_pincode(c)
    created = c.post(
        "/owner/listings",
        headers=oh,
        json={
            "latitude": 13.0827,
            "longitude": 80.2707,
            "title": "Two Photo Listing",
            "transaction_type": "RENT",
            "property_type": "APARTMENT",
            "price_rupees": 28000,
            "price_period": "MONTHLY",
            "locality": "Photo Persist Nagar",
            "city": "Chennai",
            "pincode": pin,
        },
    )
    assert created.status_code == 201, created.text
    lid = created.json()["listing_id"]

    up1 = c.post(
        f"/owner/listings/{lid}/photos",
        headers=oh,
        files={"file": ("living.png", _make_png_bytes((200, 100, 100)), "image/png")},
        data={"category": "Living Room"},
    )
    assert up1.status_code == 201, up1.text
    up2 = c.post(
        f"/owner/listings/{lid}/photos",
        headers=oh,
        files={"file": ("bedroom.png", _make_png_bytes((100, 200, 100)), "image/png")},
        data={"category": "Bedroom"},
    )
    assert up2.status_code == 201, up2.text

    # Verify owner retrieval preserves order and no duplicates
    owner_detail = c.get(f"/owner/listings/{lid}", headers=oh).json()
    assert len(owner_detail["photos"]) == 2
    assert [p["category"] for p in owner_detail["photos"]] == ["Living Room", "Bedroom"]
    assert owner_detail["gallery"] == [up1.json()["url"], up2.json()["url"]]

    # Verify DB rows
    rows = session.execute(
        text(
            "SELECT order_index, url FROM property_media "
            "WHERE property_listing_id = :lid ORDER BY order_index, id"
        ),
        {"lid": lid},
    ).fetchall()
    assert len(rows) == 2
    assert rows[0][0] == 0 and rows[1][0] == 1
