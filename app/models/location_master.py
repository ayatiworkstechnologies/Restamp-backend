"""Agent Location Master (alembic b8d4f0a2c6e1).

Three separate facts:
  - location_master_records  every individual locality record (Sheet 1,
                             "Original Location Master"). Append-only: the
                             application never updates or deletes a row.
  - agent_location_groups    one selectable agent location per PIN code
                             (Sheet 2, "Agent Location Selection"). Associated
                             localities and the display name are DERIVED from
                             the records; only the primary name is stored.
                             postcode_id is the stable link to the existing
                             postcodes row, which agent grants already use, so
                             adding localities never invalidates a selection.
  - broker_postcode_access_*  agent selections (unchanged tables).

Versioning: every committed change bumps location_master_state.committed_version;
rows carry the version they arrived in. Agents only see rows whose version
is <= published_version, i.e. what the published workbook contains.
location_publish_log records each workbook publication for crash recovery.
"""
from sqlalchemy import Boolean, Column, DateTime, Enum, Float, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects import mysql
from sqlalchemy.sql import func

from .users import Base

# The three fixed Chennai zones (optional outside Chennai).
CHENNAI_ZONES = ("North Chennai", "Central Chennai", "South Chennai")
VERIFICATION_STATUSES = ("UNVERIFIED", "VERIFIED", "REJECTED")
COORDINATE_SOURCES = ("NONE", "VERIFIED_ADMIN", "GEOCODED_CENTROID", "APPROXIMATE")


