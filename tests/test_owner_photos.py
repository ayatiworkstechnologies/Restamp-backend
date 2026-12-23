"""Tests for POST /owner/listings/{id}/photos using local filesystem storage.

Every test runs against a per-test temp RESTAMP_MEDIA_ROOT directory (never
production storage and never Cloudinary). DB rows roll back via the shared
fixture. Preserves auth, ownership, MIME/extension/signature validation,
1 MB / HTTP 413 boundary, orphan cleanup, and PENDING moderation assertions.
"""
import base64
import io
import os
import re

import pytest
from sqlalchemy import text
from tests.conftest import grant_posting_plan_for_user, auth_header, fresh_pincode

LOCAL_BASE = "https://api.restamp.in"
_LOCAL_URL_RE = re.compile(rf"^{re.escape(LOCAL_BASE)}/media/(\d+)/([0-9a-f]{{32}})\.(jpg|png|webp)$")

# Retained solely for sibling historical compatibility test files that import
# `_mock_cloud` (e.g. test_local_photo_storage.py mixed-gallery delete tests).
# No test inside test_owner_photos.py calls this helper or uses Cloudinary.
FAKE_URL = "https://res.cloudinary.com/demo/image/upload/restamp/listings/1/photos/abc123.png"
FAKE_PUBLIC_ID = "restamp/listings/1/photos/abc123"


def _mock_cloud(monkeypatch, calls, fail_with=None):
    """Legacy Cloudinary mock helper exported for sibling historical tests."""
    from app import config as config_module
    from app.services import photo_storage as photo_svc

    monkeypatch.setattr(config_module.settings, "CLOUDINARY_CLOUD_NAME", "test-cloud")

    def fake_upload(listing_id, data, extension, mime_type):
        calls.append(("upload", listing_id, len(data), extension, mime_type))
        if fail_with is not None:
            raise fail_with
        return FAKE_URL, FAKE_PUBLIC_ID, len(data)

    def fake_destroy(public_id):
        calls.append(("destroy", public_id))

    def fake_destroy_result(public_id):
        calls.append(("destroy", public_id))
        return True, None

    monkeypatch.setattr(photo_svc, "upload_listing_image", fake_upload)
    monkeypatch.setattr(photo_svc, "delete_uploaded_image", fake_destroy)
    monkeypatch.setattr(photo_svc, "delete_uploaded_image_result", fake_destroy_result)

PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)


def jpeg_bytes(width: int = 1, height: int = 1, pad: int = 128) -> bytes:
    """Minimal structurally valid JPEG (SOI, JFIF APP0, SOF0 carrying the
    frame size, SOS, filler scan bytes, EOI): enough for magic-byte sniffing and the
    header dimension check; never decoded."""
    return (
        b"\xff\xd8"
        + b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
        + b"\xff\xc0\x00\x0b\x08" + height.to_bytes(2, "big") + width.to_bytes(2, "big")
        + b"\x01\x01\x11\x00"
        + b"\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00"  # SOS (1 component)
        + b"0" * pad + b"\xff\xd9"
    )


JPEG_BYTES = jpeg_bytes()


def _disk_files(root) -> list[str]:
    found = []
    for dirpath, _dirs, filenames in os.walk(root):
        for fn in filenames:
            found.append(os.path.join(dirpath, fn))
    return sorted(found)


def _path_for(root, url: str) -> str:
    rel = url[len(f"{LOCAL_BASE}/media/"):]
    return os.path.join(str(root), "listings", *rel.split("/"))


@pytest.fixture
def local_storage(monkeypatch, tmp_path):
    """Force isolated local filesystem photo storage for a single test."""
    from app import config as config_module

    monkeypatch.setattr(config_module.settings, "PHOTO_STORAGE", "local")
    monkeypatch.setattr(config_module.settings, "MEDIA_PUBLIC_BASE_URL", LOCAL_BASE)
    monkeypatch.setattr(config_module.settings, "CLOUDINARY_CLOUD_NAME", "")
    monkeypatch.setenv("RESTAMP_MEDIA_ROOT", str(tmp_path))
    return tmp_path


