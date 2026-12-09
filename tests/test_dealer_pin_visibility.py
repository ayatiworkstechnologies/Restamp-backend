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

from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from tests.conftest import auth_header, fresh_pincode, grant_test_posting_plan, register_phone
from tests.test_dealer_dashboard_count import _ensure_postcode_for_pins, _seed_variant_listing
from tests.test_dealer_pin_subscriptions import legacy_pin_purchase
from tests.test_location_master import _by_pin

PIN_A, PIN_B, PIN_C, PIN_D = "600040", "600020", "600017", "600042"
_n = {"i": 0}


def _dealer(c):
    _n["i"] += 1
    tok = register_phone(c, f"+916778{_n['i']:06d}")
    h = auth_header(tok["access_token"])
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


def _setup(c, session):
    groups = _by_pin(c)
    for p in (PIN_A, PIN_B, PIN_C, PIN_D):
        assert p in groups, f"master group {p} missing"
    pc = _ensure_postcode_for_pins(session, PIN_A, PIN_B, PIN_C, PIN_D)
    ids = {
        PIN_A: _seed_variant_listing(session, pc[PIN_A], "Anna Nagar property"),
        PIN_B: _seed_variant_listing(session, pc[PIN_B], "Adyar property"),
        PIN_C: _seed_variant_listing(session, pc[PIN_C], "T. Nagar property"),
        PIN_D: _seed_variant_listing(session, pc[PIN_D], "Velachery property"),
    }
    return groups, pc, ids


def test_dealer_sees_only_active_purchased_pins_and_later_purchases_and_new_listings(client):
    c, session = client
    groups, pc, ids = _setup(c, session)
    h, uid = _dealer(c)

    # Nothing purchased: nothing visible, count 0.
    assert _listed_ids(c, h) & set(ids.values()) == set()

    # 1. Purchase PIN A -> PIN A visible; 2. PIN B/C/D hidden.
    legacy_pin_purchase(session, uid, [groups[PIN_A]["id"]], 30)
    seen = _listed_ids(c, h)
    assert ids[PIN_A] in seen
    assert not {ids[PIN_B], ids[PIN_C], ids[PIN_D]} & seen

    # 4. Purchasing PIN B later grants PIN B too (multiple groups together).
    legacy_pin_purchase(session, uid, [groups[PIN_B]["id"]], 60)
    seen = _listed_ids(c, h)
    assert {ids[PIN_A], ids[PIN_B]} <= seen
    assert not {ids[PIN_C], ids[PIN_D]} & seen

    # 5. A property published in PIN A AFTER the purchase becomes visible.
    later = _seed_variant_listing(session, pc[PIN_A], "Anna Nagar new owner property")
    assert later in _listed_ids(c, h)

    # Unverified / deleted listings in a purchased PIN stay hidden.
    pending = _seed_variant_listing(session, pc[PIN_A], "Pending", verification_status="PENDING")
    assert pending not in _listed_ids(c, h)

    # Dashboard count follows the same server-side filter.
    dash = c.get("/broker/dashboard", headers=h).json()
    assert dash["available_property_count"] == c.get(
        "/broker/listings", params={"count_only": "true"}, headers=h).json()["total"]


def test_expired_and_cancelled_pin_subscriptions_grant_nothing(client):
    c, session = client
    groups, _pc, ids = _setup(c, session)
    h, uid = _dealer(c)
    legacy_pin_purchase(session, uid, [groups[PIN_A]["id"]], 30)
    legacy_pin_purchase(session, uid, [groups[PIN_B]["id"]], 30)
    assert {ids[PIN_A], ids[PIN_B]} <= _listed_ids(c, h)

    # 3. Expired PIN A -> PIN A properties disappear automatically; B stays.
    _expire_pin(session, uid, PIN_A)
    seen = _listed_ids(c, h)
    assert ids[PIN_A] not in seen and ids[PIN_B] in seen
    assert c.get(f"/broker/listings/{ids[PIN_A]}", headers=h).status_code == 402

    # Cancelled parent subscription -> PIN B access stops too.
    session.execute(
        text(
            "UPDATE subscriptions s JOIN dealer_pin_subscriptions d ON d.subscription_id = s.id "
            "SET s.status='CANCELLED' WHERE d.user_id=:u AND d.pincode=:p"
        ),
        {"u": uid, "p": PIN_B},
    )
    session.flush()
    assert not {ids[PIN_A], ids[PIN_B]} & _listed_ids(c, h)
    assert c.get("/broker/dashboard", headers=h).json()["available_property_count"] == 0


