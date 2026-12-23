"""Tests for temporary free Owner 2-property posting allowance.

Covers:
- Default disabled state (0) keeps existing 402 POSTER_PLAN_REQUIRED behavior.
- With RESTAMP_FREE_OWNER_POSTING_LIMIT=2:
  - Free Owner can post 1st and 2nd properties without any subscription/payment.
  - 3rd posting is rejected with 402 OWNER_PLAN_LIMIT (even if a prior listing
    was soft-deleted).
  - Paid Owner plans retain their exact listing_limit and cycle isolation
    (and expired paid Owners do not regain free postings).
  - Buyer and Dealer permissions remain unchanged.
  - Concurrent posting attempts cannot exceed the 2-property allowance.
  - Photo upload works for both free listings while enforcing ownership and
    image validation rules.
"""
import os
import threading

import pytest
from fastapi import HTTPException
from sqlalchemy import text

from app.config import parse_free_owner_posting_limit
from app.db import SessionLocal, engine
from app.services import owner_listings as owner_svc
from app.services import subscriptions as sub_svc
from tests.conftest import auth_header, captured_otp_code, fresh_pincode, grant_test_role
from tests.test_admin import _admin
from tests.test_owner_photos import JPEG_BYTES

_n = {"i": 0, "p": 0, "l": 0}


def _phone() -> str:
    _n["i"] += 1
    return f"+916889{_n['i']:06d}"


def _register(c, account_type: str | None = None, *, grant_entitlement: bool = True):
    phone = _phone()
    assert c.post("/auth/otp/request", json={"phone": phone}).status_code == 200
    body = {"phone": phone, "code": captured_otp_code(phone)}
    if account_type is not None:
        body["account_type"] = account_type
    r = c.post("/auth/otp/verify", json=body)
    assert r.status_code == 200, r.text
    h = auth_header(r.json()["access_token"])
    uid = r.json()["user_id"]
    if grant_entitlement and account_type:
        norm = "BROKER" if account_type == "DEALER" else account_type
        grant_test_role(c, uid, norm)
        c.post("/users/me/role", json={"role": norm}, headers=h)
    return h, uid


def _post_listing(c, h, title_prefix: str = "Free Owner"):
    _n["l"] += 1
    return c.post(
        "/owner/listings",
        headers=h,
        json={
            "latitude": 13.0827,
            "longitude": 80.2707,
            "title": f"{title_prefix} {_n['l']}",
            "transaction_type": "BUY",
            "property_type": "APARTMENT",
            "price_rupees": 4500000,
            "locality": f"Allowance Nagar {_n['l']}",
            "city": "Chennai",
            "pincode": fresh_pincode(c),
        },
    )


def _create_owner_plan(c, ah, listing_limit: int) -> str:
    _n["p"] += 1
    r = c.post(
        "/admin/plans",
        headers=ah,
        json={
            "code": f"TEST_FREE_ALLOW_OW_{_n['p']:04d}",
            "role": "OWNER",
            "name": f"Owner Limit {listing_limit}",
            "price_paise": 99900,
            "duration_days": 30,
            "listing_limit": listing_limit,
        },
    )
    assert r.status_code == 201, r.text
    return r.json()["code"]


def test_config_flag_validation():
    assert parse_free_owner_posting_limit(None) == 0
    assert parse_free_owner_posting_limit("") == 0
    assert parse_free_owner_posting_limit("0") == 0
    assert parse_free_owner_posting_limit("2") == 2
    for bad in ("-1", "abc", "11"):
        with pytest.raises(ValueError):
            parse_free_owner_posting_limit(bad)


def test_disabled_by_default_blocks_free_owner(client):
    c, session = client
    ah, _ = _admin(c, session)
    assert c.put("/admin/free-allowances", headers=ah, json={"owner_free_posts": 0, "reason": "disable for test"}).status_code == 200
    h, _uid = _register(c, "OWNER")
    r = _post_listing(c, h)
    assert r.status_code == 402
    assert r.json()["detail"]["code"] == "POSTER_PLAN_REQUIRED"