def _setup_owner(c, session, phone: str, role: str = "OWNER") -> str:
    """Create a user directly (no OTP flow dependency) and return a JWT."""
    from app.security import create_access_token

    uid = session.execute(text(
        "INSERT INTO users (display_name) VALUES (:n)"), {"n": f"Photo User {phone}"}
    ).lastrowid
    session.execute(text(
        "INSERT INTO auth_identities (user_id, provider, provider_identifier) "
        "VALUES (:u, 'phone', :p)"), {"u": uid, "p": phone})
    session.execute(text(
        "INSERT INTO user_current_role (user_id, role) VALUES (:u, :r)"),
        {"u": uid, "r": role})
    session.commit()
    if role != "BUYER":
        session.execute(text(
            "UPDATE user_current_role SET role=:r WHERE user_id=:u"),
            {"u": uid, "r": role})
        session.execute(text(
            "INSERT INTO role_history (user_id, role) VALUES (:u, :r)"),
            {"u": uid, "r": role})
        session.commit()
    if role in ("OWNER", "BROKER"):
        grant_posting_plan_for_user(session, uid, role)  # real paid plan
    token, _ = create_access_token(uid, role)
    return token


def _create_listing(c, token: str, title: str, **extra) -> int:
    payload = {
        "title": title, "transaction_type": "RENT", "property_type": "APARTMENT",
        "price_rupees": 25000, "price_period": "MONTHLY",
        "locality": "Photo Nagar", "city": "Chennai", "pincode": fresh_pincode(c),
        **extra,
    }
    r = c.post("/owner/listings", json={"latitude": 13.0827, "longitude": 80.2707, **payload}, headers=auth_header(token))
    assert r.status_code == 201, r.text
    return r.json()["listing_id"]


def _upload(c, token, listing_id, content: bytes, filename: str, mime: str, category="Living Room"):
    return c.post(
        f"/owner/listings/{listing_id}/photos",
        files={"file": (filename, io.BytesIO(content), mime)},
        data={"category": category},
        headers=auth_header(token),
    )


def test_upload_succeeds_and_persists_all_metadata(client, local_storage):
    c, session = client
    token = _setup_owner(c, session, "+919876543301")
    lid = _create_listing(c, token, "Photo Full Flat")
    r = _upload(c, token, lid, PNG_1PX, "a.png", "image/png", "Bedroom")
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["category"] == "Bedroom"
    assert body["mime_type"] == "image/png"
    assert body["byte_size"] == len(PNG_1PX)
    assert body["order_index"] == 0 and body["is_cover"] is True
    assert body["moderation_status"] == "PENDING"
    m = _LOCAL_URL_RE.match(body["url"])
    assert m and int(m.group(1)) == lid and m.group(3) == "png"
    path = _path_for(local_storage, body["url"])
    assert os.path.isfile(path)
    with open(path, "rb") as fh:
        assert fh.read() == PNG_1PX
    assert _disk_files(local_storage) == [path]

    owner_id = session.execute(text(
        "SELECT user_id FROM property_listings WHERE id=:i"), {"i": lid}).fetchone()[0]
    row = session.execute(text(
        "SELECT url, category, mime_type, byte_size, order_index, media_type, uploaded_by, public_id, moderation_status "
        "FROM property_media WHERE property_listing_id=:i"), {"i": lid}).fetchone()
    assert tuple(row) == (
        body["url"], "Bedroom", "image/png", len(PNG_1PX), 0, "IMAGE",
        owner_id, f"local:{lid}/{m.group(2)}.png", "PENDING",
    )


def test_first_photo_is_cover_second_is_not(client, local_storage):
    c, session = client
    token = _setup_owner(c, session, "+919876543302")
    lid = _create_listing(c, token, "Photo Order Flat")
    first = _upload(c, token, lid, PNG_1PX, "a.png", "image/png", "Living Room").json()
    second = _upload(c, token, lid, JPEG_BYTES, "b.jpg", "image/jpeg", "Kitchen").json()
    assert (first["order_index"], first["is_cover"]) == (0, True)
    assert (second["order_index"], second["is_cover"]) == (1, False)
    detail = c.get(f"/owner/listings/{lid}", headers=auth_header(token)).json()
    assert detail["cover_image_url"] == first["url"]
    assert [p["url"] for p in detail["photos"]] == [first["url"], second["url"]]


def test_upload_appends_after_existing_url_media(client, local_storage):
    c, session = client
    token = _setup_owner(c, session, "+919876543303")
    lid = _create_listing(c, token, "Photo Append Flat",
                          images=["https://t.test/cover.jpg"])
    body = _upload(c, token, lid, PNG_1PX, "a.png", "image/png", "Balcony").json()
    assert (body["order_index"], body["is_cover"]) == (1, False)
    detail = c.get(f"/owner/listings/{lid}", headers=auth_header(token)).json()
    assert detail["cover_image_url"] == "https://t.test/cover.jpg"


