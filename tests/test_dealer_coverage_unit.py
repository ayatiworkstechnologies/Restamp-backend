"""Isolated (SQLite in-memory) tests for Admin district-based Dealer coverage.

Never connects to MySQL (restamp_dev / restamp_test / production). Exercises
services/dealer_coverage.py together with the two Dealer gates in
services/location_master.py (list_groups and resolve_group_ids), which every
checkout, payment verify/activation and simulated purchase path uses.
"""
from __future__ import annotations

import pytest
from fastapi import HTTPException

from app.models import State
from app.models.location_master import (
    AgentLocationGroup,
    DealerCoverageDistrict,
    LocationMasterRecord,
    LocationMasterState,
)
from app.services import dealer_coverage as cov
from app.services import location_master as lm
from tests.test_location_master_phase2 import _make_session

ADMIN = 1
TN, KA = 23, 11
_rec_no = {"n": 0}


def _pin(db, gid, pin, state, district, *, status="VERIFIED", version=1, name=None):
    _rec_no["n"] += 1
    db.add(LocationMasterRecord(
        id=gid, record_no=_rec_no["n"], raw_name=name or f"Loc {pin}", display_name=name or f"Loc {pin}",
        pincode=pin, state=state, district=district, city=district, source="IMPORT",
        verification_status=status, version=version, is_active=True,
    ))
    db.add(AgentLocationGroup(
        id=gid, pincode=pin, primary_name=name or f"Loc {pin}", state=state, district=district, city=district,
        verification_status=status, is_active=True, created_version=version, updated_version=version,
    ))


@pytest.fixture()
def db():
    s = _make_session()
    s.add(LocationMasterState(id=1, committed_version=1, published_version=1))
    s.add(State(id=TN, name="Tamil Nadu", code="TN"))
    s.add(State(id=KA, name="Karnataka", code="KA"))
    s.add(State(id=5, name="Kerala", code="KL"))
    _pin(s, 1, "600021", "Tamil Nadu", "Chennai")
    _pin(s, 2, "600028", "Tamil Nadu", "Chennai")
    _pin(s, 3, "641002", "Tamil Nadu", "Coimbatore")
    _pin(s, 4, "560001", "Karnataka", "Bengaluru Urban")
    _pin(s, 5, "600099", "Tamil Nadu", "Chennai", status="UNVERIFIED")
    _pin(s, 6, "600098", "Tamil Nadu", "Chennai", status="REJECTED")
    _pin(s, 7, "600097", "Tamil Nadu", "Chennai", version=2)  # verified, not yet published
    # Same district NAME under a different state must never match TN/Chennai.
    _pin(s, 8, "560099", "Karnataka", "Chennai")
    s.commit()
    yield s
    s.close()


def _dealer_pins(db, **kw):
    return sorted(g["pincode"] for g in lm.list_groups(db, **kw)["items"])


def _buyable(db, ids):
    found, _unknown = lm.resolve_group_ids(db, ids)
    return sorted(g.pincode for g in found)


def _configure(db):
    cov.save_selection(db, ADMIN, [TN, KA], [
        {"state_id": TN, "district": "Chennai"},
        {"state_id": TN, "district": "Coimbatore"},
        {"state_id": KA, "district": "Bengaluru Urban"},
    ])
    cov.publish(db, ADMIN)
    db.commit()


def _district(db, state_id, key):
    return db.query(DealerCoverageDistrict).filter_by(state_id=state_id, district_key=key).one()


def test_save_and_publish_updates_coverage_state_without_gating_pin_groups(db):
    assert sorted(_dealer_pins(db)) == ["560001", "560099", "600021", "600028", "641002"]
    cov.save_selection(db, ADMIN, [TN], [{"state_id": TN, "district": "Chennai"}])
    db.commit()
    assert cov.live_keys(db) == set(), "a saved draft is not live in coverage"
    assert cov.overview(db)["unpublished_changes"] is True
    cov.publish(db, ADMIN)
    db.commit()
    assert cov.live_keys(db) == {("tamil nadu", "chennai")}
    assert cov.overview(db)["unpublished_changes"] is False


def test_multiple_states_and_districts_overview(db):
    _configure(db)
    assert cov.live_keys(db) == {("tamil nadu", "chennai"), ("tamil nadu", "coimbatore"), ("karnataka", "bengaluruurban")}
    # Verified + published PIN groups remain directly available for Dealer PIN selection.
    assert _dealer_pins(db) == ["560001", "560099", "600021", "600028", "641002"]
    data = lm.list_groups(db)
    assert len(data["items"]) == 5
    ov = cov.overview(db)
    assert ov["live_pin_count"] == 4
    by_state = {s["state"]: {d["district"]: d for d in s["districts"]} for s in ov["states"]}
    assert set(by_state) == {"Tamil Nadu", "Karnataka"}
    assert by_state["Tamil Nadu"]["Chennai"]["eligible_pins"] == 2
    assert by_state["Tamil Nadu"]["Chennai"]["pending_records"] == 1


def test_districts_are_bound_to_their_parent_state(db):
    _configure(db)
    assert ("karnataka", "chennai") not in cov.live_keys(db)
    with pytest.raises(HTTPException) as e:
        cov.save_selection(db, ADMIN, [KA], [{"state_id": KA, "district": "Coimbatore"}])
    assert e.value.status_code == 422  # not in Karnataka's catalogue
    with pytest.raises(HTTPException):
        cov.save_selection(db, ADMIN, [KA], [{"state_id": TN, "district": "Chennai"}])  # state not selected
    districts = cov.admin_districts(db, TN)
    assert {d["district"] for d in districts["items"]} >= {"Chennai", "Coimbatore"}
    assert all(d["state_id"] == TN for d in districts["items"])


