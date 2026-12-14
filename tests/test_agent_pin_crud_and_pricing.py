"""Agent PIN Location CRUD + Configurable Per-PIN Pricing (30 / 60 days).

Covers:
- Multiple localities under one PIN & single locality under one PIN display format
- Adding, editing (name, PIN, region), moving across PINs, and archiving localities
- Duplicate & region-conflict prevention
- Existing agent grant & subscription preservation across locality moves/archives/region edits
- Configurable 30-day (default Rs 200/PIN) and 60-day (default Rs 300/PIN) pricing
- Admin pricing view & update + RBAC & unauthorized access checks
- Server-side total = selected_PIN_count * configured_price_for_duration
- Purchase-time price & duration snapshots (future price edits never alter existing purchases)
- Razorpay checkout/verify/webhook amount validation, client amount tampering ignored,
  and no production bypass for configurable PIN plans
"""
from __future__ import annotations

import os
import uuid

import pytest
from openpyxl import load_workbook
from sqlalchemy import text

from app.config import settings
from app.services import location_master as lm
from tests.conftest import (
    auth_header,
    ccavenue_checkout_and_verify,
    enable_ccavenue,
    fixture_admin_headers,
    grant_test_role,
    mint_admin_headers,
    register_phone,
)
from tests.test_location_master import _add, _by_pin, _groups, _link, _user, master  # noqa: F401


def _record_by_name(c, h, pincode: str, name: str) -> dict:
    r = c.get("/admin/location-master", params={"pincode": pincode, "page_size": 100}, headers=h)
    assert r.status_code == 200, r.text
    return next(item for item in r.json()["items"] if item["locality_name"] == name)


def _admin_with_role(c, session, role: str) -> dict:
    tok = register_phone(c, f"+916891{os.getpid() % 1000:03d}{uuid.uuid4().int % 900 + 100:03d}")
    session.execute(
        text("INSERT INTO admin_accounts (user_id, admin_role) VALUES (:u, :r)"),
        {"u": tok["user_id"], "r": role},
    )
    session.flush()
    # A real admin-scoped JWT for this role, so the 403s below come from the
    # role's permission set, not from a customer token being refused outright.
    return mint_admin_headers(session, tok["user_id"], role)


def _seed_listing(session, postcode_id: int, title: str) -> int:
    session.execute(text("INSERT INTO users (display_name) VALUES ('Owner Pin Test')"))
    uid = session.execute(text("SELECT LAST_INSERT_ID()")).scalar()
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


# ------------------------------------------------------------ Display format ---

def test_single_and_multiple_localities_display_format(master):
    c, _, _ = master
    pins = _by_pin(c)

    # Single locality under one PIN: Fort St George - 600009
    g_single = pins["600009"]
    assert g_single["localities"] == ["Fort St George"]
    assert g_single["locality_count"] == 1
    assert g_single["display_name"] == "Fort St George - 600009"

    # Multiple localities under one PIN: Locality1, Locality2, ... - 600053
    g_multi = pins["600053"]
    assert g_multi["locality_count"] == 7
    assert g_multi["display_name"] == (
        "Ambattur Bazaar, Ambattur H O, Ambattur West, Mednambedu, "
        "Orgadam, Prithivipakkam, Vijayalakshmipuram - 600053"
    )
    # Core PIN-group contract keys (the API may add state/district/coordinates).
    assert {"id", "pincode", "primary_name", "zone", "localities", "locality_count", "display_name"} <= set(g_multi)


# ----------------------------------------------------------- Admin Locality CRUD ---