class LocationMasterRecord(Base):
    __tablename__ = "location_master_records"
    id = Column(mysql.BIGINT(unsigned=True), primary_key=True, autoincrement=True)
    # "Record ID" in Sheet 1: the source S.No. for seed rows, then max + 1.
    record_no = Column(Integer, nullable=False, unique=True)
    raw_name = Column(String(255), nullable=False)       # exactly as given
    display_name = Column(String(255), nullable=False)   # whitespace-normalised
    pincode = Column(String(6), nullable=False)
    state = Column(String(100), nullable=False, default="Tamil Nadu", server_default="Tamil Nadu")
    district = Column(String(100), nullable=False, default="Chennai", server_default="Chennai")
    city = Column(String(100), nullable=True, default="Chennai", server_default="Chennai")
    zone = Column(Enum(*CHENNAI_ZONES, name="chennai_zone"), nullable=True)
    source = Column(Enum("SEED", "ADMIN", "IMPORT", name="location_record_source"), nullable=False)
    verification_status = Column(
        Enum(*VERIFICATION_STATUSES, name="location_verification_status"),
        nullable=False,
        default="VERIFIED",
        server_default="VERIFIED",
    )
    # ADMIN/IMPORT rows: "<name key>|<pincode>|<district key>" — stops duplicate locality+PIN.
    dedupe_key = Column(String(300), nullable=True, unique=True)
    idempotency_key = Column(String(64), nullable=True, unique=True)
    version = Column(Integer, nullable=False)
    is_active = Column(Boolean, nullable=False, default=True, server_default="1")
    created_by = Column(mysql.BIGINT(unsigned=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime, server_default=func.current_timestamp(), nullable=False)
    updated_at = Column(DateTime, nullable=True)
    archived_at = Column(DateTime, nullable=True)
    __table_args__ = (
        Index("idx_lmr_pincode", "pincode"),
        Index("idx_lmr_version", "version"),
        Index("idx_lmr_district", "district"),
        Index("idx_lmr_verification", "verification_status"),
    )


class AgentLocationGroup(Base):
    __tablename__ = "agent_location_groups"
    id = Column(mysql.BIGINT(unsigned=True), primary_key=True, autoincrement=True)
    pincode = Column(String(6), nullable=False, unique=True)
    postcode_id = Column(
        mysql.BIGINT(unsigned=True),
        ForeignKey("postcodes.id", ondelete="RESTRICT", onupdate="RESTRICT"),
        # d0f6b2c4e8a3: NULL until this PIN has a postcodes row. Seeding and
        # admin additions only link existing rows; a row is created only when
        # coverage is granted (location_master.ensure_group_postcode).
        nullable=True,
        unique=True,
    )
    primary_name = Column(String(255), nullable=False)
    state = Column(String(100), nullable=False, default="Tamil Nadu", server_default="Tamil Nadu")
    district = Column(String(100), nullable=False, default="Chennai", server_default="Chennai")
    city = Column(String(100), nullable=True, default="Chennai", server_default="Chennai")
    zone = Column(Enum(*CHENNAI_ZONES, name="chennai_zone"), nullable=True)
    latitude = Column(Float, nullable=True)
    longitude = Column(Float, nullable=True)
    coordinate_source = Column(
        Enum(*COORDINATE_SOURCES, name="location_coordinate_source"),
        nullable=False,
        default="NONE",
        server_default="NONE",
    )
    verification_status = Column(
        Enum(*VERIFICATION_STATUSES, name="location_verification_status"),
        nullable=False,
        default="VERIFIED",
        server_default="VERIFIED",
    )
    needs_review = Column(Boolean, nullable=False, default=False, server_default="0")
    # d0f6b2c4e8a3: False hides the group from NEW selection (agent options,
    # plan purchases, trial); existing coverage grants are never touched.
    is_active = Column(Boolean, nullable=False, default=True, server_default="1")
    created_version = Column(Integer, nullable=False)
    updated_version = Column(Integer, nullable=False)
    created_at = Column(DateTime, server_default=func.current_timestamp(), nullable=False)
    updated_at = Column(DateTime, server_default=func.current_timestamp(), nullable=False)
    __table_args__ = (
        Index("idx_alg_version", "created_version"),
        Index("idx_alg_district", "district"),
        Index("idx_alg_verification", "verification_status"),
    )


class LocationMasterState(Base):
    __tablename__ = "location_master_state"
    id = Column(Integer, primary_key=True)  # always 1
    committed_version = Column(Integer, nullable=False, default=0)
    published_version = Column(Integer, nullable=False, default=0)
    # Set when reconciliation finds a workbook it must not overwrite;
    # admin additions are refused until an operator resolves it.
    blocked_reason = Column(String(500), nullable=True)
    updated_at = Column(DateTime, server_default=func.current_timestamp(), nullable=False)


class LocationPublishLog(Base):
    __tablename__ = "location_publish_log"
    id = Column(mysql.BIGINT(unsigned=True), primary_key=True, autoincrement=True)
    version = Column(Integer, nullable=False, unique=True)
    status = Column(Enum("PENDING", "PUBLISHED", "FAILED", name="location_publish_status"), nullable=False)
    file_sha256 = Column(String(64), nullable=True)
    error = Column(Text, nullable=True)
    created_at = Column(DateTime, server_default=func.current_timestamp(), nullable=False)
    published_at = Column(DateTime, nullable=True)


class DealerCoverageState(Base):
    """p2q3r4s5t6u7: Admin dealer coverage, level 1 (state / UT).

    ``selected`` is the Admin's saved draft; ``is_active`` is the LIVE value
    Dealers are served (copied from ``selected`` on publish, or set directly
    by an immediate deactivate/reactivate). An inactive state blocks every
    district under it without losing the district choices."""
    __tablename__ = "dealer_coverage_states"
    id = Column(mysql.BIGINT(unsigned=True), primary_key=True, autoincrement=True)
    state_id = Column(mysql.BIGINT(unsigned=True), ForeignKey("states.id", ondelete="RESTRICT", onupdate="CASCADE"), nullable=False, unique=True)
    selected = Column(Boolean, nullable=False, default=False, server_default="0")
    is_active = Column(Boolean, nullable=False, default=False, server_default="0")
    published_at = Column(DateTime, nullable=True)
    updated_by = Column(mysql.BIGINT(unsigned=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime, server_default=func.current_timestamp(), nullable=False)
    updated_at = Column(DateTime, server_default=func.current_timestamp(), nullable=False)


class DealerCoverageDistrict(Base):
    """p2q3r4s5t6u7: Admin dealer coverage, level 2 (district of ONE state).

    The district is identified by its parent ``state_id`` plus a normalised
    ``district_key`` (location_master.name_key), so equal district names in
    different states never collide. There is deliberately NO PIN-level row:
    every verified, published, active PIN group in an active district is
    available automatically, including PINs added later."""
    __tablename__ = "dealer_coverage_districts"
    id = Column(mysql.BIGINT(unsigned=True), primary_key=True, autoincrement=True)
    state_id = Column(mysql.BIGINT(unsigned=True), ForeignKey("states.id", ondelete="RESTRICT", onupdate="CASCADE"), nullable=False)
    district_name = Column(String(100), nullable=False)
    district_key = Column(String(100), nullable=False)
    selected = Column(Boolean, nullable=False, default=False, server_default="0")
    is_active = Column(Boolean, nullable=False, default=False, server_default="0")
    published_at = Column(DateTime, nullable=True)
    deactivated_at = Column(DateTime, nullable=True)
    updated_by = Column(mysql.BIGINT(unsigned=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime, server_default=func.current_timestamp(), nullable=False)
    updated_at = Column(DateTime, server_default=func.current_timestamp(), nullable=False)
    __table_args__ = (
        UniqueConstraint("state_id", "district_key", name="uk_dcd_state_district"),
        Index("idx_dcd_active", "is_active"),
    )


class DistrictMaster(Base):
    """q3r4s5t6u7v8: India-wide district master (state -> district).

    What Admin may SELECT for Dealer coverage, independent of whether any
    area records were imported yet. Loaded from an authoritative file
    (scripts/import_district_master.py, e.g. the LGD district list) and from
    districts already known to Restamp. Never a source of Dealer areas: those
    come only from verified, published location_master_records."""
    __tablename__ = "district_master"
    id = Column(mysql.BIGINT(unsigned=True), primary_key=True, autoincrement=True)
    state_id = Column(mysql.BIGINT(unsigned=True), ForeignKey("states.id", ondelete="RESTRICT", onupdate="CASCADE"), nullable=False)
    name = Column(String(100), nullable=False)
    name_key = Column(String(100), nullable=False)
    lgd_code = Column(String(20), nullable=True, unique=True)
    source = Column(String(50), nullable=False, default="IMPORT", server_default="IMPORT")
    is_active = Column(Boolean, nullable=False, default=True, server_default="1")
    created_at = Column(DateTime, server_default=func.current_timestamp(), nullable=False)
    __table_args__ = (UniqueConstraint("state_id", "name_key", name="uk_district_master_state_key"),)