def test_unsupported_mime_rejected(client, local_storage):
    c, session = client
    token = _setup_owner(c, session, "+919876543304")
    lid = _create_listing(c, token, "Photo Mime Flat")
    r = _upload(c, token, lid, b"GIF89a", "a.gif", "image/gif")
    assert r.status_code == 422, r.text
    assert _disk_files(local_storage) == []


def test_mismatched_extension_rejected(client, local_storage):
    c, session = client
    token = _setup_owner(c, session, "+919876543305")
    lid = _create_listing(c, token, "Photo Ext Flat")
    r = _upload(c, token, lid, PNG_1PX, "evil.exe", "image/png")
    assert r.status_code == 422, r.text
    r = _upload(c, token, lid, PNG_1PX, "a.png", "image/jpeg")
    assert r.status_code == 422, r.text
    assert _disk_files(local_storage) == []


def test_oversized_file_rejected(client, local_storage):
    c, session = client
    token = _setup_owner(c, session, "+919876543306")
    lid = _create_listing(c, token, "Photo Big Flat")
    before = session.execute(text(
        "SELECT COUNT(*) FROM property_media WHERE property_listing_id=:i"), {"i": lid}).fetchone()[0]
    r = _upload(c, token, lid, b"0" * (1 * 1024 * 1024 + 1), "big.jpg", "image/jpeg")
    assert r.status_code == 413, r.text
    assert "1 MB" in r.json()["detail"]
    after = session.execute(text(
        "SELECT COUNT(*) FROM property_media WHERE property_listing_id=:i"), {"i": lid}).fetchone()[0]
    assert after == before
    assert _disk_files(local_storage) == []

    # Boundary: exactly 1 MB (1,048,576 bytes) must be accepted.
    exact_1mb = jpeg_bytes(pad=1 * 1024 * 1024 - len(jpeg_bytes(pad=0)))
    assert len(exact_1mb) == 1 * 1024 * 1024
    r_exact = _upload(c, token, lid, exact_1mb, "exact.jpg", "image/jpeg")
    assert r_exact.status_code == 201, r_exact.text
    assert r_exact.json()["moderation_status"] == "PENDING"
    assert session.execute(text(
        "SELECT COUNT(*) FROM property_media WHERE property_listing_id=:i"), {"i": lid}).fetchone()[0] == before + 1
    assert len(_disk_files(local_storage)) == 1


def test_empty_file_rejected(client, local_storage):
    c, session = client
    token = _setup_owner(c, session, "+919876543307")
    lid = _create_listing(c, token, "Photo Empty Flat")
    r = _upload(c, token, lid, b"", "empty.jpg", "image/jpeg")
    assert r.status_code == 422, r.text
    assert _disk_files(local_storage) == []


def test_invalid_category_rejected(client, local_storage):
    c, session = client
    token = _setup_owner(c, session, "+919876543308")
    lid = _create_listing(c, token, "Photo Cat Flat")
    r = _upload(c, token, lid, PNG_1PX, "a.png", "image/png", "Sauna")
    assert r.status_code == 422, r.text
    assert _disk_files(local_storage) == []


def test_unauthenticated_is_401(client, local_storage):
    c, _ = client
    r = c.post("/owner/listings/1/photos",
               files={"file": ("a.png", io.BytesIO(PNG_1PX), "image/png")},
               data={"category": "Living Room"})
    assert r.status_code == 401, r.text
    assert _disk_files(local_storage) == []


def test_buyer_is_403(client, local_storage):
    c, session = client
    buyer_token = _setup_owner(c, session, "+919876543309", role="BUYER")
    owner_token = _setup_owner(c, session, "+919876543310")
    lid = _create_listing(c, owner_token, "Photo Buyer Flat")
    r = _upload(c, buyer_token, lid, PNG_1PX, "a.png", "image/png")
    assert r.status_code == 403, r.text
    assert _disk_files(local_storage) == []


def test_cross_owner_is_404_and_writes_no_file(client, local_storage):
    c, session = client
    token_a = _setup_owner(c, session, "+919876543311")
    token_b = _setup_owner(c, session, "+919876543312")
    lid = _create_listing(c, token_a, "Photo Private Flat")
    before = session.execute(text("SELECT COUNT(*) FROM property_media")).fetchone()[0]
    r = _upload(c, token_b, lid, PNG_1PX, "a.png", "image/png")
    assert r.status_code == 404, r.text
    after = session.execute(text("SELECT COUNT(*) FROM property_media")).fetchone()[0]
    assert after == before
    assert _disk_files(local_storage) == []