def test_edit_locality_name_and_region_validation(master):
    c, session, path = master
    h = fixture_admin_headers(c)

    # Edit locality name on a multi-locality PIN
    rec = _record_by_name(c, h, "600053", "Ambattur West")
    r = c.patch(
        f"/admin/location-master/{rec['id']}",
        json={"locality_name": "Ambattur West Extension"},
        headers=h,
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["changed"] is True and body["moved"] is False
    assert body["record"]["locality_name"] == "Ambattur West Extension"
    assert "Ambattur West Extension" in _by_pin(c)["600053"]["localities"]
    assert "Ambattur West" not in _by_pin(c)["600053"]["localities"]

    # Duplicate name within the same PIN is refused (409)
    dup = c.patch(
        f"/admin/location-master/{rec['id']}",
        json={"locality_name": "Ambattur Bazaar"},
        headers=h,
    )
    assert dup.status_code == 409 and dup.json()["detail"]["code"] == lm.LOCATION_DUPLICATE

    # Conflicting region edit on a multi-locality PIN is refused (409)
    conflict = c.patch(
        f"/admin/location-master/{rec['id']}",
        json={"zone": "South Chennai"},
        headers=h,
    )
    assert conflict.status_code == 409 and conflict.json()["detail"]["code"] == lm.LOCATION_ZONE_CONFLICT

    # Region edit on a 1-locality PIN succeeds and updates group region + workbook
    single = _record_by_name(c, h, "600009", "Fort St George")
    reg = c.patch(
        f"/admin/location-master/{single['id']}",
        json={"zone": "North Chennai"},
        headers=h,
    )
    assert reg.status_code == 200, reg.text
    assert reg.json()["record"]["zone"] == "North Chennai"
    assert _by_pin(c)["600009"]["zone"] == "North Chennai"

    wb = load_workbook(path, read_only=True)
    north_pins = {str(row[2]) for row in wb["North Chennai"].iter_rows(min_row=2, values_only=True)}
    wb.close()
    assert "600009" in north_pins
    assert session.execute(text("SELECT COUNT(*) FROM audit_logs WHERE action='LOCATION_MASTER_UPDATE'")).scalar() == 2


def test_move_locality_to_another_pin_preserves_existing_grants(master):
    c, session, path = master
    h = fixture_admin_headers(c)
    _link(session, "600053", "600080")
    pc_53 = session.execute(text("SELECT id FROM postcodes WHERE pincode='600053'")).scalar()
    listing_53 = _seed_listing(session, pc_53, "Ambattur Grant Preservation Home")

    # Agent buys 600053 (30-day PIN plan) before the move
    agent_h, agent_uid = _user(c)
    pins_before = _by_pin(c)
    co, vr = ccavenue_checkout_and_verify(
        c, agent_h, {"kind": "agent", "code": "RESTAMP_AGENT_PIN_30", "group_ids": [pins_before["600053"]["id"]]}
    )
    assert vr["activated"] is True and co["amount_paise"] == 20000

    # Move "Orgadam" from 600053 -> 600080 (both North Chennai)
    orgadam = _record_by_name(c, h, "600053", "Orgadam")
    # Conflicting region when moving to 600080 (North Chennai) with wrong zone must fail
    bad_move = c.patch(
        f"/admin/location-master/{orgadam['id']}",
        json={"pincode": "600080", "zone": "South Chennai"},
        headers=h,
    )
    assert bad_move.status_code == 409 and bad_move.json()["detail"]["code"] == lm.LOCATION_ZONE_CONFLICT

    move = c.patch(
        f"/admin/location-master/{orgadam['id']}",
        json={"pincode": "600080"},
        headers=h,
    )
    assert move.status_code == 200, move.text
    mbody = move.json()
    assert mbody["moved"] is True
    assert mbody["old_group"]["pincode"] == "600053"
    assert mbody["old_group"]["locality_count"] == 6
    assert "Orgadam" not in mbody["old_group"]["localities"]
    assert mbody["group"]["pincode"] == "600080"
    assert mbody["group"]["locality_count"] == 2
    assert mbody["group"]["display_name"] == "Korattur, Orgadam - 600080"

    # Public agent options reflect updated counts and display names
    pins_after = _by_pin(c)
    assert pins_after["600053"]["locality_count"] == 6
    assert pins_after["600080"]["display_name"] == "Korattur, Orgadam - 600080"

    # Moving to a brand new PIN creates a new group cleanly
    new_pin_move = c.patch(
        f"/admin/location-master/{orgadam['id']}",
        json={"pincode": "600125", "zone": "North Chennai"},
        headers=h,
    )
    assert new_pin_move.status_code == 200, new_pin_move.text
    assert _by_pin(c)["600125"]["display_name"] == "Orgadam - 600125"

    # Existing agent subscription, postcode grant, and listing access are preserved
    grants = session.execute(
        text("SELECT postcode_id FROM broker_postcode_access_current WHERE broker_user_id=:u"),
        {"u": agent_uid},
    ).scalars().all()
    assert grants == [pc_53]
    plan = c.get("/broker/plan", headers=agent_h).json()
    assert plan["has_plan"] is True and plan["group_ids"] == [pins_before["600053"]["id"]]
    listings = c.get("/broker/listings?pincodes=600053", headers=agent_h).json()["items"]
    assert any(i["listing_id"] == listing_53 and i["contact_accessible"] is True for i in listings)

    # Workbook updated cleanly
    assert lm.reconcile(session)["status"] == "ok"


def test_archive_locality_updates_group_hides_empty_and_preserves_grants(master):
    c, session, _ = master
    h = fixture_admin_headers(c)
    _link(session, "600009")

    # Agent starts trial on single-locality PIN 600009
    agent_h, agent_uid = _user(c)
    gid_09 = _by_pin(c)["600009"]["id"]
    assert c.post("/broker/trial", json={"group_id": gid_09}, headers=agent_h).status_code == 200

    # Archive the sole locality of 600009
    rec = _record_by_name(c, h, "600009", "Fort St George")
    arch = c.delete(f"/admin/location-master/{rec['id']}", headers=h)
    assert arch.status_code == 200, arch.text
    assert arch.json()["changed"] is True
    assert arch.json()["record"]["is_active"] is False
    assert arch.json()["group"]["locality_count"] == 0

    # Idempotent repeat returns changed=False
    again = c.delete(f"/admin/location-master/{rec['id']}", headers=h)
    assert again.status_code == 200 and again.json()["changed"] is False

    # Empty PIN group disappears from agent selection and cannot be newly selected
    assert "600009" not in _by_pin(c)
    other_h, _ = _user(c)
    assert c.post("/broker/trial", json={"group_id": gid_09}, headers=other_h).status_code == 422

    # Archived record hidden by default in admin list, visible with include_archived=true
    assert c.get("/admin/location-master", params={"pincode": "600009"}, headers=h).json()["total"] == 0
    assert (
        c.get("/admin/location-master", params={"pincode": "600009", "include_archived": True}, headers=h)
        .json()["total"]
        == 1
    )

    # Existing agent trial grant stays preserved
    assert c.get("/broker/plan", headers=agent_h).json()["group_ids"] == [gid_09]
    assert (
        session.execute(
            text("SELECT COUNT(*) FROM broker_postcode_access_current WHERE broker_user_id=:u"),
            {"u": agent_uid},
        ).scalar()
        == 1
    )
    # Re-adding the same locality name after archiving is allowed
    readd = _add(c, h, "Fort St George", "600009", "Central Chennai")
    assert readd.status_code == 201
    assert _by_pin(c)["600009"]["display_name"] == "Fort St George - 600009"


# --------------------------------------------------------- Configurable pricing ---

def test_configurable_pricing_defaults_admin_updates_and_calculations(master):
    c, session, _ = master
    h = fixture_admin_headers(c)

    # Defaults: 30d = Rs 200 (20000 paise), 60d = Rs 300 (30000 paise)
    pub = c.get("/broker/pricing")
    assert pub.status_code == 200
    by_days = {item["duration_days"]: item for item in pub.json()["items"]}
    assert by_days[30]["price_per_pin_paise"] == 20000 and by_days[30]["price_per_pin_rupees"] == 200
    assert by_days[60]["price_per_pin_paise"] == 30000 and by_days[60]["price_per_pin_rupees"] == 300

    adm = c.get("/admin/agent-pricing", headers=h)
    assert adm.status_code == 200
    assert len(adm.json()["items"]) == 2

    # 30-day and 60-day calculations for 3 PINs
    pins = _by_pin(c)
    chosen = [pins["600001"]["id"], pins["600009"]["id"], pins["600053"]["id"]]
    _link(session, "600001", "600009", "600053")

    u1_h, _ = _user(c)
    _, b30 = ccavenue_checkout_and_verify(
        c, u1_h, {"kind": "agent", "code": "RESTAMP_AGENT_PIN_30", "group_ids": chosen}
    )
    assert b30["duration_days"] == 30 and b30["pin_count"] == 3
    assert b30["unit_price_paise"] == 20000 and b30["total_price_paise"] == 60000
    assert b30["amount_paise"] == 60000

    u2_h, _ = _user(c)
    _, b60 = ccavenue_checkout_and_verify(
        c, u2_h, {"kind": "agent", "code": "RESTAMP_AGENT_PIN_60", "group_ids": chosen}
    )
    assert b60["duration_days"] == 60 and b60["pin_count"] == 3
    assert b60["unit_price_paise"] == 30000 and b60["total_price_paise"] == 90000
    assert b60["amount_paise"] == 90000

    # Admin updates 30-day -> Rs 250 (25000 paise) and 60-day -> Rs 450 (45000 paise)
    up30 = c.put("/admin/agent-pricing/30", json={"price_per_pin_paise": 25000, "note": "Nov revision"}, headers=h)
    assert up30.status_code == 200 and up30.json()["changed"] is True and up30.json()["version"] == 2
    up60 = c.patch("/admin/agent-pricing/60", json={"price_per_pin_paise": 45000}, headers=h)
    assert up60.status_code == 200 and up60.json()["changed"] is True

    # Invalid updates refused
    assert c.put("/admin/agent-pricing/45", json={"price_per_pin_paise": 25000}, headers=h).status_code == 422
    assert c.put("/admin/agent-pricing/30", json={"price_per_pin_paise": 50}, headers=h).status_code == 422

    # Existing purchase snapshots are NOT altered by admin price updates
    snap30 = c.get("/broker/plan", headers=u1_h).json()
    assert snap30["unit_price_paise"] == 20000 and snap30["total_price_paise"] == 60000
    assert snap30["price_paise"] == 60000 and snap30["duration_days"] == 30
    snap60 = c.get("/broker/plan", headers=u2_h).json()
    assert snap60["unit_price_paise"] == 30000 and snap60["total_price_paise"] == 90000

    # New purchases use the updated admin prices
    u3_h, _ = _user(c)
    _, r30_new = ccavenue_checkout_and_verify(
        c, u3_h, {"kind": "agent", "code": "RESTAMP_AGENT_PIN", "group_ids": chosen[:2], "duration_days": 30}
    )
    assert r30_new["unit_price_paise"] == 25000 and r30_new["total_price_paise"] == 50000


def test_payment_amount_validation_snapshots_and_no_bypass(master, monkeypatch):
    from app.services import cca_avenue as cca_svc

    c, session, _ = master
    ah = fixture_admin_headers(c)
    pins = _by_pin(c)
    chosen = [pins["600009"]["id"], pins["600053"]["id"]]
    _link(session, "600009", "600053")

    agent_h, agent_uid = _user(c)
    grant_test_role(c, agent_uid, "BROKER")
    assert c.post("/users/me/role", json={"role": "BROKER"}, headers=agent_h).status_code == 200
    assert c.post("/subscriptions/bypass", json={"plan_code": "RESTAMP_AGENT_PIN_30"}, headers=agent_h).status_code == 410
    assert c.post("/broker/plans/RESTAMP_AGENT_PIN_30/subscribe", json={"group_ids": chosen}, headers=agent_h).status_code == 410

    enable_ccavenue(monkeypatch)
    # Checkout ignores any client-submitted amount/price and computes 2 * 20000 = 40000
    co = c.post(
        "/payments/cca-avenue/checkout",
        json={
            "kind": "agent",
            "code": "RESTAMP_AGENT_PIN",
            "duration_days": 30,
            "group_ids": chosen,
            "amount_paise": 100,
            "price_paise": 100,
        },
        headers=agent_h,
    )
    assert co.status_code == 200, co.text
    co_body = co.json()
    assert co_body["amount_paise"] == 40000
    assert co_body["plan"]["pin_count"] == 2
    assert co_body["plan"]["unit_price_paise"] == 20000
    assert co_body["plan"]["duration_days"] == 30

    # Even if admin raises 30-day price AFTER checkout order creation, verify uses the order's locked amount
    assert c.put("/admin/agent-pricing/30", json={"price_per_pin_paise": 35000}, headers=ah).status_code == 200

    # Tampered S2S amount (server-to-server check) must be refused (409)
    oid = co_body["order_id"]

    async def _bad_s2s(order_id: str):
        return {"order_status": "Success", "reference_no": "CCA_TAMPER", "order_amt": "1.00", "order_currncy": "INR", "order_no": order_id}

    monkeypatch.setattr(cca_svc, "fetch_order_status", _bad_s2s)
    enc = cca_svc.encrypt(f"order_id={oid}&tracking_id=CCA_TAMPER&order_status=Success", settings.CCAVENUE_WORKING_KEY)
    assert c.post("/payments/cca-avenue/verify", json={"enc_resp": enc}, headers=agent_h).status_code == 409

    # Valid verify succeeds and persists exact purchase snapshot on subscription
    async def _ok_s2s(order_id: str):
        return {"order_status": "Success", "reference_no": "CCA_PIN_OK", "order_amt": "400.00", "order_currncy": "INR", "order_no": order_id}

    monkeypatch.setattr(cca_svc, "fetch_order_status", _ok_s2s)
    enc_ok = cca_svc.encrypt(f"order_id={oid}&tracking_id=CCA_PIN_OK&order_status=Success", settings.CCAVENUE_WORKING_KEY)
    ok = c.post("/payments/cca-avenue/verify", json={"enc_resp": enc_ok}, headers=agent_h)
    assert ok.status_code == 200, ok.text
    vbody = ok.json()
    assert vbody["activated"] is True and vbody["amount_paise"] == 40000
    assert vbody["unit_price_paise"] == 20000 and vbody["total_price_paise"] == 40000

    sub_row = session.execute(
        text(
            "SELECT pin_count, duration_days, unit_price_paise, total_price_paise "
            "FROM subscriptions WHERE user_id=:u AND status='ACTIVE'"
        ),
        {"u": agent_uid},
    ).fetchone()
    assert tuple(sub_row) == (2, 30, 20000, 40000)

    # Webhook activation for 60-day plan at updated price
    u2_h, u2_id = _user(c)
    co60 = c.post(
        "/payments/cca-avenue/checkout",
        json={"kind": "agent", "code": "RESTAMP_AGENT_PIN_60", "group_ids": chosen},
        headers=u2_h,
    ).json()
    assert co60["amount_paise"] == 60000  # 2 * 30000

    async def _ok_wh_s2s(order_id: str):
        return {"order_status": "Success", "reference_no": "CCA_WH60", "order_amt": "600.00", "order_currncy": "INR", "order_no": order_id}

    monkeypatch.setattr(cca_svc, "fetch_order_status", _ok_wh_s2s)
    enc_wh = cca_svc.encrypt(f"order_id={co60['order_id']}&tracking_id=CCA_WH60&order_status=Success", settings.CCAVENUE_WORKING_KEY)
    wh = c.post("/payments/cca-avenue/webhook", data={"encResp": enc_wh})
    assert wh.status_code == 200 and wh.json() == {"status": "ok"}
    p60 = c.get("/broker/plan", headers=u2_h).json()
    assert p60["duration_days"] == 60 and p60["total_price_paise"] == 60000 and len(p60["group_ids"]) == 2
    assert session.execute(
        text("SELECT COUNT(*) FROM broker_postcode_access_current WHERE broker_user_id=:u"), {"u": u2_id}
    ).scalar() == 2


# --------------------------------------------------------- Authorization & RBAC ---

def test_unauthorized_admin_location_and_pricing_operations(master):
    c, session, _ = master
    ah = fixture_admin_headers(c)
    rec = _record_by_name(c, ah, "600009", "Fort St George")

    # Unauthenticated -> 401
    assert c.patch(f"/admin/location-master/{rec['id']}", json={"locality_name": "X"}).status_code == 401
    assert c.delete(f"/admin/location-master/{rec['id']}").status_code == 401
    assert c.get("/admin/agent-pricing").status_code == 401
    assert c.put("/admin/agent-pricing/30", json={"price_per_pin_paise": 25000}).status_code == 401

    # Ordinary user -> 403
    uh, _ = _user(c)
    assert c.patch(f"/admin/location-master/{rec['id']}", json={"locality_name": "X"}, headers=uh).status_code == 403
    assert c.delete(f"/admin/location-master/{rec['id']}", headers=uh).status_code == 403
    assert c.get("/admin/agent-pricing", headers=uh).status_code == 403
    assert c.put("/admin/agent-pricing/30", json={"price_per_pin_paise": 25000}, headers=uh).status_code == 403

    # Reviewer admin lacks settings.configure_platform and reports.view -> 403
    rev_h = _admin_with_role(c, session, "LISTING_REVIEWER")
    assert c.patch(f"/admin/location-master/{rec['id']}", json={"locality_name": "X"}, headers=rev_h).status_code == 403
    assert c.delete(f"/admin/location-master/{rec['id']}", headers=rev_h).status_code == 403
    assert c.get("/admin/agent-pricing", headers=rev_h).status_code == 403
    assert c.put("/admin/agent-pricing/30", json={"price_per_pin_paise": 25000}, headers=rev_h).status_code == 403

    # Operations Manager has reports.view (can view pricing) but not settings.configure_platform (cannot mutate)
    ops_h = _admin_with_role(c, session, "OPERATIONS_MANAGER")
    assert c.get("/admin/agent-pricing", headers=ops_h).status_code == 200
    assert c.put("/admin/agent-pricing/30", json={"price_per_pin_paise": 25000}, headers=ops_h).status_code == 403
    assert c.patch(f"/admin/location-master/{rec['id']}", json={"locality_name": "X"}, headers=ops_h).status_code == 403