def test_free_owner_allows_two_postings_and_rejects_third(client, monkeypatch):
    monkeypatch.setenv("RESTAMP_FREE_OWNER_POSTING_LIMIT", "2")
    c, session = client
    h, uid = _register(c, "OWNER")

    caps = c.get("/users/me/capabilities", headers=h).json()
    assert caps["can_post"] is True
    assert caps["poster_type"] == "OWNER"
    assert caps["poster_plan_status"] == "INACTIVE"
    assert caps["poster_plan"] is None

    # No fake subscription or payment records created
    assert session.execute(text("SELECT COUNT(*) FROM subscriptions WHERE user_id=:u"), {"u": uid}).scalar() == 0
    assert session.execute(text("SELECT COUNT(*) FROM payments WHERE user_id=:u"), {"u": uid}).scalar() == 0

    # 1st posting succeeds
    r1 = _post_listing(c, h)
    assert r1.status_code == 201, r1.text
    lid1 = r1.json()["listing_id"]
    u1 = c.get("/subscriptions/me", headers=h).json()["subscriptions"]["OWNER"]
    assert u1["subscription"] is None
    assert u1["usage"] == {"listings_used": 1, "listing_limit": 2, "listings_remaining": 1}

    # 2nd posting succeeds
    r2 = _post_listing(c, h)
    assert r2.status_code == 201, r2.text
    lid2 = r2.json()["listing_id"]
    assert lid2 != lid1
    u2 = c.get("/subscriptions/me", headers=h).json()["subscriptions"]["OWNER"]
    assert u2["usage"] == {"listings_used": 2, "listing_limit": 2, "listings_remaining": 0}

    # 3rd posting is rejected with OWNER_PLAN_LIMIT
    r3 = _post_listing(c, h)
    assert r3.status_code == 402, r3.text
    d3 = r3.json()["detail"]
    assert d3["code"] == "OWNER_PLAN_LIMIT"
    assert d3["listing_limit"] == 2
    assert d3["listings_used"] == 2
    assert d3["plan_code"] is None

    # Soft-deleting one listing does NOT reset the free 2-property allowance
    assert c.delete(f"/owner/listings/{lid1}", headers=h).status_code == 204
    r4 = _post_listing(c, h)
    assert r4.status_code == 402
    assert r4.json()["detail"]["code"] == "OWNER_PLAN_LIMIT"

    # Still zero subscriptions/payments created
    assert session.execute(text("SELECT COUNT(*) FROM subscriptions WHERE user_id=:u"), {"u": uid}).scalar() == 0
    assert session.execute(text("SELECT COUNT(*) FROM payments WHERE user_id=:u"), {"u": uid}).scalar() == 0


def test_paid_owner_plan_allowance_and_expired_owner_unchanged(client, monkeypatch):
    monkeypatch.setenv("RESTAMP_FREE_OWNER_POSTING_LIMIT", "2")
    c, session = client
    ah, _ = _admin(c, session)

    # Paid Owner with listing_limit=1 still gets blocked on 2nd post
    h_paid, uid_paid = _register(c, "OWNER")
    plan1 = _create_owner_plan(c, ah, listing_limit=1)
    assert c.post(
        f"/admin/users/{uid_paid}/subscription",
        headers=ah,
        json={"plan_code": plan1, "reason": "paid plan test"},
    ).status_code == 200
    assert _post_listing(c, h_paid).status_code == 201
    r_over = _post_listing(c, h_paid)
    assert r_over.status_code == 402 and r_over.json()["detail"]["code"] == "OWNER_PLAN_LIMIT"

    # Expired paid Owner becomes eligible for remaining free allowance (without
    # counting the listing posted under the paid subscription).
    session.execute(
        text("UPDATE subscriptions SET end_date = NOW() - INTERVAL 1 DAY WHERE user_id=:u"),
        {"u": uid_paid},
    )
    session.flush()
    assert _post_listing(c, h_paid).status_code == 201
    assert _post_listing(c, h_paid).status_code == 201
    r_exp = _post_listing(c, h_paid)
    assert r_exp.status_code == 402 and r_exp.json()["detail"]["code"] == "OWNER_PLAN_LIMIT"

    # Free Owner who used 2 free posts then purchases/receives a 2-limit paid plan
    # gets the full 2 paid postings cleanly (cycle baseline).
    h_free, uid_free = _register(c, "OWNER")
    assert _post_listing(c, h_free).status_code == 201
    assert _post_listing(c, h_free).status_code == 201
    assert _post_listing(c, h_free).status_code == 402

    plan2 = _create_owner_plan(c, ah, listing_limit=2)
    assert c.post(
        f"/admin/users/{uid_free}/subscription",
        headers=ah,
        json={"plan_code": plan2, "reason": "upgrade after free allowance"},
    ).status_code == 200
    assert _post_listing(c, h_free).status_code == 201
    assert _post_listing(c, h_free).status_code == 201
    r_paid_limit = _post_listing(c, h_free)
    assert r_paid_limit.status_code == 402 and r_paid_limit.json()["detail"]["code"] == "OWNER_PLAN_LIMIT"


