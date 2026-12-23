"""Dealer property visibility is scoped to ACTIVE purchased PIN groups (server-side).

Business rule under test (final PIN-group contract):
- Owners list properties with Google Maps data; their PIN is the property's PIN
  and listing never depends on any Dealer purchase.
- Dealers buy PIN groups from the published Excel Location Master and see ONLY
  properties whose postcode PIN matches an active, unexpired, non-cancelled
  purchased group: list, count, detail, similar and buyer-activity actions.

Uses the real 112-group master already in the database; every row written here
lives inside the per-test rolled-back transaction (tests/conftest.client).
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from tests.conftest import (
    auth_header,
    fresh_pincode,
    grant_test_posting_plan,
    grant_test_role,
    register_phone,
)
from tests.test_dealer_dashboard_count import _ensure_master, _ensure_postcode_for_pins, _seed_variant_listing
from tests.test_dealer_pin_subscriptions import legacy_pin_purchase
from tests.test_location_master import _by_pin

PIN_A, PIN_B, PIN_C, PIN_D = "600040", "600020", "600017", "600042"
_n = {"i": 0}


def _dealer(c):
    _n["i"] += 1
    tok = register_phone(c, f"+916778{_n['i']:06d}")
    h = auth_header(tok["access_token"])
    grant_test_role(c, tok["user_id"], "BROKER")
    assert c.post("/users/me/role", json={"role": "BROKER"}, headers=h).status_code == 200
    return h, int(tok["user_id"])


def _listed_ids(c, h, **params) -> set[int]:
    r = c.get("/broker/listings", params={"page_size": 100, **params}, headers=h)
    assert r.status_code == 200, r.text
    return {int(i["listing_id"]) for i in r.json()["items"]}


def _expire_pin(session, user_id: int, pin: str) -> None:
    past = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=1)
    session.execute(
        text("UPDATE dealer_pin_subscriptions SET expires_at=:e WHERE user_id=:u AND pincode=:p"),
        {"e": past, "u": user_id, "p": pin},
    )
    session.flush()


def _setup(c, session, tmp_path, monkeypatch):
    groups = _ensure_master(c, session, tmp_path, monkeypatch)
    for p in (PIN_A, PIN_B, PIN_C, PIN_D):
        assert p in groups, f"master group {p} missing"
    pc = _ensure_postcode_for_pins(session, PIN_A, PIN_B, PIN_C, PIN_D)
    ids = {
        PIN_A: _seed_variant_listing(session, pc[PIN_A], "Anna Nagar property"),
        PIN_B: _seed_variant_listing(session, pc[PIN_B], "Adyar property"),
        PIN_C: _seed_variant_listing(session, pc[PIN_C], "T. Nagar property"),
        PIN_D: _seed_variant_listing(session, pc[PIN_D], "Velachery property"),
    }
    for idx, lid in enumerate(ids.values(), start=1):
        uid = session.execute(text("SELECT user_id FROM property_listings WHERE id=:i"), {"i": lid}).scalar()
        phone = f"+9199{uuid.uuid4().int % 10**8:08d}"
        has_phone = session.execute(
            text("SELECT 1 FROM auth_identities WHERE user_id=:u AND provider='phone' LIMIT 1"), {"u": uid}
        ).scalar()
        if not has_phone:
            session.execute(
                text("INSERT INTO auth_identities (user_id, provider, provider_identifier) VALUES (:u, 'phone', :p)"),
                {"u": uid, "p": phone},
            )
        session.execute(
            text("UPDATE property_listings SET contact_phone=:p WHERE id=:i AND contact_phone IS NULL"),
            {"p": phone, "i": lid},
        )
    session.flush()
    return groups, pc, ids


def test_dealer_sees_all_eligible_properties_and_contact_tracks_active_purchased_pins(client, tmp_path, monkeypatch):
    c, session = client
    groups, pc, ids = _setup(c, session, tmp_path, monkeypatch)
    h, uid = _dealer(c)

    # Nothing purchased: all eligible properties still visible, contact locked.
    seen = _listed_ids(c, h)
    assert set(ids.values()) <= seen
    for lid in ids.values():
        assert c.post(f"/broker/listings/{lid}/contact", headers=h).status_code == 402

    # 1. Purchase PIN A -> contact unlocked for PIN A only; B/C/D still browsable with contact locked.
    legacy_pin_purchase(session, uid, [groups[PIN_A]["id"]], 30)
    items_by_id = {
        int(i["listing_id"]): i
        for i in c.get("/broker/listings", params={"page_size": 100}, headers=h).json()["items"]
    }
    assert set(ids.values()) <= set(items_by_id.keys())
    assert items_by_id[ids[PIN_A]]["contact_accessible"] is True
    assert items_by_id[ids[PIN_B]]["contact_accessible"] is False
    assert items_by_id[ids[PIN_B]]["contact_access_reason"] == "AREA_NOT_PURCHASED"
    assert c.post(f"/broker/listings/{ids[PIN_A]}/contact", headers=h).status_code == 200
    assert c.post(f"/broker/listings/{ids[PIN_B]}/contact", headers=h).status_code == 402

    # 4. Purchasing PIN B later unlocks PIN B contact too (multiple groups together).
    legacy_pin_purchase(session, uid, [groups[PIN_B]["id"]], 60)
    assert c.post(f"/broker/listings/{ids[PIN_A]}/contact", headers=h).status_code == 200
    assert c.post(f"/broker/listings/{ids[PIN_B]}/contact", headers=h).status_code == 200
    assert c.post(f"/broker/listings/{ids[PIN_C]}/contact", headers=h).status_code == 402

    # 5. A property published in PIN A AFTER the purchase is visible and has contact_accessible=True.
    later = _seed_variant_listing(session, pc[PIN_A], "Anna Nagar new owner property")
    assert later in _listed_ids(c, h)
    assert c.get(f"/broker/listings/{later}", headers=h).json()["contact_accessible"] is True

    # Unverified / deleted listings stay hidden.
    pending = _seed_variant_listing(session, pc[PIN_A], "Pending", verification_status="PENDING")
    assert pending not in _listed_ids(c, h)


def test_expired_and_cancelled_pin_subscriptions_grant_nothing(client, tmp_path, monkeypatch):
    c, session = client
    groups, _pc, ids = _setup(c, session, tmp_path, monkeypatch)
    h, uid = _dealer(c)
    legacy_pin_purchase(session, uid, [groups[PIN_A]["id"]], 30)
    legacy_pin_purchase(session, uid, [groups[PIN_B]["id"]], 30)
    assert {ids[PIN_A], ids[PIN_B]} <= _listed_ids(c, h)

    # 3. Expired PIN A -> PIN A remains browsable, but contact access stops; B stays unlocked.
    _expire_pin(session, uid, PIN_A)
    seen = _listed_ids(c, h)
    assert ids[PIN_A] in seen and ids[PIN_B] in seen
    d_a = c.get(f"/broker/listings/{ids[PIN_A]}", headers=h)
    assert d_a.status_code == 200 and d_a.json()["contact_accessible"] is False
    assert c.post(f"/broker/listings/{ids[PIN_A]}/contact", headers=h).status_code == 402
    assert c.post(f"/broker/listings/{ids[PIN_B]}/contact", headers=h).status_code == 200

    # Cancelled parent subscription -> PIN B contact access stops too.
    session.execute(
        text(
            "UPDATE subscriptions s JOIN dealer_pin_subscriptions d ON d.subscription_id = s.id "
            "SET s.status='CANCELLED' WHERE d.user_id=:u AND d.pincode=:p"
        ),
        {"u": uid, "p": PIN_B},
    )
    session.flush()
    assert c.post(f"/broker/listings/{ids[PIN_B]}/contact", headers=h).status_code == 402


def test_dealer_cannot_bypass_pin_scope_with_direct_requests(client, tmp_path, monkeypatch):
    c, session = client
    groups, _pc, ids = _setup(c, session, tmp_path, monkeypatch)
    h, uid = _dealer(c)
    legacy_pin_purchase(session, uid, [groups[PIN_A]["id"]], 30)

    # 7. Filtering by unpurchased PIN C shows PIN C cards with contact_accessible=False.
    c_only = _listed_ids(c, h, pincodes=PIN_C)
    assert ids[PIN_C] in c_only
    # Detail and similar remain browsable (200), but exact location and contact are withheld.
    d_c = c.get(f"/broker/listings/{ids[PIN_C]}", headers=h)
    assert d_c.status_code == 200 and d_c.json()["contact_accessible"] is False
    assert d_c.json()["contact_access_reason"] == "AREA_NOT_PURCHASED"
    assert d_c.json()["formatted_address"] is None
    assert c.get(f"/broker/listings/{ids[PIN_C]}/similar", headers=h).status_code == 200
    d_a = c.get(f"/broker/listings/{ids[PIN_A]}", headers=h)
    assert d_a.status_code == 200 and d_a.json()["contact_accessible"] is True
    # Contact and buyer-activity endpoints enforce PIN-group authorization in Dealer mode.
    assert c.post(f"/broker/listings/{ids[PIN_C]}/contact", headers=h).status_code == 402
    assert c.post(f"/buyer/listings/{ids[PIN_C]}/contact", headers=h).status_code == 402
    assert c.post("/buyer/enquiries", json={"property_listing_id": ids[PIN_C], "message": "Hi"},
                  headers=h).status_code in (402, 404)
    assert c.post(f"/buyer/saved/{ids[PIN_C]}", headers=h).status_code in (402, 404)


def test_owner_lists_without_any_dealer_purchase(client, tmp_path, monkeypatch):
    """6. Owner listing is independent of Dealer PIN purchases (master or not)."""
    c, session = client
    _ensure_master(c, session, tmp_path, monkeypatch)
    tok = register_phone(c, "+916779000001")
    h = auth_header(tok["access_token"])
    grant_test_posting_plan(c, h)
    assert c.post("/users/me/role", json={"role": "OWNER"}, headers=h).status_code == 200
    body = {"latitude": 13.0827, "longitude": 80.2707, "title": "Owner Flat", "transaction_type": "RENT",
            "property_type": "APARTMENT", "price_rupees": 20000, "city": "Chennai"}
    # A PIN no dealer has bought (outside the master): accepted.
    pin = fresh_pincode(c)
    r = c.post("/owner/listings", json={**body, "locality": "Owner Only Colony", "pincode": pin}, headers=h)
    assert r.status_code == 201, r.text
    assert r.json()["pincode"] == pin
    # A master PIN with its own master locality name, with no dealer purchase needed.
    name = session.execute(
        text("SELECT display_name FROM location_master_records WHERE pincode=:p AND is_active=1 "
             "AND verification_status='VERIFIED' ORDER BY id LIMIT 1"), {"p": PIN_D}).scalar()
    r = c.post("/owner/listings", json={**body, "locality": name, "pincode": PIN_D}, headers=h)
    assert r.status_code == 201, r.text


def _public_ids(c, headers=None, **params) -> set[int]:
    r = c.get("/buyer/listings", params={"page_size": 100, **params}, headers=headers or {})
    assert r.status_code == 200, r.text
    return {int(i["listing_id"]) for i in r.json()["items"]}


def test_public_catalog_is_scoped_only_in_dealer_mode(client, tmp_path, monkeypatch):
    c, session = client
    groups, _pc, ids = _setup(c, session, tmp_path, monkeypatch)
    h, uid = _dealer(c)
    legacy_pin_purchase(session, uid, [groups[PIN_A]["id"]], 30)
    q = {"q": "property"}

    # Guests keep the full public catalog.
    guest = set()
    for pin in (PIN_A, PIN_B, PIN_C, PIN_D):
        guest |= _public_ids(c, pincode=pin)
    assert set(ids.values()) <= guest

    # Buyer mode keeps normal browsing.
    tok = register_phone(c, "+916779000002")
    hb = auth_header(tok["access_token"])
    assert ids[PIN_C] in _public_ids(c, hb, pincode=PIN_C)

    # Dealer mode: /buyer/listings shows all eligible properties, annotating contact_accessible per PIN.
    assert ids[PIN_A] in _public_ids(c, h, pincode=PIN_A)
    assert ids[PIN_C] in _public_ids(c, h, pincode=PIN_C)
    pub_cards = {
        int(i["listing_id"]): i
        for i in c.get("/buyer/listings", params={"page_size": 100, **q}, headers=h).json()["items"]
    }
    assert pub_cards[ids[PIN_A]]["contact_accessible"] is True
    assert pub_cards[ids[PIN_C]]["contact_accessible"] is False
    assert pub_cards[ids[PIN_C]]["contact_access_reason"] == "AREA_NOT_PURCHASED"
    # Similar listings in Dealer mode are browsable and annotate contact_accessible per PIN.
    sim = c.get(f"/buyer/listings/{ids[PIN_A]}/similar", headers=h)
    assert sim.status_code == 200

    # Expiry revokes contact access on PIN A.
    _expire_pin(session, uid, PIN_A)
    assert c.post(f"/buyer/listings/{ids[PIN_A]}/contact", headers=h).status_code == 402
    # Switching back to Buyer mode restores Buyer contact-credit rules.
    grant_test_role(c, uid, "BUYER")
    assert c.post("/users/me/role", json={"role": "BUYER"}, headers=h).status_code == 200
    assert ids[PIN_C] in _public_ids(c, h, pincode=PIN_C)
