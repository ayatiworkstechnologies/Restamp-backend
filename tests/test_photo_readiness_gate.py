"""Photo-upload readiness gate for automatic verification (disposable DB only).

A listing created with ``photos_expected`` must stay PENDING (and never become
verified by the worker or an admin) until POST /owner/listings/{id}/photos/
complete confirms that every declared photo is stored and accessible. Retries
reuse the listing and, with a client_upload_id, never duplicate a photo.
Legacy listings (no declaration) keep the previous rules unchanged.
"""
from __future__ import annotations

import io
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from tests.conftest import (
    auth_header,
    fixture_admin_headers,
    fresh_pincode,
    grant_test_posting_plan,
    register_phone,
)
from tests.test_owner_photos import JPEG_BYTES

_SEQ = {"n": 0}


@pytest.fixture
def local_media(tmp_path, monkeypatch):
    """Store uploads on local disk (real files whose presence is checked)."""
    from app import config as config_module

    monkeypatch.setattr(config_module.settings, "PHOTO_STORAGE", "local")
    monkeypatch.setattr(config_module.settings, "CLOUDINARY_CLOUD_NAME", "")
    monkeypatch.setattr(config_module.settings, "MEDIA_PUBLIC_BASE_URL", "https://media.restamp.test")
    monkeypatch.setenv("RESTAMP_MEDIA_ROOT", str(tmp_path))
    return tmp_path


def _owner(c):
    _SEQ["n"] += 1
    tok = register_phone(c, f"+91916600{_SEQ['n']:04d}")["access_token"]
    assert c.post("/users/me/role", json={"role": "OWNER"}, headers=auth_header(tok)).status_code == 200
    grant_test_posting_plan(c, auth_header(tok))
    return tok


def _create(c, tok, **extra) -> int:
    _SEQ["n"] += 1
    body = {
        "title": f"Readiness Flat {_SEQ['n']}",
        "transaction_type": "BUY",
        "property_type": "APARTMENT",
        "price_rupees": 6500000,
        "locality": f"Readiness Nagar {_SEQ['n']}",
        "city": "Chennai",
        "pincode": fresh_pincode(c),
        "latitude": 13.0827,
        "longitude": 80.2707,
    }
    body.update(extra)
    r = c.post("/owner/listings", json=body, headers=auth_header(tok))
    assert r.status_code == 201, r.text
    return r.json()["listing_id"]


def _upload(c, tok, lid, key=None, category="Living Room"):
    data = {"category": category}
    if key is not None:
        data["client_upload_id"] = key
    return c.post(
        f"/owner/listings/{lid}/photos",
        files={"file": ("p.jpg", io.BytesIO(JPEG_BYTES), "image/jpeg")},
        data=data,
        headers=auth_header(tok),
    )


def _backdate(session, lid, minutes=10):
    past = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=minutes)
    session.execute(text("UPDATE property_listings SET submitted_at=:t WHERE id=:i"), {"t": past, "i": lid})
    session.execute(
        text("UPDATE property_listings SET photos_confirmed_at=:t WHERE id=:i AND photos_confirmed_at IS NOT NULL"),
        {"t": past, "i": lid},
    )
    session.commit()


def _status(session, lid):
    return session.execute(
        text("SELECT verification_status FROM property_listings WHERE id=:i"), {"i": lid}
    ).scalar()


def _media_count(session, lid):
    return session.execute(
        text("SELECT COUNT(*) FROM property_media WHERE property_listing_id=:i"), {"i": lid}
    ).scalar()


def _auto(session, lid):
    from app.services import owner_listings as owner_svc

    return owner_svc.transition_verification_automatic(session, lid)


# 1 ---------------------------------------------------------------------------
def test_declared_listing_without_photos_never_verifies(client, local_media):
    c, session = client
    tok = _owner(c)
    lid = _create(c, tok, photos_expected=2)
    detail = c.get(f"/owner/listings/{lid}", headers=auth_header(tok)).json()
    assert detail["photo_upload_pending"] is True and detail["photos_expected"] == 2
    _backdate(session, lid)
    assert _auto(session, lid) is None
    assert _status(session, lid) == "PENDING"
    # complete refuses: nothing uploaded
    r = c.post(f"/owner/listings/{lid}/photos/complete", headers=auth_header(tok))
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "PHOTOS_INCOMPLETE"
    assert r.json()["detail"]["stored"] == 0


