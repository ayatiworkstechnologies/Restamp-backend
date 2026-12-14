"""Agent Location Master admin management on the canonical tables
(d0f6b2c4e8a3): edit, activate / deactivate, auditing, no-op repeats, the
frontend API contract and the paid-coverage boundary.

Uses the seeded ``master`` fixture from test_location_master (workbook in a
per-test temp dir; every test rolled back by the client fixture).
"""
from __future__ import annotations

import hashlib
import json

from openpyxl import load_workbook
from sqlalchemy import text

from app.services import location_master as lm
from tests.conftest import ccavenue_checkout_and_verify, enable_ccavenue, fixture_admin_headers
from tests.test_location_master import _add, _by_pin, _groups, _link, _user, master  # noqa: F401  (fixture)

_PUBLIC_ITEM_KEYS = {
    "id",
    "pincode",
    "primary_name",
    "zone",
    "localities",
    "locality_count",
    "display_name",
    "state",
    "district",
    "city",
    "latitude",
    "longitude",
    "coordinate_source",
    "verification_status",
}


def _audits(session, action):
    return session.execute(text("SELECT COUNT(*) FROM audit_logs WHERE action = :a"), {"a": action}).scalar()


def _admin_group(c, h, pin):
    rows = c.get("/admin/location-master/groups", params={"q": pin}, headers=h).json()["items"]
    return next(g for g in rows if g["pincode"] == pin)


# --------------------------------------------------------- frontend contract ---

def test_public_agent_groups_contract_is_unchanged(master):
    c, _, _ = master
    body = _groups(c)
    assert set(body) >= {"items", "total", "version", "districts", "states"}
    # p2q3r4s5t6u7: the Chennai zone list is retired from the Dealer catalogue.
    assert "zones" not in body
    assert body["total"] == 112
    for item in body["items"]:
        assert set(item) == _PUBLIC_ITEM_KEYS  # no is_active / needs_review leak


