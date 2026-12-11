"""Dealer Area Properties PIN-code-subscription visibility & security tests.

Covers all 10 required scenarios:
1. Dealer with one purchased PIN.
2. Dealer with multiple purchased PINs.
3. Multiple localities under one purchased PIN (e.g. 600053 / 600018).
4. Properties belonging to an unpurchased PIN (including same locality name on another PIN).
5. Expired PIN subscription (server-side expiry immediately revokes access).
6. Renewed PIN subscription (repurchase after expiry restores access; keeps history).
7. Dealer with no active PIN subscriptions (never purchased, or all expired).
8. Two Dealers with different purchased PINs (strict isolation).
9. Direct API access outside purchased coverage (tampered params, detail, similar, contact).
10. Combined property results across all active PINs & multi-PIN narrowing.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from tests.conftest import auth_header, grant_test_posting_plan, register_phone
from tests.test_agent_pin_crud_and_pricing import (  # noqa: F401
    _by_pin,
    _checkout_sig,
    _link,
    _seed_listing,
    _user,
    fake_rzp,
    master,
    razorpay,
)

_owner_seq = {"i": 0}


def _owner_headers(c):
    _owner_seq["i"] += 1
    tok = register_phone(c, f"+916911{_owner_seq['i']:06d}")
    h = auth_header(tok["access_token"])
    assert c.post("/users/me/role", json={"role": "OWNER"}, headers=h).status_code == 200
    grant_test_posting_plan(c, h)
    return h, tok["user_id"]


def _seed_contactable_listing(session, postcode_id: int, title: str) -> int:
    _owner_seq["i"] += 1
    phone = f"+916912{_owner_seq['i']:06d}"
    session.execute(text("INSERT INTO users (display_name) VALUES ('Owner Contact Test')"))
    uid = session.execute(text("SELECT LAST_INSERT_ID()")).scalar()
    session.execute(
        text("INSERT INTO auth_identities (user_id, provider, provider_identifier) VALUES (:u, 'phone', :p)"),
        {"u": uid, "p": phone},
    )
    session.execute(
        text("INSERT INTO physical_properties (postcode_id, user_id) VALUES (:p, :u)"),
        {"p": postcode_id, "u": uid},
    )
    pp = session.execute(text("SELECT LAST_INSERT_ID()")).scalar()
    session.execute(
        text(
            "INSERT INTO property_listings (physical_property_id, user_id, title, price_paise, price_period, "
            "verification_status, listing_status, transaction_type, property_type) "
            "VALUES (:pp, :u, :t, 5000000, 'TOTAL', 'VERIFIED', 'AVAILABLE', 'BUY', 'APARTMENT')"
        ),
        {"pp": pp, "u": uid, "t": title},
    )
    lid = session.execute(text("SELECT LAST_INSERT_ID()")).scalar()
    session.flush()
    return int(lid)


def _purchase_pins(c, headers, group_ids: list[int], *, duration_days: int = 30, payment_id: str) -> dict:
    co = c.post(
        "/payments/checkout",
        json={
            "kind": "agent",
            "code": "RESTAMP_AGENT_PIN",
            "duration_days": duration_days,
            "group_ids": [int(g) for g in group_ids],
        },
        headers=headers,
    )
    assert co.status_code == 200, co.text
    oid = co.json()["razorpay_order_id"]
    ver = c.post(
        "/payments/verify",
        json={
            "razorpay_order_id": oid,
            "razorpay_payment_id": payment_id,
            "razorpay_signature": _checkout_sig(oid, payment_id),
        },
        headers=headers,
    )
    assert ver.status_code == 200 and ver.json()["activated"] is True, ver.text
    return ver.json()


def _listing_ids(resp) -> set[int]:
    assert resp.status_code == 200, resp.text
    return {int(item["listing_id"]) for item in resp.json()["items"]}


def _pincodes(resp) -> set[str]:
    assert resp.status_code == 200, resp.text
    return {str(item["pincode"]) for item in resp.json()["items"]}


def _titles(resp) -> list[str]:
    assert resp.status_code == 200, resp.text
    return sorted(item["title"] for item in resp.json()["items"])


def test_dealer_area_properties_pin_coverage_multi_localities_and_unpurchased_isolation(
    master, razorpay, fake_rzp
):
    """Covers scenarios 1, 2, 3, 4, and 10."""
    c, session, _ = master
    pins = _by_pin(c)
    assert "600053" in pins and "600009" in pins and "600020" in pins
    assert len(pins["600053"]["localities"]) >= 3  # Multiple localities under one PIN

    _link(session, "600053", "600009", "600020")
    pc_53 = session.execute(text("SELECT id FROM postcodes WHERE pincode='600053'")).scalar()
    pc_09 = session.execute(text("SELECT id FROM postcodes WHERE pincode='600009'")).scalar()
    pc_20 = session.execute(text("SELECT id FROM postcodes WHERE pincode='600020'")).scalar()

    # Create a separate unpurchased PIN sharing the same locality_id as 600053 to prove
    # the backend NEVER leaks unpurchased PINs via locality-name/id expansion.
    loc_53 = session.execute(text("SELECT locality_id FROM postcodes WHERE id=:p"), {"p": pc_53}).scalar()
    session.execute(text("INSERT INTO postcodes (locality_id, pincode) VALUES (:l, '600199')"), {"l": loc_53})
    pc_199 = session.execute(text("SELECT LAST_INSERT_ID()")).scalar()
    session.flush()

    # Owner posts properties across TWO different localities under PIN 600053 via /owner/listings
    owner_h, _ = _owner_headers(c)
    loc_a, loc_b = pins["600053"]["localities"][0], pins["600053"]["localities"][1]
    assert loc_a != loc_b
    created_53_ids: list[int] = []
    for title, loc_name in ((f"MultiLoc A ({loc_a})", loc_a), (f"MultiLoc B ({loc_b})", loc_b)):
        r = c.post(
            "/owner/listings",
            json={
                "latitude": 13.1143,
                "longitude": 80.1548,
                "title": title,
                "transaction_type": "BUY",
                "property_type": "APARTMENT",
                "price_rupees": 6500000,
                "locality": loc_name,
                "city": "Chennai",
                "pincode": "600053",
            },
            headers=owner_h,
        )
        assert r.status_code == 201, r.text
        lid = int(r.json()["listing_id"])
        created_53_ids.append(lid)
        session.execute(
            text("UPDATE property_listings SET verification_status='VERIFIED', listing_status='AVAILABLE' WHERE id=:id"),
            {"id": lid},
        )
    session.flush()
    lid_53_a, lid_53_b = created_53_ids

    lid_09 = _seed_contactable_listing(session, pc_09, "Fort St George Villa")
    lid_20 = _seed_contactable_listing(session, pc_20, "Adyar Unpurchased Flat")
    lid_199 = _seed_contactable_listing(session, pc_199, "Same Locality Different Unpurchased PIN")

    # 1 & 3. Dealer purchases ONE PIN (600053) -> sees all eligible properties,
    # while contact_accessible is True ONLY for 600053 and False (AREA_NOT_PURCHASED) for others.
    d_h, _ = _user(c)
    _purchase_pins(c, d_h, [pins["600053"]["id"]], duration_days=30, payment_id="pay_pin_53")
    r_one = c.get("/broker/listings", params={"page_size": 100}, headers=d_h)
    items_one = {int(i["listing_id"]): i for i in r_one.json()["items"]}
    assert {lid_53_a, lid_53_b, lid_09, lid_20, lid_199} <= set(items_one.keys())
    assert items_one[lid_53_a]["contact_accessible"] is True
    assert items_one[lid_53_b]["contact_accessible"] is True
    assert items_one[lid_09]["contact_accessible"] is False
    assert items_one[lid_20]["contact_accessible"] is False
    assert items_one[lid_199]["contact_accessible"] is False
    assert items_one[lid_199]["contact_access_reason"] == "AREA_NOT_PURCHASED"
    assert c.get(f"/broker/listings/{lid_199}", headers=d_h).json()["contact_accessible"] is False
    assert c.get(f"/broker/listings/{lid_20}", headers=d_h).json()["contact_accessible"] is False
    assert c.post(f"/broker/listings/{lid_199}/contact", headers=d_h).status_code == 402
    assert c.post(f"/broker/listings/{lid_20}/contact", headers=d_h).status_code == 402

    # 2 & 10. Dealer purchases a SECOND PIN (600009) -> contact unlocked across both active PINs
    _purchase_pins(c, d_h, [pins["600009"]["id"]], duration_days=60, payment_id="pay_pin_09")
    r_both = c.get("/broker/listings", params={"page_size": 100}, headers=d_h)
    items_both = {int(i["listing_id"]): i for i in r_both.json()["items"]}
    assert items_both[lid_09]["contact_accessible"] is True
    assert items_both[lid_53_a]["contact_accessible"] is True
    assert items_both[lid_20]["contact_accessible"] is False
    assert items_both[lid_199]["contact_accessible"] is False

    # Normalized PIN filtering (whitespace / hyphen) works for browsing
    r_09_only = c.get("/broker/listings?pincodes=600 009&page_size=100", headers=d_h)
    assert lid_09 in _listing_ids(r_09_only) and _pincodes(r_09_only) == {"600009"}
    r_53_only = c.get("/broker/listings?pincodes=600-053,600020&page_size=100", headers=d_h)
    assert {lid_53_a, lid_53_b, lid_20} <= _listing_ids(r_53_only)
    assert c.get(f"/broker/listings/{lid_09}", headers=d_h).json()["contact_accessible"] is True
    assert c.get(f"/broker/listings/{lid_20}", headers=d_h).json()["contact_accessible"] is False
    assert c.post(f"/broker/listings/{lid_20}/contact", headers=d_h).status_code == 402


def test_dealer_expiry_renewal_and_empty_state(master, razorpay, fake_rzp):
    """Covers scenarios 5, 6, and 7."""
    c, session, _ = master
    pins = _by_pin(c)
    _link(session, "600008", "600009")
    pc_08 = session.execute(text("SELECT id FROM postcodes WHERE pincode='600008'")).scalar()
    pc_09 = session.execute(text("SELECT id FROM postcodes WHERE pincode='600009'")).scalar()

    lid_08 = _seed_contactable_listing(session, pc_08, "Egmore Home")
    lid_09 = _seed_contactable_listing(session, pc_09, "Fort Home")

    # 7. New dealer with NO active PIN subscriptions still sees all eligible properties,
    # with zero active locations and contact_accessible=False.
    d_h, d_uid = _user(c)
    assert c.post("/users/me/role", json={"role": "BROKER"}, headers=d_h).status_code == 200
    empty_resp = c.get("/broker/listings", headers=d_h)
    assert empty_resp.status_code == 200 and {lid_08, lid_09} <= _listing_ids(empty_resp)
    assert c.get("/broker/locations", headers=d_h).json() == {"items": [], "total": 0}
    empty_plan = c.get("/broker/plan", headers=d_h).json()
    assert empty_plan["has_plan"] is False
    assert set(empty_plan) <= {"has_plan", "free_slots_total", "free_slots_used", "free_slots_remaining"}

    # Purchase 600008 (30d) and 600009 (60d)
    _purchase_pins(c, d_h, [pins["600008"]["id"]], duration_days=30, payment_id="pay_exp_08")
    _purchase_pins(c, d_h, [pins["600009"]["id"]], duration_days=60, payment_id="pay_exp_09")
    assert c.post(f"/broker/listings/{lid_08}/contact", headers=d_h).status_code == 200
    assert c.post(f"/broker/listings/{lid_09}/contact", headers=d_h).status_code == 200

    # 5. Expire ONLY the 600008 PIN group (server-side expiry validation)
    past = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0) - timedelta(minutes=5)
    session.execute(
        text("UPDATE dealer_pin_subscriptions SET expires_at = :e WHERE user_id = :u AND pincode = '600008'"),
        {"e": past, "u": d_uid},
    )
    session.flush()

    assert c.get(f"/broker/listings/{lid_08}", headers=d_h).json()["contact_accessible"] is False
    assert c.get(f"/broker/listings/{lid_09}", headers=d_h).json()["contact_accessible"] is True
    assert c.post(f"/broker/listings/{lid_08}/contact", headers=d_h).status_code == 402
    assert c.post(f"/broker/listings/{lid_09}/contact", headers=d_h).status_code == 200
    assert [loc["pincode"] for loc in c.get("/broker/locations", headers=d_h).json()["items"]] == ["600009"]

    # Expire remaining PIN 600009 as well -> dealer loses all contact access
    session.execute(
        text("UPDATE dealer_pin_subscriptions SET expires_at = :e WHERE user_id = :u AND pincode = '600009'"),
        {"e": past, "u": d_uid},
    )
    session.flush()
    assert c.get("/broker/locations", headers=d_h).json()["total"] == 0
    empty_plan = c.get("/broker/plan", headers=d_h).json()
    assert empty_plan["has_plan"] is False
    assert set(empty_plan) <= {"has_plan", "free_slots_total", "free_slots_used", "free_slots_remaining"}
    assert c.post(f"/broker/listings/{lid_09}/contact", headers=d_h).status_code == 402

    # 6. Renew 600008 via verified payment -> restores 600008 contact access and preserves expired history
    _purchase_pins(c, d_h, [pins["600008"]["id"]], duration_days=60, payment_id="pay_renew_08")
    assert c.get(f"/broker/listings/{lid_08}", headers=d_h).json()["contact_accessible"] is True
    assert c.get(f"/broker/listings/{lid_09}", headers=d_h).json()["contact_accessible"] is False
    assert c.post(f"/broker/listings/{lid_08}/contact", headers=d_h).status_code == 200
    assert c.post(f"/broker/listings/{lid_09}/contact", headers=d_h).status_code == 402
    hist = c.get("/broker/purchased-locations", headers=d_h).json()
    assert hist["active_count"] == 1 and [i["pincode"] for i in hist["active"]] == ["600008"]
    assert hist["expired_count"] == 2  # Both old expired rows preserved


def test_two_dealers_isolation_and_direct_api_security(master, razorpay, fake_rzp):
    """Covers scenarios 8 and 9."""
    c, session, _ = master
    pins = _by_pin(c)
    _link(session, "600008", "600020", "600053")
    pc_08 = session.execute(text("SELECT id FROM postcodes WHERE pincode='600008'")).scalar()
    pc_20 = session.execute(text("SELECT id FROM postcodes WHERE pincode='600020'")).scalar()
    pc_53 = session.execute(text("SELECT id FROM postcodes WHERE pincode='600053'")).scalar()

    lid_08 = _seed_contactable_listing(session, pc_08, "Dealer1 Egmore")
    lid_20 = _seed_contactable_listing(session, pc_20, "Dealer2 Adyar")
    lid_53 = _seed_contactable_listing(session, pc_53, "Unpurchased Ambattur")

    d1_h, d1_uid = _user(c)
    d2_h, d2_uid = _user(c)
    _purchase_pins(c, d1_h, [pins["600008"]["id"]], duration_days=30, payment_id="pay_d1_08")
    _purchase_pins(c, d2_h, [pins["600020"]["id"]], duration_days=60, payment_id="pay_d2_20")

    # 8. Two dealers both see all eligible properties, but contact access is strictly isolated to their active PIN
    d1_resp = c.get("/broker/listings", params={"page_size": 100}, headers=d1_h)
    d2_resp = c.get("/broker/listings", params={"page_size": 100}, headers=d2_h)
    d1_map = {int(i["listing_id"]): i for i in d1_resp.json()["items"]}
    d2_map = {int(i["listing_id"]): i for i in d2_resp.json()["items"]}
    assert {lid_08, lid_20, lid_53} <= set(d1_map.keys())
    assert d1_map[lid_08]["contact_accessible"] is True
    assert d1_map[lid_20]["contact_accessible"] is False
    assert d1_map[lid_53]["contact_accessible"] is False
    assert {lid_08, lid_20, lid_53} <= set(d2_map.keys())
    assert d2_map[lid_20]["contact_accessible"] is True
    assert d2_map[lid_08]["contact_accessible"] is False
    assert d2_map[lid_53]["contact_accessible"] is False
    assert [i["pincode"] for i in c.get("/broker/purchased-locations", headers=d1_h).json()["active"]] == ["600008"]
    assert [i["pincode"] for i in c.get("/broker/purchased-locations", headers=d2_h).json()["active"]] == ["600020"]

    # 9. Direct API parameter tampering & cross-coverage requests cannot unlock unpurchased PINs
    tamper = c.get(f"/broker/listings?pincodes=600020&user_id={d2_uid}", headers=d1_h).json()["items"]
    assert all(i["contact_accessible"] is False for i in tamper)

    for outside_id in (lid_20, lid_53):
        d_out = c.get(f"/broker/listings/{outside_id}", headers=d1_h)
        assert d_out.status_code == 200 and d_out.json()["contact_accessible"] is False
        assert d_out.json()["latitude"] is None and d_out.json()["longitude"] is None
        assert c.get(f"/broker/listings/{outside_id}/similar", headers=d1_h).status_code == 200
        assert c.post(f"/broker/listings/{outside_id}/contact", headers=d1_h).status_code == 402
        assert c.post(f"/buyer/listings/{outside_id}/contact", headers=d1_h).status_code == 402

    # Public buyer detail endpoint also strips exact map coordinates for BROKER outside coverage
    buyer_detail_out = c.get(f"/buyer/listings/{lid_20}", headers=d1_h).json()
    assert buyer_detail_out["latitude"] is None and buyer_detail_out["longitude"] is None
    assert buyer_detail_out["contact_accessible"] is False

    # Inside coverage: detail, similar & contact succeed
    assert c.get(f"/broker/listings/{lid_08}", headers=d1_h).json()["contact_accessible"] is True
    assert c.post(f"/broker/listings/{lid_08}/contact", headers=d1_h).status_code == 200
    similar = c.get(f"/broker/listings/{lid_08}/similar", headers=d1_h)
    assert similar.status_code == 200