def test_dealer_cannot_bypass_pin_scope_with_direct_requests(client):
    c, session = client
    groups, _pc, ids = _setup(c, session)
    h, uid = _dealer(c)
    legacy_pin_purchase(session, uid, [groups[PIN_A]["id"]], 30)

    # 7. Asking for an unpurchased PIN through the filter returns nothing extra.
    assert _listed_ids(c, h, pincodes=PIN_C) == set()
    assert ids[PIN_C] not in _listed_ids(c, h, pincodes=f"{PIN_A},{PIN_C}")
    assert c.get("/broker/listings", params={"pincodes": PIN_C, "count_only": "true"},
                 headers=h).json()["total"] == 0
    # Detail and similar for an unpurchased PIN are refused (402), not leaked.
    assert c.get(f"/broker/listings/{ids[PIN_C]}", headers=h).status_code == 402
    assert c.get(f"/broker/listings/{ids[PIN_C]}/similar", headers=h).status_code == 402
    assert c.get(f"/broker/listings/{ids[PIN_A]}", headers=h).status_code == 200
    # Buyer-activity endpoints apply the same gate in Dealer mode.
    assert c.post(f"/buyer/listings/{ids[PIN_C]}/contact", headers=h).status_code in (402, 404)
    assert c.post("/buyer/enquiries", json={"property_listing_id": ids[PIN_C], "message": "Hi"},
                  headers=h).status_code in (402, 404)
    assert c.post(f"/buyer/saved/{ids[PIN_C]}", headers=h).status_code in (402, 404)


def test_owner_lists_without_any_dealer_purchase(client):
    """6. Owner listing is independent of Dealer PIN purchases (master or not)."""
    c, session = client
    tok = register_phone(c, "+916779000001")
    h = auth_header(tok["access_token"])
    assert c.post("/users/me/role", json={"role": "OWNER"}, headers=h).status_code == 200
    grant_test_posting_plan(c, h)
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


def test_public_catalog_is_scoped_only_in_dealer_mode(client):
    c, session = client
    groups, _pc, ids = _setup(c, session)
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

    # Dealer mode: /buyer/listings is limited to purchased, active PINs.
    assert ids[PIN_A] in _public_ids(c, h, pincode=PIN_A)
    assert _public_ids(c, h, pincode=PIN_C) == set()
    assert not {ids[PIN_B], ids[PIN_C], ids[PIN_D]} & _public_ids(c, h, **q)
    assert c.get("/buyer/listings", params={"pincode": PIN_C, "count_only": "true"},
                 headers=h).json()["total"] == 0
    # Similar listings in Dealer mode never leave the purchased PINs.
    sim = c.get(f"/buyer/listings/{ids[PIN_A]}/similar", headers=h)
    assert sim.status_code == 200
    allowed_pins = {PIN_A}
    for card in sim.json():
        pin = session.execute(text(
            "SELECT p.pincode FROM property_listings pl JOIN physical_properties pp ON pp.id=pl.physical_property_id "
            "JOIN postcodes p ON p.id=pp.postcode_id WHERE pl.id=:i"), {"i": card["listing_id"]}).scalar()
        assert pin in allowed_pins

    # Expiry removes even PIN A from the dealer's public-catalog view.
    _expire_pin(session, uid, PIN_A)
    assert _public_ids(c, h, pincode=PIN_A) == set()
    # Switching back to Buyer mode restores the public catalog.
    assert c.post("/users/me/role", json={"role": "BUYER"}, headers=h).status_code == 200
    assert ids[PIN_C] in _public_ids(c, h, pincode=PIN_C)