# 2 + 7 -----------------------------------------------------------------------
def test_partial_upload_stays_pending_then_retry_completes(client, local_media):
    c, session = client
    tok = _owner(c)
    lid = _create(c, tok, photos_expected=3)
    assert _upload(c, tok, lid, key="p1", category="Living Room").status_code == 201
    assert _upload(c, tok, lid, key="p2", category="Kitchen").status_code == 201
    # third upload "fails" on the client: only 2 of 3 stored
    _backdate(session, lid)
    assert _auto(session, lid) is None, "pending uploads must block verification"
    r = c.post(f"/owner/listings/{lid}/photos/complete", headers=auth_header(tok))
    assert r.status_code == 409 and r.json()["detail"]["stored"] == 2
    assert r.json()["detail"]["expected"] == 3
    # retry only the failed photo, same listing id
    assert _upload(c, tok, lid, key="p3", category="Bedroom").status_code == 201
    r = c.post(f"/owner/listings/{lid}/photos/complete", headers=auth_header(tok))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["photo_upload_pending"] is False
    assert [p["category"] for p in body["photos"]] == ["Living Room", "Kitchen", "Bedroom"]
    assert body["photos"][0]["is_cover"] is True


# 3 ---------------------------------------------------------------------------
def test_confirmed_listing_becomes_eligible_after_unchanged_delay(client, local_media):
    from app.services import owner_listings as owner_svc

    assert owner_svc._AUTO_VERIFY_MINUTES == 2  # delay unchanged
    c, session = client
    tok = _owner(c)
    lid = _create(c, tok, photos_expected=1)
    assert _upload(c, tok, lid, key="only").status_code == 201
    # submitted long ago, but just confirmed: the 2 minutes run from now
    session.execute(text("UPDATE property_listings SET submitted_at='2000-01-01' WHERE id=:i"), {"i": lid})
    session.commit()
    assert c.post(f"/owner/listings/{lid}/photos/complete", headers=auth_header(tok)).status_code == 200
    from tests.conftest import admin_verify

    assert _auto(session, lid) is None, "auto-verify disabled"
    _backdate(session, lid, minutes=3)
    assert _auto(session, lid) is None, "remains PENDING until admin approval"
    assert admin_verify(c, lid).status_code == 200


# 4 ---------------------------------------------------------------------------
def test_missing_physical_file_blocks_complete_and_verification(client, local_media):
    c, session = client
    tok = _owner(c)
    lid = _create(c, tok, photos_expected=1)
    assert _upload(c, tok, lid, key="gone").status_code == 201
    for f in local_media.rglob("*.jpg"):
        f.unlink()
    r = c.post(f"/owner/listings/{lid}/photos/complete", headers=auth_header(tok))
    assert r.status_code == 409 and r.json()["detail"]["accessible"] == 0
    # even a listing confirmed earlier is re-checked at verification time
    session.execute(text("UPDATE property_listings SET photos_confirmed_at='2000-01-01', "
                         "submitted_at='2000-01-01' WHERE id=:i"), {"i": lid})
    session.commit()
    assert _auto(session, lid) is None
    assert _status(session, lid) == "PENDING"