def test_duplicate_district_selection_collapses(db):
    cov.save_selection(db, ADMIN, [TN, TN], [
        {"state_id": TN, "district": "Chennai"}, {"state_id": TN, "district": " chennai "},
    ])
    db.commit()
    assert db.query(DealerCoverageDistrict).filter_by(state_id=TN).count() == 1


def test_unverified_rejected_and_unpublished_pins_never_available(db):
    _configure(db)
    pins = _dealer_pins(db)
    for pin in ("600099", "600098", "600097"):
        assert pin not in pins
    assert _buyable(db, [5, 6, 7]) == []


def test_newly_published_pin_appears_automatically(db):
    _configure(db)
    assert "600097" not in _dealer_pins(db)
    db.query(LocationMasterState).filter_by(id=1).one().published_version = 2
    db.commit()
    assert "600097" in _dealer_pins(db)
    assert _buyable(db, [7]) == ["600097"]
    assert db.query(DealerCoverageDistrict).count() == 3


def test_admin_cannot_select_individual_pins(db):
    # The selection API only knows states and districts; a PIN is not a district.
    with pytest.raises(HTTPException):
        cov.save_selection(db, ADMIN, [TN], [{"state_id": TN, "district": "600021"}])
    from app.routers import admin

    paths = [r.path for r in admin.router.routes if "dealer-coverage" in r.path]
    assert paths and not any("pin" in p.lower() for p in paths)


def test_district_deactivation_updates_coverage_state_without_breaking_pin_groups(db):
    _configure(db)
    cbe = _district(db, TN, "coimbatore")
    cov.set_district_active(db, ADMIN, cbe.id, False)
    db.commit()
    assert ("tamil nadu", "coimbatore") not in cov.live_keys(db)
    assert cbe.deactivated_at is not None
    assert _buyable(db, [3]) == ["641002"]  # PIN-group purchase path stays available
    cov.set_district_active(db, ADMIN, cbe.id, True)
    db.commit()
    assert ("tamil nadu", "coimbatore") in cov.live_keys(db)


def test_unpublishing_a_district_via_draft_updates_live_keys(db):
    _configure(db)
    cov.save_selection(db, ADMIN, [TN, KA], [
        {"state_id": TN, "district": "Chennai"}, {"state_id": KA, "district": "Bengaluru Urban"},
    ])
    db.commit()
    assert ("tamil nadu", "coimbatore") in cov.live_keys(db), "still live until publish"
    cov.publish(db, ADMIN)
    db.commit()
    assert ("tamil nadu", "coimbatore") not in cov.live_keys(db)


def test_state_deactivation_blocks_its_districts_in_coverage_and_keeps_choices(db):
    _configure(db)
    cov.set_state_active(db, ADMIN, KA, False)
    db.commit()
    assert ("karnataka", "bengaluruurban") not in cov.live_keys(db)
    assert _district(db, KA, "bengaluruurban").selected is True
    cov.set_state_active(db, ADMIN, KA, True)
    db.commit()
    assert ("karnataka", "bengaluruurban") in cov.live_keys(db)


def test_reactivating_district_of_inactive_state_reactivates_state(db):
    _configure(db)
    cov.set_state_active(db, ADMIN, KA, False)
    blr = _district(db, KA, "bengaluruurban")
    cov.set_district_active(db, ADMIN, blr.id, True)
    db.commit()
    assert ("karnataka", "bengaluruurban") in cov.live_keys(db)


def test_bootstrap_never_overrides_admin_choice(db):
    assert cov.bootstrap_live(db, "Tamil Nadu", "Chennai") is True
    db.commit()
    assert ("tamil nadu", "chennai") in cov.live_keys(db)
    cov.set_district_active(db, ADMIN, _district(db, TN, "chennai").id, False)
    db.commit()
    assert cov.bootstrap_live(db, "Tamil Nadu", "Chennai") is False
    assert cov.live_keys(db) == set()
    assert cov.bootstrap_live(db, "Atlantis", "Chennai") is False


def test_admin_states_lists_every_state_with_status(db):
    _configure(db)
    rows = {s["name"]: s for s in cov.admin_states(db)}
    assert set(rows) == {"Tamil Nadu", "Karnataka", "Kerala"}
    assert rows["Tamil Nadu"]["is_active"] and rows["Tamil Nadu"]["active_districts"] == 2
    assert not rows["Kerala"]["selected"]
    assert [s["name"] for s in cov.admin_states(db, "karn")] == ["Karnataka"]


def test_district_master_import_and_selection_without_areas(db):
    out = cov.import_district_master(db, [
        {"state": "Karnataka", "district": "Mysuru", "lgd_code": "577"},
        {"state": "KA", "district": "Bengaluru Urban"},
        {"state": "Karnataka", "district": " mysuru "},          # duplicate key -> skipped
        {"state": "Atlantis", "district": "Nowhere"},             # unknown state -> error
        {"state": "Kerala", "district": "Ernakulam", "lgd_code": "577"},  # duplicate code -> error
    ])
    db.commit()
    assert out["added"] == 2 and out["skipped_existing"] == 1 and len(out["errors"]) == 2
    names = {d["district"] for d in cov.admin_districts(db, KA)["items"]}
    assert {"Mysuru", "Bengaluru Urban", "Chennai"} <= names  # Chennai: KA record in fixture
    combined = cov.admin_districts_multi(db, [TN, KA])["items"]
    assert {(d["district"], d["state"]) for d in combined} >= {("Chennai", "Tamil Nadu"), ("Mysuru", "Karnataka")}
    cov.save_selection(db, ADMIN, [KA], [{"state_id": KA, "district": "Mysuru"}])
    cov.publish(db, ADMIN)
    db.commit()
    assert cov.live_keys(db) == {("karnataka", "mysuru")}