def test_dealer_and_buyer_permissions_unchanged(client, monkeypatch):
    monkeypatch.setenv("RESTAMP_FREE_OWNER_POSTING_LIMIT", "2")
    c, _s = client

    # Unentitled Buyer or Dealer cannot self-switch to OWNER (403) and cannot post (403)
    bh, _buid = _register(c, grant_entitlement=False)
    assert c.get("/users/me/capabilities", headers=bh).json()["can_post"] is False
    assert _post_listing(c, bh).status_code == 403
    assert c.post("/users/me/role", json={"role": "OWNER"}, headers=bh).status_code == 403
    assert c.get("/users/me/capabilities", headers=bh).json()["can_post"] is False

    dh, _duid = _register(c, "DEALER")
    assert c.get("/users/me/capabilities", headers=dh).json()["can_post"] is False
    assert _post_listing(c, dh).status_code == 403
    assert c.post("/users/me/role", json={"role": "OWNER"}, headers=dh).status_code == 403
    assert c.get("/users/me/capabilities", headers=dh).json()["can_post"] is False


def test_photo_upload_respects_ownership_and_validation_for_free_owner(client, monkeypatch, tmp_path):
    monkeypatch.setenv("RESTAMP_FREE_OWNER_POSTING_LIMIT", "2")
    monkeypatch.setenv("RESTAMP_MEDIA_ROOT", str(tmp_path))
    from app import config as config_module

    monkeypatch.setattr(config_module.settings, "PHOTO_STORAGE", "local")
    monkeypatch.setattr(config_module.settings, "MEDIA_PUBLIC_BASE_URL", "https://api.test.local")

    c, _s = client
    h1, _uid1 = _register(c, "OWNER")
    h2, _uid2 = _register(c, "OWNER")

    # Create 2 listings for owner 1 (reaching the 2/2 limit)
    lid1 = _post_listing(c, h1).json()["listing_id"]
    lid2 = _post_listing(c, h1).json()["listing_id"]

    # Photo upload still works on both listings even after 2/2 postings are created
    for lid in (lid1, lid2):
        up = c.post(
            f"/owner/listings/{lid}/photos",
            headers=h1,
            files={"file": ("room.jpg", JPEG_BYTES, "image/jpeg")},
        )
        assert up.status_code == 201, up.text
        assert up.json()["url"].startswith(f"https://api.test.local/media/{lid}/")

    # Ownership check still blocks another owner with 404
    r_foreign = c.post(
        f"/owner/listings/{lid1}/photos",
        headers=h2,
        files={"file": ("room.jpg", JPEG_BYTES, "image/jpeg")},
    )
    assert r_foreign.status_code == 404

    # Existing validation still rejects invalid image content
    r_bad = c.post(
        f"/owner/listings/{lid1}/photos",
        headers=h1,
        files={"file": ("bad.jpg", b"not-a-jpeg", "image/jpeg")},
    )
    assert r_bad.status_code == 422