def test_all_active_digest_matches_the_pre_activation_formula(master):
    """An already-published workbook must not be flagged as hand-edited."""
    _, session, _ = master
    recs, groups = lm._snapshot(session, lm.published_version(session))
    old = {
        "records": [[r.record_no, r.raw_name, r.pincode, r.zone] for r in recs],
        "groups": [[g["id"], g["pincode"], g["primary_name"], g["zone"], g["localities"]] for g in lm._group_rows(recs, groups)],
    }
    want = hashlib.sha256(json.dumps(old, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
    assert lm.content_digest(recs, groups) == want


# ---------------------------------------------------------------- edit ---

def test_edit_primary_name_is_audited_once_and_repeat_is_a_noop(master):
    c, session, _ = master
    h = fixture_admin_headers(c)
    g = _admin_group(c, h, "600053")
    v0 = lm.status_summary(session)["committed_version"]
    r = c.patch(f"/admin/location-master/groups/{g['id']}", json={"primary_name": "Ambattur Central"}, headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["changed"] is True and r.json()["group"]["primary_name"] == "Ambattur Central"
    assert _by_pin(c)["600053"]["primary_name"] == "Ambattur Central"
    assert lm.status_summary(session)["committed_version"] == v0 + 1
    assert _audits(session, "LOCATION_GROUP_UPDATE") == 1
    # Original locality records are untouched.
    assert session.execute(text("SELECT COUNT(*) FROM location_master_records")).scalar() == 298
    again = c.patch(f"/admin/location-master/groups/{g['id']}", json={"primary_name": "Ambattur Central"}, headers=h)
    assert again.status_code == 200 and again.json()["changed"] is False
    assert _audits(session, "LOCATION_GROUP_UPDATE") == 1
    assert lm.status_summary(session)["committed_version"] == v0 + 1
    assert lm.reconcile(session)["status"] == "ok"


def test_edit_zone_and_validation(master):
    c, session, _ = master
    h = fixture_admin_headers(c)
    g = _admin_group(c, h, "600020")
    new_zone = "North Chennai" if g["zone"] != "North Chennai" else "South Chennai"
    r = c.patch(f"/admin/location-master/groups/{g['id']}", json={"zone": new_zone}, headers=h)
    assert r.status_code == 200 and r.json()["group"]["zone"] == new_zone
    # Records keep the zone they were given.
    assert session.execute(text("SELECT COUNT(DISTINCT zone) FROM location_master_records WHERE pincode='600020'")).scalar() >= 1
    assert c.patch(f"/admin/location-master/groups/{g['id']}", json={"zone": "West Chennai"}, headers=h).status_code == 422
    assert c.patch(f"/admin/location-master/groups/{g['id']}", json={}, headers=h).status_code == 422
    assert c.patch(f"/admin/location-master/groups/{g['id']}", json={"primary_name": "  "}, headers=h).status_code == 422
    assert c.patch("/admin/location-master/groups/999999", json={"zone": new_zone}, headers=h).status_code == 404


# ------------------------------------------------------ activate / deactivate ---

def test_deactivate_hides_from_new_selection_but_keeps_existing_coverage(master):
    c, session, path = master
    h = fixture_admin_headers(c)
    _link(session, "600020")
    agent_h, _uid = _user(c)
    gid = _by_pin(c)["600020"]["id"]
    assert c.post("/broker/trial", json={"group_id": gid}, headers=agent_h).status_code == 200

    r = c.post(f"/admin/location-master/groups/{gid}/deactivate", headers=h)
    assert r.status_code == 200 and r.json()["changed"] is True
    assert r.json()["group"]["is_active"] is False
    assert _audits(session, "LOCATION_GROUP_DEACTIVATE") == 1

    # Gone from the agent options (list and search), still visible to admins.
    assert "600020" not in _by_pin(c)
    assert all(i["pincode"] != "600020" for i in _groups(c, q="600020")["items"])
    assert _admin_group(c, h, "600020")["is_active"] is False

    # The existing trial coverage is preserved.
    plan = c.get("/broker/plan", headers=agent_h).json()
    assert plan["group_ids"] == [gid]
    assert plan["location_groups"][0]["is_active"] is False

    # A NEW grant of the inactive group is refused.
    other_h, _ = _user(c)
    assert c.post("/broker/trial", json={"group_id": gid}, headers=other_h).status_code == 422

    # Published workbook omits it from Sheet 2 and reconciles cleanly.
    wb = load_workbook(path, read_only=True)
    pins = {str(row[3]) for row in wb[lm.SHEET_GROUPS].iter_rows(min_row=2, values_only=True)}
    wb.close()
    assert "600020" not in pins and len(pins) == 111
    assert lm.reconcile(session)["status"] == "ok"

    # Repeat = no-op (no audit); activate restores.
    assert c.post(f"/admin/location-master/groups/{gid}/deactivate", headers=h).json()["changed"] is False
    assert _audits(session, "LOCATION_GROUP_DEACTIVATE") == 1
    assert c.post(f"/admin/location-master/groups/{gid}/activate", headers=h).json()["changed"] is True
    assert _audits(session, "LOCATION_GROUP_ACTIVATE") == 1
    assert "600020" in _by_pin(c)
    assert c.post("/broker/trial", json={"group_id": gid}, headers=other_h).status_code == 200


def test_adding_a_locality_to_an_inactive_pin_keeps_it_inactive(master):
    c, _, _ = master
    h = fixture_admin_headers(c)
    gid = _by_pin(c)["600053"]["id"]
    c.post(f"/admin/location-master/groups/{gid}/deactivate", headers=h)
    r = _add(c, h, "Ambattur North", "600053", "North Chennai")
    assert r.status_code == 201, r.text
    assert "600053" not in _by_pin(c)
    assert "Ambattur North" in _admin_group(c, h, "600053")["localities"]


def test_admin_management_authorization(master):
    c, _, _ = master
    agent_h, _ = _user(c)
    gid = _by_pin(c)["600053"]["id"]
    assert c.patch(f"/admin/location-master/groups/{gid}", json={"zone": "North Chennai"}, headers=agent_h).status_code == 403
    assert c.post(f"/admin/location-master/groups/{gid}/deactivate", headers=agent_h).status_code == 403
    assert c.post(f"/admin/location-master/groups/{gid}/activate", headers=agent_h).status_code == 403
    assert c.get("/admin/location-master/groups", headers=agent_h).status_code == 403
    assert c.post(f"/admin/location-master/groups/{gid}/deactivate").status_code in (401, 403)


# ------------------------------------------------------------ paid coverage ---

def test_browsing_locations_grants_nothing(master):
    c, session, _ = master
    agent_h, uid = _user(c)
    before = session.execute(text("SELECT COUNT(*) FROM broker_postcode_access_current WHERE broker_user_id = :u"), {"u": uid}).scalar()
    _groups(c)
    c.get("/locations/agent-groups", params={"q": "600053"}, headers=agent_h)
    after = session.execute(text("SELECT COUNT(*) FROM broker_postcode_access_current WHERE broker_user_id = :u"), {"u": uid}).scalar()
    assert before == after == 0
    assert c.get("/broker/plan", headers=agent_h).json()["has_plan"] is False


# ------------------------------------------- unlinked PINs (grant-time postcodes) ---

def _pc_count(session, pin):
    return session.execute(text("SELECT COUNT(*) FROM postcodes WHERE pincode=:p"), {"p": pin}).scalar()


def _unlinked_pin(session):
    row = session.execute(text(
        "SELECT g.pincode FROM agent_location_groups g WHERE g.postcode_id IS NULL "
        "AND NOT EXISTS (SELECT 1 FROM postcodes p WHERE p.pincode = g.pincode) ORDER BY g.pincode LIMIT 1"
    )).first()
    return row[0] if row else None


def test_seeding_and_browsing_create_no_postcodes(master):
    c, session, _ = master
    pin = _unlinked_pin(session)
    if pin is None:
        return  # every master PIN already has a postcodes row in this database
    _groups(c)
    _groups(c, q=pin)
    assert _pc_count(session, pin) == 0


def test_unlinked_group_is_grantable_and_creates_exactly_one_postcode(master):
    c, session, _ = master
    pin = _unlinked_pin(session)
    if pin is None:
        return
    gid = _by_pin(c)[pin]["id"]
    a_h, _ = _user(c)
    r = c.post("/broker/trial", json={"group_id": gid}, headers=a_h)
    assert r.status_code == 200, r.text
    assert r.json()["group_ids"] == [gid]
    assert _pc_count(session, pin) == 1
    linked = session.execute(text("SELECT g.postcode_id = p.id FROM agent_location_groups g JOIN postcodes p "
                                  "ON p.pincode = g.pincode WHERE g.id=:g"), {"g": gid}).scalar()
    assert linked == 1
    # A second agent reuses the same row (no duplicate).
    b_h, _ = _user(c)
    assert c.post("/broker/trial", json={"group_id": gid}, headers=b_h).status_code == 200
    assert _pc_count(session, pin) == 1


def test_checkout_validation_writes_no_postcode(master):
    from app.services import agent_plans as ap

    c, session, _ = master
    pin = _unlinked_pin(session)
    if pin is None:
        return
    gid = _by_pin(c)[pin]["id"]
    ids, _names, unknown, _ = ap._resolve_choice(session, ap.BY_KEY["agent-starter"], [], [gid], materialize=False)
    assert ids == [] and unknown == []
    assert _pc_count(session, pin) == 0


def test_over_limit_choice_creates_no_postcodes(master, monkeypatch):
    c, session, _ = master
    pins = session.execute(text(
        "SELECT g.id, g.pincode FROM agent_location_groups g WHERE g.postcode_id IS NULL "
        "AND NOT EXISTS (SELECT 1 FROM postcodes p WHERE p.pincode = g.pincode) ORDER BY g.pincode LIMIT 6"
    )).fetchall()
    if len(pins) < 6:
        return
    h, _ = _user(c)
    enable_ccavenue(monkeypatch)
    r = c.post("/payments/cca-avenue/checkout",
               json={"kind": "agent", "code": "agent-starter", "group_ids": [p[0] for p in pins]}, headers=h)
    assert r.status_code == 422  # 6 PIN groups > Starter's 5
    assert all(_pc_count(session, p[1]) == 0 for p in pins)


# ------------------------------------------------ owner validation (aliases) ---

def test_owner_secondary_master_name_of_same_pin_is_accepted(master):
    from app.services import owner_listings as ol

    _, session, _ = master
    _link(session, "600053")  # the PIN's postcodes row (primary locality differs)
    pc = session.execute(text("SELECT id FROM postcodes WHERE pincode='600053'")).scalar()
    # "Orgadam" is a published master locality of 600053.
    assert ol._find_or_create_postcode(session, "Chennai", None, "Orgadam", "600053") == pc


def test_owner_locality_of_another_pin_still_mismatches(master):
    import pytest

    from app.services import owner_listings as ol

    _, session, _ = master
    _link(session, "600053")
    other = session.execute(text(
        "SELECT display_name FROM location_master_records WHERE pincode <> '600053' ORDER BY record_no LIMIT 50"
    )).fetchall()
    mine = lm.master_name_keys(session, "600053")
    name = next(n for (n,) in other if lm.name_key(n) not in mine)
    loc_name = session.execute(text("SELECT l.name FROM postcodes p JOIN localities l ON l.id=p.locality_id "
                                    "WHERE p.pincode='600053'")).scalar()
    if lm.name_key(name) == lm.name_key(loc_name):
        return
    with pytest.raises(ValueError, match="different locality"):
        ol._find_or_create_postcode(session, "Chennai", None, name, "600053")


# ------------------------------------------------------- renewal grandfathering ---

def test_renewing_existing_multi_pin_coverage_is_grandfathered(master, monkeypatch):
    """Two PINs under ONE locality used one slot before the PIN rule. Renewing
    exactly that coverage must pass; adding new coverage on top must not."""
    from app.models import Postcode
    from app.services.localities import _create_locality

    c, session, _ = master
    shared, singles = ("600053", "600001"), ("600004", "600020", "600099", "600002")
    if any(_pc_count(session, p) for p in shared):
        return  # cannot build the shared-locality case on this database
    loc = _create_locality(session, "Grandfather Nagar", "Chennai")
    for p in shared:
        session.add(Postcode(locality_id=loc.id, pincode=p))
    session.flush()
    _link(session, *singles)
    pins = shared + singles
    pc_ids = [i for (i,) in session.execute(text(
        "SELECT id FROM postcodes WHERE pincode IN :p").bindparams(__import__("sqlalchemy").bindparam("p", expanding=True)),
        {"p": list(pins)})]
    h, uid = _user(c)
    for pid in pc_ids:  # existing coverage granted under the previous rule
        session.execute(text("INSERT INTO broker_postcode_access_current (broker_user_id, postcode_id, granted_by) "
                             "VALUES (:u, :p, :u)"), {"u": uid, "p": pid})
    session.flush()
    by_pin = _by_pin(c)
    same = [by_pin[p]["id"] for p in pins]  # 6 PIN groups, 5 previous-rule slots
    _, vr = ccavenue_checkout_and_verify(
        c, h, {"kind": "agent", "code": "agent-starter", "group_ids": same}, monkeypatch=monkeypatch
    )
    assert vr["activated"] is True
    assert sorted(c.get("/broker/plan", headers=h).json()["group_ids"]) == sorted(same)
    # New coverage during renewal still counts per PIN: one extra group is refused.
    extra = next(g["id"] for p, g in by_pin.items() if p not in pins)
    r = c.post("/payments/cca-avenue/checkout",
               json={"kind": "agent", "code": "agent-starter", "group_ids": same + [extra]}, headers=h)
    assert r.status_code == 422
    # And via add-localities on the active plan.
    assert c.post("/broker/plan/localities", json={"group_ids": [extra]}, headers=h).status_code == 422
