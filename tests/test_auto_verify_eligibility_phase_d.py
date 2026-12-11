"""Phase D regression: automatic verification eligibility enforcement."""
from sqlalchemy import text

from tests.conftest import auth_header, fresh_pincode, grant_test_posting_plan, register_phone

_SEQ = {"n": 0}


def _create_base(c, token):
    _SEQ["n"] += 1
    res = c.post(
        "/owner/listings",
        json={
            "title": f"Auto Gate Flat {_SEQ['n']}",
            "transaction_type": "BUY",
            "property_type": "APARTMENT",
            "price_rupees": 5500000,
            "locality": f"Eligibility Nagar {_SEQ['n']}",
            "city": "Chennai",
            "pincode": fresh_pincode(c),
            "latitude": 13.0827,
            "longitude": 80.2707,
        },
        headers=auth_header(token),
    )
    assert res.status_code == 201, res.text
    return res.json()["listing_id"]


def _owner(c):
    _SEQ["n"] += 1
    out = register_phone(c, f"+91917700{_SEQ['n']:04d}")
    token = out["access_token"]
    assert c.post("/users/me/role", json={"role": "OWNER"}, headers=auth_header(token)).status_code == 200
    grant_test_posting_plan(c, auth_header(token))
    return token


def test_auto_verify_blocks_missing_photos_local_uris_and_missing_coords(client):
    from app.services import owner_listings as owner_svc

    c, session = client
    token = _owner(c)

    # 1. Listing without any photos must NOT auto-verify
    no_photo_lid = _create_base(c, token)
    session.execute(text("UPDATE property_listings SET submitted_at='2000-01-01' WHERE id=:i"), {"i": no_photo_lid})
    session.commit()
    assert owner_svc.transition_verification_automatic(session, no_photo_lid) is None
    assert session.execute(text("SELECT verification_status FROM property_listings WHERE id=:i"), {"i": no_photo_lid}).scalar() == "PENDING"

    # 2. Listing with un-uploaded local file:// URI must NOT auto-verify
    local_uri_lid = _create_base(c, token)
    session.execute(
        text(
            "INSERT INTO property_media (property_listing_id, url, media_type, order_index) "
            "VALUES (:i, 'file:///var/mobile/incomplete.jpg', 'IMAGE', 0)"
        ),
        {"i": local_uri_lid},
    )
    session.execute(text("UPDATE property_listings SET submitted_at='2000-01-01' WHERE id=:i"), {"i": local_uri_lid})
    session.commit()
    assert owner_svc.transition_verification_automatic(session, local_uri_lid) is None
    assert session.execute(text("SELECT verification_status FROM property_listings WHERE id=:i"), {"i": local_uri_lid}).scalar() == "PENDING"

    # 3. Listing with missing coordinates must NOT auto-verify even if it has a valid photo
    no_coord_lid = _create_base(c, token)
    session.execute(
        text(
            "INSERT INTO property_media (property_listing_id, url, media_type, order_index) "
            "VALUES (:i, 'https://res.cloudinary.com/test-cloud/image/upload/restamp/listings/1/photos/ok.jpg', 'IMAGE', 0)"
        ),
        {"i": no_coord_lid},
    )
    session.execute(
        text(
            "UPDATE physical_properties pp JOIN property_listings pl ON pl.physical_property_id = pp.id "
            "SET pp.latitude = NULL, pp.longitude = NULL WHERE pl.id=:i"
        ),
        {"i": no_coord_lid},
    )
    session.execute(text("UPDATE property_listings SET submitted_at='2000-01-01' WHERE id=:i"), {"i": no_coord_lid})
    session.commit()
    assert owner_svc.transition_verification_automatic(session, no_coord_lid) is None
    assert session.execute(text("SELECT verification_status FROM property_listings WHERE id=:i"), {"i": no_coord_lid}).scalar() == "PENDING"

    # 4. Complete listing with valid photo + coords + fields auto-verifies
    good_lid = _create_base(c, token)
    session.execute(
        text(
            "INSERT INTO property_media (property_listing_id, url, media_type, order_index) "
            "VALUES (:i, 'https://res.cloudinary.com/test-cloud/image/upload/restamp/listings/1/photos/ok.jpg', 'IMAGE', 0)"
        ),
        {"i": good_lid},
    )
    session.execute(text("UPDATE property_listings SET submitted_at='2000-01-01' WHERE id=:i"), {"i": good_lid})
    session.commit()
    from tests.conftest import admin_verify

    res = owner_svc.transition_verification_automatic(session, good_lid)
    assert res is None
    assert admin_verify(c, good_lid).status_code == 200


def test_auto_verify_blocks_missing_local_disk_photo_in_local_mode(client, tmp_path, monkeypatch):
    from app import config as config_module
    from app.services import owner_listings as owner_svc

    monkeypatch.setattr(config_module.settings, "PHOTO_STORAGE", "local")
    monkeypatch.setattr(config_module.settings, "MEDIA_PUBLIC_BASE_URL", "https://media.restamp.test")
    monkeypatch.setenv("RESTAMP_MEDIA_ROOT", str(tmp_path))

    c, session = client
    token = _owner(c)
    lid = _create_base(c, token)
    missing_url = f"https://media.restamp.test/media/{lid}/0123456789abcdef0123456789abcdef.png"
    session.execute(
        text(
            "INSERT INTO property_media (property_listing_id, url, media_type, order_index) "
            "VALUES (:i, :u, 'IMAGE', 0)"
        ),
        {"i": lid, "u": missing_url},
    )
    session.execute(text("UPDATE property_listings SET submitted_at='2000-01-01' WHERE id=:i"), {"i": lid})
    session.commit()

    # File is missing on disk -> must stay PENDING
    assert owner_svc.transition_verification_automatic(session, lid) is None