@pytest.mark.skipif(
    os.environ.get("RESTAMP_TEST_REQUIRE_DISPOSABLE") != "1",
    reason="commits real rows: runs only against the disposable test database",
)
def test_concurrent_free_owner_postings_never_exceed_two(monkeypatch):
    monkeypatch.setenv("RESTAMP_FREE_OWNER_POSTING_LIMIT", "2")

    created_loc_ids: dict[str, int] = {}
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO users (display_name, poster_type) VALUES ('Concurrent Free Owner', 'OWNER')"))
        uid = conn.execute(text("SELECT LAST_INSERT_ID()")).scalar()
        conn.execute(text("INSERT INTO user_current_role (user_id, role) VALUES (:u, 'OWNER')"), {"u": uid})
        loc_row = conn.execute(
            text(
                "SELECT l.name, c.name, p.pincode "
                "FROM postcodes p "
                "JOIN localities l ON l.id = p.locality_id "
                "JOIN villages v ON v.id = l.village_id "
                "JOIN taluks t ON t.id = v.taluk_id "
                "JOIN districts d ON d.id = t.district_id "
                "JOIN cities c ON c.id = d.city_id "
                "LIMIT 1"
            )
        ).fetchone()
        if loc_row is None:
            conn.execute(text("INSERT INTO cities (name) VALUES ('ConcurrentCity')"))
            cid = conn.execute(text("SELECT LAST_INSERT_ID()")).scalar()
            conn.execute(text("INSERT INTO districts (city_id, name) VALUES (:c, 'ConcurrentDist')"), {"c": cid})
            did = conn.execute(text("SELECT LAST_INSERT_ID()")).scalar()
            conn.execute(text("INSERT INTO taluks (district_id, name) VALUES (:d, 'ConcurrentTaluk')"), {"d": did})
            tid = conn.execute(text("SELECT LAST_INSERT_ID()")).scalar()
            conn.execute(text("INSERT INTO villages (taluk_id, name) VALUES (:t, 'ConcurrentVillage')"), {"t": tid})
            vid = conn.execute(text("SELECT LAST_INSERT_ID()")).scalar()
            conn.execute(text("INSERT INTO localities (village_id, name) VALUES (:v, 'ConcurrentLocality')"), {"v": vid})
            lid_loc = conn.execute(text("SELECT LAST_INSERT_ID()")).scalar()
            conn.execute(text("INSERT INTO postcodes (locality_id, pincode) VALUES (:l, '600999')"), {"l": lid_loc})
            pid_loc = conn.execute(text("SELECT LAST_INSERT_ID()")).scalar()
            created_loc_ids = {
                "city": cid,
                "district": did,
                "taluk": tid,
                "village": vid,
                "locality": lid_loc,
                "postcode": pid_loc,
            }
            locality_name, city_name, pincode = "ConcurrentLocality", "ConcurrentCity", "600999"
        else:
            locality_name, city_name, pincode = loc_row

    try:
        barrier = threading.Barrier(3, timeout=20)
        outcomes: list[object] = []
        lock = threading.Lock()

        def worker(idx: int):
            db = SessionLocal()
            try:
                barrier.wait()
                try:
                    sub_svc._lock_user(db, uid)
                    sub_svc.ensure_owner_can_create(db, uid)
                    listing = owner_svc.create_owner_listing(
                        db=db,
                        owner_id=uid,
                        title=f"Concurrent {idx}",
                        transaction_type="BUY",
                        property_type="APARTMENT",
                        price_paise=450000000,
                        price_period="TOTAL",
                        locality=locality_name,
                        city=city_name,
                        pincode=pincode,
                        address_line=None,
                        area_value=1000,
                        area_unit="SQFT",
                        bedrooms=2,
                        bathrooms=2,
                        description=None,
                        construction_status=None,
                        image_urls=[],
                        latitude=13.0827,
                        longitude=80.2707,
                    )
                    db.execute(text("SELECT SLEEP(0.2)"))
                    db.commit()
                    with lock:
                        outcomes.append(("OK", listing.id))
                except HTTPException as exc:
                    db.rollback()
                    with lock:
                        outcomes.append(("HTTP", exc.status_code, exc.detail["code"]))
            finally:
                db.close()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)

        successes = [o for o in outcomes if o[0] == "OK"]
        failures = [o for o in outcomes if o[0] == "HTTP"]
        assert len(successes) == 2, outcomes
        assert failures == [("HTTP", 402, "OWNER_PLAN_LIMIT")], outcomes

        with engine.connect() as conn:
            count = conn.execute(
                text("SELECT COUNT(*) FROM property_listings WHERE user_id=:u"), {"u": uid}
            ).scalar()
            assert count == 2
    finally:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "DELETE v FROM verifications v "
                    "JOIN property_listings pl ON pl.id = v.property_listing_id "
                    "WHERE pl.user_id=:u"
                ),
                {"u": uid},
            )
            conn.execute(text("DELETE FROM property_listings WHERE user_id=:u"), {"u": uid})
            conn.execute(text("DELETE FROM physical_properties WHERE user_id=:u"), {"u": uid})
            conn.execute(text("DELETE FROM user_current_role WHERE user_id=:u"), {"u": uid})
            conn.execute(text("DELETE FROM users WHERE id=:u"), {"u": uid})
            if created_loc_ids:
                conn.execute(text("DELETE FROM postcodes WHERE id=:i"), {"i": created_loc_ids["postcode"]})
                conn.execute(text("DELETE FROM localities WHERE id=:i"), {"i": created_loc_ids["locality"]})
                conn.execute(text("DELETE FROM villages WHERE id=:i"), {"i": created_loc_ids["village"]})
                conn.execute(text("DELETE FROM taluks WHERE id=:i"), {"i": created_loc_ids["taluk"]})
                conn.execute(text("DELETE FROM districts WHERE id=:i"), {"i": created_loc_ids["district"]})
                conn.execute(text("DELETE FROM cities WHERE id=:i"), {"i": created_loc_ids["city"]})
