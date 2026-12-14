"""Phase C regression: Buyer & Dealer detail photo metadata + category preservation."""
from tests.conftest import (
    admin_verify,
    auth_header,
    fixture_admin_headers,
    fresh_pincode,
    grant_test_posting_plan,
    register_phone,
)


def _approve_listing_media(c, lid: int) -> None:
    ah = fixture_admin_headers(c)
    items = c.get("/admin/media", params={"listing_id": lid}, headers=ah).json()["items"]
    for item in items:
        assert c.post(f"/admin/media/{item['id']}/approve", headers=ah).status_code == 200
from tests.test_owner_photos import PNG_1PX, _mock_cloud, _upload

_SEQ = {"n": 0}


def test_buyer_detail_preserves_uploaded_photo_categories_and_cover(client, tmp_path, monkeypatch):
    from app import config as config_module

    calls = []
    _mock_cloud(monkeypatch, calls)
    monkeypatch.setattr(config_module.settings, "PHOTO_STORAGE", "local")
    monkeypatch.setattr(config_module.settings, "MEDIA_PUBLIC_BASE_URL", "https://media.restamp.test")
    monkeypatch.setenv("RESTAMP_MEDIA_ROOT", str(tmp_path))

    c, _session = client
    _SEQ["n"] += 1
    out = register_phone(c, f"+91918900{_SEQ['n']:04d}")
    token = out["access_token"]
    grant_test_posting_plan(c, auth_header(token))
    assert c.post("/users/me/role", json={"role": "OWNER"}, headers=auth_header(token)).status_code == 200

    create_res = c.post(
        "/owner/listings",
        json={
            "title": "Photo Category Fidelity Flat",
            "transaction_type": "BUY",
            "property_type": "APARTMENT",
            "price_rupees": 6500000,
            "locality": "Adyar",
            "city": "Chennai",
            "pincode": fresh_pincode(c),
            "latitude": 13.0012,
            "longitude": 80.2565,
        },
        headers=auth_header(token),
    )
    assert create_res.status_code == 201, create_res.text
    lid = create_res.json()["listing_id"]

    for category, fname in (("Kitchen", "k.png"), ("Balcony", "b.png"), ("Exterior", "e.png")):
        up = _upload(c, token, lid, PNG_1PX, fname, "image/png", category=category)
        assert up.status_code == 201, up.text

    assert admin_verify(c, lid).status_code == 200
    _approve_listing_media(c, lid)

    detail = c.get(f"/buyer/listings/{lid}")
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["photo_count"] == 3
    assert len(body["gallery"]) == 3
    assert [p["url"] for p in body["photos"]] == body["gallery"]
    assert [p["category"] for p in body["photos"]] == ["Kitchen", "Balcony", "Exterior"]
    assert [p["order_index"] for p in body["photos"]] == [0, 1, 2]
    assert [p["is_cover"] for p in body["photos"]] == [True, False, False]
    assert all(isinstance(p["id"], int) and p["id"] > 0 for p in body["photos"])
    assert body["cover_image_url"] == body["gallery"][0]


def test_buyer_detail_keeps_legacy_uncategorized_photos_null_category(client, monkeypatch):
    _mock_cloud(monkeypatch, [])

    c, _session = client
    _SEQ["n"] += 1
    out = register_phone(c, f"+91918900{_SEQ['n']:04d}")
    token = out["access_token"]
    grant_test_posting_plan(c, auth_header(token))
    assert c.post("/users/me/role", json={"role": "OWNER"}, headers=auth_header(token)).status_code == 200

    create_res = c.post(
        "/owner/listings",
        json={
            "title": "Legacy Photo Gallery",
            "transaction_type": "BUY",
            "property_type": "VILLA",
            "price_rupees": 9500000,
            "locality": "OMR",
            "city": "Chennai",
            "pincode": fresh_pincode(c),
            "latitude": 12.912,
            "longitude": 80.227,
            "images": [
                "https://res.cloudinary.com/test-cloud/image/upload/restamp/listings/1/photos/a.jpg",
                "https://res.cloudinary.com/test-cloud/image/upload/restamp/listings/1/photos/b.jpg",
            ],
        },
        headers=auth_header(token),
    )
    assert create_res.status_code == 201, create_res.text
    lid = create_res.json()["listing_id"]
    assert admin_verify(c, lid).status_code == 200
    _approve_listing_media(c, lid)

    body = c.get(f"/buyer/listings/{lid}").json()
    assert body["photo_count"] == 2
    assert [p["category"] for p in body["photos"]] == [None, None]
