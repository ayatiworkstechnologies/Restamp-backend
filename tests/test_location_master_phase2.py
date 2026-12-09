"""Isolated in-memory unit tests for Phase 2 Tamil Nadu Location Master.

Never connects to production, restamp_dev, or restamp_test. Uses SQLite
in-memory + a temporary workbook path to verify import preview, deduplication,
unverified-unpublished isolation, Chennai preservation, verification, and
coordinates without touching any shared database.
"""
from __future__ import annotations

import contextlib
import tempfile
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from app.models.location_master import (
    AgentLocationGroup,
    DealerCoverageDistrict,
    DealerCoverageState,
    DistrictMaster,
    LocationMasterRecord,
    LocationMasterState,
)
from app.models import AuditLog, City, District, Postcode, State
from app.models.users import Base
from app.services import location_master as lm


def _make_session():
    from sqlalchemy import Integer, text

    engine = create_engine("sqlite:///:memory:")
    test_tables = (
        Postcode.__table__,
        LocationMasterState.__table__,
        LocationMasterRecord.__table__,
        AgentLocationGroup.__table__,
        AuditLog.__table__,
        State.__table__,
        City.__table__,
        District.__table__,
        DealerCoverageState.__table__,
        DealerCoverageDistrict.__table__,
        DistrictMaster.__table__,
    )
    for tbl in test_tables:
        for col in tbl.columns:
            if "mysql" in type(col.type).__module__:
                col.type = Integer()
            if col.server_default is not None and "ON UPDATE" in str(getattr(col.server_default, "arg", "")):
                col.server_default = text("CURRENT_TIMESTAMP")

    with engine.begin() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys = OFF")
        for tbl in test_tables:
            tbl.create(bind=conn, checkfirst=True)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    return SessionLocal()


@contextlib.contextmanager
def _noop_lock(_db):
    yield


def test_phase2_tamil_nadu_import_verify_coordinates_and_chennai_preservation():
    db = _make_session()
    with tempfile.TemporaryDirectory() as tmpdir:
        wb_path = Path(tmpdir) / "agent_location_master.xlsx"
        db.add(LocationMasterState(id=1, committed_version=1, published_version=1))
        # p2q3r4s5t6u7: Admin has made Chennai and Coimbatore (Tamil Nadu) live.
        db.add(State(id=23, name="Tamil Nadu", code="TN"))
        db.add(DealerCoverageState(state_id=23, selected=True, is_active=True))
        db.add(DealerCoverageDistrict(state_id=23, district_name="Chennai", district_key="chennai",
                                      selected=True, is_active=True))
        db.add(DealerCoverageDistrict(state_id=23, district_name="Coimbatore", district_key="coimbatore",
                                      selected=True, is_active=True))
        db.add(
            LocationMasterRecord(
                id=1,
                record_no=1,
                raw_name="Tondiarpet",
                display_name="Tondiarpet",
                pincode="600021",
                state="Tamil Nadu",
                district="Chennai",
                city="Chennai",
                zone="North Chennai",
                source="SEED",
                verification_status="VERIFIED",
                version=1,
                is_active=True,
            )
        )
        db.add(
            AgentLocationGroup(
                id=101,
                pincode="600021",
                primary_name="Tondiarpet",
                state="Tamil Nadu",
                district="Chennai",
                city="Chennai",
                zone="North Chennai",
                verification_status="VERIFIED",
                is_active=True,
                created_version=1,
                updated_version=1,
            )
        )
        db.commit()

        def _fake_publish(sess, _path, ver):
            st_row = sess.query(LocationMasterState).filter_by(id=1).one()
            st_row.published_version = ver
            sess.commit()
            return "sha-test"

        with (
            patch.object(lm, "master_lock", _noop_lock),
            patch.object(lm, "workbook_path", return_value=wb_path),
            patch.object(lm, "_require_storage", return_value=wb_path),
            patch.object(lm, "_check_writable", return_value=None),
            patch.object(lm, "_commit_and_publish", side_effect=_fake_publish) as mock_pub,
        ):
            # 1. Preview detects duplicate, district conflict, error, and valid Coimbatore row
            prev = lm.preview_import(
                db,
                [
                    {"locality_name": "Tondiarpet", "pincode": "600021", "district": "Chennai", "zone": "North Chennai"},
                    {"locality_name": "WrongDist", "pincode": "600021", "district": "Coimbatore"},
                    {"locality_name": "BadPin", "pincode": "123", "district": "Coimbatore"},
                    {"locality_name": "RS Puram", "pincode": "641002", "district": "Coimbatore", "city": "Coimbatore"},
                ],
            )
            assert prev["duplicate_count"] == 1
            assert prev["conflict_count"] == 1
            assert prev["error_count"] == 1
            assert prev["valid_count"] == 1

            # 2. Import inserts Coimbatore as UNVERIFIED and does NOT publish it
            imp = lm.import_records(
                db,
                1,
                [{"locality_name": "RS Puram", "pincode": "641002", "district": "Coimbatore", "city": "Coimbatore"}],
            )
            assert imp["imported_count"] == 1
            assert imp["created_groups"] == 1
            assert mock_pub.call_count == 0

            # Public/Dealer list_groups must ONLY see Chennai, NOT unverified Coimbatore
            pub_groups = lm.list_groups(db, admin=False)
            assert [g["pincode"] for g in pub_groups["items"]] == ["600021"]
            assert pub_groups["items"][0]["id"] == 101

            # Unverified Coimbatore group cannot be resolved for purchase
            cbe_group = db.query(AgentLocationGroup).filter_by(pincode="641002").one()
            found, unknown = lm.resolve_group_ids(db, [101, cbe_group.id])
            assert [g.id for g in found] == [101]
            assert unknown == [cbe_group.id]

            # 3. Verify Coimbatore record -> activates & publishes
            cbe_rec = db.query(LocationMasterRecord).filter_by(pincode="641002").one()
            lm.verify_record(db, 1, cbe_rec.id, approved=True)
            assert mock_pub.call_count == 1

            pub_after = lm.list_groups(db, admin=False)
            assert sorted(g["pincode"] for g in pub_after["items"]) == ["600021", "641002"]
            assert lm.list_groups(db, district="Coimbatore", admin=False)["total"] == 1

            # 4. Set verified coordinates on Coimbatore group (Chennai 101 preserved)
            coord_res = lm.set_group_coordinates(
                db,
                1,
                cbe_group.id,
                latitude=11.0089,
                longitude=76.9504,
                coordinate_source="VERIFIED_ADMIN",
            )
            assert coord_res["group"]["latitude"] == 11.0089
            assert coord_res["group"]["coordinate_source"] == "VERIFIED_ADMIN"
            assert db.query(AgentLocationGroup).filter_by(id=101).one().primary_name == "Tondiarpet"
    db.close()


if __name__ == "__main__":
    test_phase2_tamil_nadu_import_verify_coordinates_and_chennai_preservation()
    print("OK")