def test_db_failure_cleans_up_local_file_orphan(client, local_storage, monkeypatch):
    c, session = client
    token = _setup_owner(c, session, "+919876543313")
    lid = _create_listing(c, token, "Photo Orphan Flat")
    before = session.execute(text("SELECT COUNT(*) FROM property_media")).fetchone()[0]
    from app.services import owner_listings as svc
    monkeypatch.setattr(svc, "add_listing_photo",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    r = _upload(c, token, lid, PNG_1PX, "a.png", "image/png")
    assert r.status_code == 500, r.text
    after = session.execute(text("SELECT COUNT(*) FROM property_media")).fetchone()[0]
    assert after == before
    assert _disk_files(local_storage) == []


def test_storage_failure_creates_no_row(client, local_storage, monkeypatch):
    c, session = client
    token = _setup_owner(c, session, "+919876543314")
    lid = _create_listing(c, token, "Photo StoreFail Flat")
    before = session.execute(text(
        "SELECT COUNT(*) FROM property_media WHERE property_listing_id=:i"),
        {"i": lid}).fetchone()[0]
    from app.services import storage as storage_svc
    monkeypatch.setattr(storage_svc, "save_listing_image",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    r = _upload(c, token, lid, PNG_1PX, "a.png", "image/png")
    assert r.status_code == 500, r.text
    after = session.execute(text(
        "SELECT COUNT(*) FROM property_media WHERE property_listing_id=:i"),
        {"i": lid}).fetchone()[0]
    assert after == before
    assert _disk_files(local_storage) == []


def test_unconfigured_storage_falls_back_to_local(client, monkeypatch, tmp_path):
    """Empty CLOUDINARY_CLOUD_NAME uses local-media storage (201 with /media URL and 'local:' public_id)."""
    from app import config as config_module
    monkeypatch.setattr(config_module.settings, "CLOUDINARY_CLOUD_NAME", "")
    monkeypatch.setenv("RESTAMP_MEDIA_ROOT", str(tmp_path))
    c, session = client
    token = _setup_owner(c, session, "+919876543317")
    lid = _create_listing(c, token, "Photo Unconfigured Flat")
    before = session.execute(text(
        "SELECT COUNT(*) FROM property_media WHERE property_listing_id=:i"),
        {"i": lid}).fetchone()[0]
    r = _upload(c, token, lid, PNG_1PX, "a.png", "image/png")
    assert r.status_code == 201, r.text
    assert "/media/" in r.json()["url"]
    after = session.execute(text(
        "SELECT COUNT(*) FROM property_media WHERE property_listing_id=:i"),
        {"i": lid}).fetchone()[0]
    assert after == before + 1
    public_id = session.execute(text(
        "SELECT public_id FROM property_media WHERE property_listing_id=:i"),
        {"i": lid}).fetchone()[0]
    assert public_id.startswith("local:")


def test_existing_listing_data_intact(client, local_storage):
    c, session = client
    token = _setup_owner(c, session, "+919876543315")
    lid = _create_listing(c, token, "Photo Intact Flat",
                          description="Keep me",
                          rent_terms={"lock_in_months": 12},
                          amenities=["Gym"])
    r = _upload(c, token, lid, PNG_1PX, "a.png", "image/png", "Exterior")
    assert r.status_code == 201, r.text
    card = c.get(f"/owner/listings/{lid}", headers=auth_header(token)).json()
    assert card["description"] == "Keep me"
    assert card["rent_terms"]["lock_in_months"] == 12
    assert card["amenities"] == ["Gym"]
    assert card["verification_status"] == "PENDING"


def test_local_media_url_uses_configured_public_base(client, local_storage):
    c, session = client
    token = _setup_owner(c, session, "+919876543316")
    lid = _create_listing(c, token, "Photo Url Flat")
    r = _upload(c, token, lid, PNG_1PX, "a.png", "image/png", "Exterior")
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["url"].startswith(f"{LOCAL_BASE}/media/{lid}/")
    assert "localhost" not in body["url"] and "127.0.0.1" not in body["url"]
    assert body["moderation_status"] == "PENDING"
    public_id = session.execute(text(
        "SELECT public_id FROM property_media WHERE id=:i"), {"i": body["id"]}).fetchone()[0]
    assert public_id.startswith(f"local:{lid}/")