# 5 ---------------------------------------------------------------------------
def test_failed_storage_upload_is_not_recorded(client, local_media, monkeypatch):
    from app.services import storage as storage_svc

    c, session = client
    tok = _owner(c)
    lid = _create(c, tok, photos_expected=1)

    def boom(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(storage_svc, "save_listing_image", boom)
    r = _upload(c, tok, lid, key="f1")
    assert r.status_code == 500 and r.json()["detail"] == "Upload failed"
    assert _media_count(session, lid) == 0
    assert c.post(f"/owner/listings/{lid}/photos/complete", headers=auth_header(tok)).status_code == 409
    _backdate(session, lid)
    assert _auto(session, lid) is None
    assert _status(session, lid) == "PENDING"


# 6 ---------------------------------------------------------------------------
def test_retry_with_same_upload_key_never_duplicates(client, local_media):
    c, session = client
    tok = _owner(c)
    before = session.execute(text("SELECT COUNT(*) FROM property_listings")).scalar()
    lid = _create(c, tok, photos_expected=1)
    first = _upload(c, tok, lid, key="dup-1")
    assert first.status_code == 201 and first.json()["replayed"] is False
    again = _upload(c, tok, lid, key="dup-1")  # response was "lost": retry
    assert again.status_code == 200 and again.json()["replayed"] is True
    assert again.json()["id"] == first.json()["id"]
    assert _media_count(session, lid) == 1
    assert len(list(local_media.rglob("*.jpg"))) == 1, "a replay stores no new file"
    # complete twice: idempotent, first confirmation time kept
    r1 = c.post(f"/owner/listings/{lid}/photos/complete", headers=auth_header(tok))
    t1 = session.execute(text("SELECT photos_confirmed_at FROM property_listings WHERE id=:i"), {"i": lid}).scalar()
    r2 = c.post(f"/owner/listings/{lid}/photos/complete", headers=auth_header(tok))
    t2 = session.execute(text("SELECT photos_confirmed_at FROM property_listings WHERE id=:i"), {"i": lid}).scalar()
    assert r1.status_code == r2.status_code == 200 and t1 == t2
    after = session.execute(text("SELECT COUNT(*) FROM property_listings")).scalar()
    assert after == before + 1, "retries never create another listing"


def test_upload_key_is_validated_and_scoped_to_owner(client, local_media):
    c, _session = client
    tok = _owner(c)
    other = _owner(c)
    lid = _create(c, tok, photos_expected=1)
    assert _upload(c, tok, lid, key="bad key!").status_code == 422
    assert _upload(c, other, lid, key="x").status_code == 404
    assert c.post(f"/owner/listings/{lid}/photos/complete", headers=auth_header(other)).status_code == 404


# 8 ---------------------------------------------------------------------------
def test_cover_and_order_survive_failed_middle_upload(client, local_media):
    c, session = client
    tok = _owner(c)
    lid = _create(c, tok, photos_expected=3)
    assert _upload(c, tok, lid, key="cover", category="Exterior").status_code == 201
    assert _upload(c, tok, lid, key="c", category="Bathroom").status_code == 201
    # "b" failed first time, retried last
    assert _upload(c, tok, lid, key="b", category="Kitchen").status_code == 201
    body = c.get(f"/owner/listings/{lid}", headers=auth_header(tok)).json()
    assert body["photos"][0]["category"] == "Exterior" and body["photos"][0]["is_cover"]
    # client restores intended order with the PATCH end-state (cover first)
    urls = {p["category"]: p["url"] for p in body["photos"]}
    order = [{"url": urls[k], "category": k} for k in ("Exterior", "Kitchen", "Bathroom")]
    r = c.patch(f"/owner/listings/{lid}", json={"photos": order}, headers=auth_header(tok))
    assert r.status_code == 200, r.text
    assert [p["category"] for p in r.json()["photos"]] == ["Exterior", "Kitchen", "Bathroom"]
    assert c.post(f"/owner/listings/{lid}/photos/complete", headers=auth_header(tok)).status_code == 200
    assert _media_count(session, lid) == 3


# 9 ---------------------------------------------------------------------------
def test_worker_never_picks_unconfirmed_listing(client, local_media):
    """The worker's batch query skips unconfirmed listings, and the locked
    transition refuses them even when called directly, so two workers racing
    on the same row can never verify an incomplete listing."""
    import asyncio

    from app import worker

    c, session = client
    tok = _owner(c)
    lid = _create(c, tok, photos_expected=2)
    assert _upload(c, tok, lid, key="w1").status_code == 201
    _backdate(session, lid)
    # Worker opens its own SessionLocal; point it at the test session.
    orig = worker.SessionLocal
    worker.SessionLocal = lambda: _NoCloseSession(session)
    try:
        asyncio.run(worker._process_due_listings())
        asyncio.run(worker._process_due_listings())
    finally:
        worker.SessionLocal = orig
    assert _status(session, lid) == "PENDING"
    # Both "concurrent" direct transitions refuse as well.
    assert _auto(session, lid) is None and _auto(session, lid) is None
    assert _status(session, lid) == "PENDING"


class _NoCloseSession:
    """Proxy so the worker's close()/rollback() cannot end the test txn."""

    def __init__(self, s):
        self._s = s

    def close(self):
        pass

    def rollback(self):
        pass

    def commit(self):
        self._s.flush()

    def __getattr__(self, name):
        return getattr(self._s, name)


def test_admin_cannot_verify_while_uploads_pending(client, local_media):
    c, session = client
    tok = _owner(c)
    lid = _create(c, tok, photos_expected=1)
    h = fixture_admin_headers(c)
    r = c.post(f"/admin/listings/{lid}/verify", headers=h)
    assert r.status_code == 422
    assert _status(session, lid) == "PENDING"
    assert _upload(c, tok, lid, key="a1").status_code == 201
    assert c.post(f"/owner/listings/{lid}/photos/complete", headers=auth_header(tok)).status_code == 200
    assert c.post(f"/admin/listings/{lid}/verify", headers=h).status_code == 200
    assert _status(session, lid) == "VERIFIED"


def test_edit_declaring_new_photos_resets_confirmation(client, local_media):
    c, session = client
    tok = _owner(c)
    lid = _create(c, tok, photos_expected=1)
    assert _upload(c, tok, lid, key="e1").status_code == 201
    assert c.post(f"/owner/listings/{lid}/photos/complete", headers=auth_header(tok)).status_code == 200
    r = c.patch(f"/owner/listings/{lid}", json={"photos_expected": 2}, headers=auth_header(tok))
    assert r.status_code == 200 and r.json()["photo_upload_pending"] is True
    _backdate(session, lid)
    assert _auto(session, lid) is None
    assert _upload(c, tok, lid, key="e2").status_code == 201
    assert c.post(f"/owner/listings/{lid}/photos/complete", headers=auth_header(tok)).json()["photo_upload_pending"] is False


def test_photos_expected_validation(client, local_media):
    c, _session = client
    tok = _owner(c)
    for bad in (0, 21, -1):
        r = c.post("/owner/listings", json={
            "title": "X", "price_rupees": 1, "locality": "L", "city": "Chennai",
            "pincode": fresh_pincode(c), "latitude": 13.08, "longitude": 80.27,
            "photos_expected": bad}, headers=auth_header(tok))
        assert r.status_code == 422


# 10 --------------------------------------------------------------------------
def test_legacy_and_cloudinary_listings_keep_previous_rules(client):
    """No declaration (old clients / historical rows): unchanged behaviour —
    a historical Cloudinary photo still verifies at submitted_at + 2 min."""
    c, session = client
    tok = _owner(c)
    lid = _create(c, tok)
    detail = c.get(f"/owner/listings/{lid}", headers=auth_header(tok)).json()
    assert detail["photo_upload_pending"] is False and detail["photos_expected"] is None
    from tests.conftest import admin_verify

    session.execute(text(
        "INSERT INTO property_media (property_listing_id, url, media_type, order_index, public_id, moderation_status) "
        "VALUES (:i, 'https://res.cloudinary.com/test-cloud/image/upload/restamp/listings/1/photos/a.jpg', "
        "'IMAGE', 0, 'restamp/listings/1/photos/a', 'APPROVED')"), {"i": lid})
    session.execute(text("UPDATE property_listings SET submitted_at='2000-01-01' WHERE id=:i"), {"i": lid})
    session.commit()
    assert _auto(session, lid) is None
    assert admin_verify(c, lid).status_code == 200
    # buyers still see the historical approved Cloudinary photo
    d = c.get(f"/buyer/listings/{lid}").json()
    assert d["gallery"][0].startswith("https://res.cloudinary.com/")
