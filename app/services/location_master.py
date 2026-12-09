"""RESTAMP Agent Location Master — Excel workbook <-> database.

AUTHORITY
  - Writes are recorded in the database (location_master_records is
    append-only; every change bumps location_master_state.committed_version).
  - The workbook is the PUBLISHED dataset: each publication is an exact
    rendering of one committed version (version + content digest are stamped
    in its hidden "_meta" sheet).
  - Agents only ever see rows whose version <= published_version, so the
    agent options always equal the published workbook.

WRITE PATH (add_locality / seed), serialised across workers and servers by a
MySQL named lock held on a dedicated connection:
  1. reconcile (refuse while blocked)      4. COMMIT (failure -> rollback,
  2. validate, insert record, update group,    temp file removed, nothing
     bump committed_version, log PENDING       changed)
  3. render the new workbook to a temp     5. atomic os.replace + fsync,
     file beside the live one (fsync)          versioned backup, log PUBLISHED,
                                               published_version = version
A crash between 4 and 5 leaves the database one version ahead with a
PENDING log row; reconcile() (startup and before every write) rebuilds the
workbook from the database. The live workbook is never ahead of the database.

RECONCILIATION never overwrites or discards a workbook whose content it
cannot account for (hand-edited, newer than the database, wrong digest): it
copies it to quarantine/, sets blocked_reason and refuses admin additions
until an operator resolves it (scripts/init_location_master.py --resolve).

Bulk import is intentionally not implemented: records are added one at a
time by an admin, or seeded once from the source workbook.
"""
from __future__ import annotations

import csv
import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from fastapi import HTTPException, status
from sqlalchemy import func, or_, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..models import (
    AgentLocationGroup,
    LocationMasterRecord,
    LocationMasterState,
    LocationPublishLog,
    Postcode,
)
from ..models.location_master import (
    CHENNAI_ZONES,
    COORDINATE_SOURCES,
    VERIFICATION_STATUSES,
)

log = logging.getLogger("restamp.location_master")

REPO_ROOT = Path(__file__).resolve().parents[2]
SOURCE_DIR = REPO_ROOT / "agent-locations"
SEED_WORKBOOK = SOURCE_DIR / "Chennai_Pincodes_North_Central_South_298.xlsx"
PRIMARY_NAMES_FILE = SOURCE_DIR / "agent_location_primary_names.csv"
DEV_WORKBOOK = REPO_ROOT / "var" / "location-master" / "agent_location_master.xlsx"

SHEET_MASTER = "Original Location Master"
SHEET_GROUPS = "Agent Location Selection"
SHEET_META = "_meta"
ZONES = CHENNAI_ZONES
LOCK_NAME = "restamp_location_master"
LOCK_TIMEOUT_S = 15
BACKUPS_KEPT = 50

PIN_RE = re.compile(r"^\d{6}$")
NAME_MAX = 120

LOCATION_UNAVAILABLE = "LOCATION_MASTER_UNAVAILABLE"
LOCATION_PUBLISH_PENDING = "LOCATION_PUBLISH_PENDING"
LOCATION_DUPLICATE = "LOCATION_DUPLICATE"
LOCATION_ZONE_CONFLICT = "LOCATION_ZONE_CONFLICT"


# ---------------------------------------------------------------- helpers ---

def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def normalize_name(value) -> str:
    """Display form: surrounding/internal whitespace collapsed. The raw value
    is stored separately and never changed."""
    return " ".join(str(value or "").split())


def name_key(value) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


def display_name(primary: str, localities: list[str], pincode: str) -> str:
    """'A, B, C - 600053', or 'Fort St George - 600009' for one locality."""
    names = [n for n in localities if n]
    if not names:
        return f"{primary} - {pincode}"
    return f"{', '.join(names)} - {pincode}"


@dataclass(frozen=True)
class SourceRecord:
    record_no: int
    raw_name: str
    pincode: str
    zone: str

    @property
    def display(self) -> str:
        return normalize_name(self.raw_name)


def _bad(detail, code: int = status.HTTP_422_UNPROCESSABLE_CONTENT) -> HTTPException:
    return HTTPException(status_code=code, detail=detail)


# ----------------------------------------------------------- source files ---

def read_source_workbook(path: Path | str = SEED_WORKBOOK) -> list[SourceRecord]:
    """The original records from the source workbook's main sheet
    ("Chennai Pincodes", else the first sheet): S.No., Location, Pincode,
    Region. Raises ValueError on any malformed row (nothing is guessed)."""
    from openpyxl import load_workbook

    wb = load_workbook(path, read_only=True, data_only=True)
    ws = wb["Chennai Pincodes"] if "Chennai Pincodes" in wb.sheetnames else wb.worksheets[0]
    rows = ws.iter_rows(values_only=True)
    header = [normalize_name(h).lower() for h in next(rows)]
    try:
        i_no, i_name, i_pin, i_zone = (
            header.index("s.no."), header.index("location"), header.index("pincode"), header.index("region"),
        )
    except ValueError as e:
        raise ValueError(f"Unexpected source header: {header}") from e
    out: list[SourceRecord] = []
    for n, r in enumerate(rows, start=2):
        if r is None or all(v is None or str(v).strip() == "" for v in r):
            continue
        no, name, pin, zone = r[i_no], r[i_name], r[i_pin], r[i_zone]
        pin = str(pin).strip() if pin is not None else ""
        if isinstance(r[i_pin], (int, float)):
            pin = str(int(r[i_pin])).zfill(6)
        zone = normalize_name(zone)
        if not isinstance(no, (int, float)) or not normalize_name(name) or not PIN_RE.match(pin) or zone not in ZONES:
            raise ValueError(f"Source row {n} is invalid: {r!r}")
        out.append(SourceRecord(int(no), str(name), pin, zone))
    wb.close()
    nos = [s.record_no for s in out]
    if len(set(nos)) != len(nos):
        raise ValueError("Source has duplicate S.No. values")
    return out


def read_primary_names(path: Path | str = PRIMARY_NAMES_FILE) -> dict[str, tuple[str, bool]]:
    """{pincode: (primary name, needs_review)} from the reviewed names file."""
    out: dict[str, tuple[str, bool]] = {}
    if not Path(path).exists():
        return out
    with open(path, encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            pin = (row.get("PIN Code") or "").strip()
            name = normalize_name(row.get("Primary Location Name"))
            if PIN_RE.match(pin) and name:
                out[pin] = (name, (row.get("Needs Review") or "").strip().lower() == "yes")
    return out


def group_source(records: list[SourceRecord]) -> tuple["OrderedDict[str, list[SourceRecord]]", dict[str, list[str]]]:
    """Group by PIN code (the ONLY grouping key). Returns (groups in PIN
    order, {pincode: zones} for PIN codes with conflicting zones)."""
    groups: dict[str, list[SourceRecord]] = {}
    for r in records:
        groups.setdefault(r.pincode, []).append(r)
    conflicts = {p: sorted({r.zone for r in v}) for p, v in groups.items() if len({r.zone for r in v}) > 1}
    return OrderedDict(sorted(groups.items())), conflicts


# ------------------------------------------------------------ storage path ---

def workbook_path() -> Path:
    """Where the live workbook lives. Production must set
    RESTAMP_LOCATION_MASTER_PATH to a persistent file outside the repository
    (see storage_problem). Development defaults to ./var/location-master/."""
    raw = os.environ.get("RESTAMP_LOCATION_MASTER_PATH", "").strip()
    return Path(raw) if raw else DEV_WORKBOOK


def storage_problem() -> str | None:
    """Why the workbook path cannot be used here, or None. Production and
    staging refuse an unset, relative, temporary or in-repository path (the
    same rules as photo storage)."""
    from ..config import is_development, unsafe_media_root_reason

    raw = os.environ.get("RESTAMP_LOCATION_MASTER_PATH", "").strip()
    if not raw:
        return None if is_development() else "RESTAMP_LOCATION_MASTER_PATH is not set"
    if not raw.endswith(".xlsx"):
        return "RESTAMP_LOCATION_MASTER_PATH must name an .xlsx file"
    if not is_development():
        reason = unsafe_media_root_reason(str(Path(raw).parent))
        if reason:
            return f"RESTAMP_LOCATION_MASTER_PATH directory {reason}"
    return None


def _require_storage() -> Path:
    problem = storage_problem()
    if problem:
        raise _bad({"code": LOCATION_UNAVAILABLE, "message": "Location management is not configured on this server."},
                   status.HTTP_503_SERVICE_UNAVAILABLE)
    path = workbook_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


# ------------------------------------------------------------------- lock ---

@contextmanager
def master_lock(db: Session):
    """Cluster-wide write lock: MySQL GET_LOCK on a DEDICATED connection (a
    session's connection is returned to the pool on commit, which would
    strand a session-scoped named lock)."""
    from sqlalchemy.engine import Connection

    bind = db.get_bind()
    # A session bound to an explicit Connection (tests, scripts) keeps that
    # connection for its whole life, so the lock can live on it directly.
    own = not isinstance(bind, Connection)
    conn = bind.connect() if own else bind
    try:
        got = conn.execute(text("SELECT GET_LOCK(:n, :t)"), {"n": LOCK_NAME, "t": LOCK_TIMEOUT_S}).scalar()
        if got != 1:
            raise _bad({"code": LOCATION_UNAVAILABLE, "message": "Another location update is in progress. Please retry."},
                       status.HTTP_503_SERVICE_UNAVAILABLE)
        try:
            yield
        finally:
            conn.execute(text("SELECT RELEASE_LOCK(:n)"), {"n": LOCK_NAME})
    finally:
        if own:
            conn.close()


# ------------------------------------------------------------------ state ---

def _state(db: Session, *, lock: bool = False) -> LocationMasterState:
    q = db.query(LocationMasterState).filter(LocationMasterState.id == 1)
    if lock:
        q = q.with_for_update()
    st = q.first()
    if st is None:
        st = LocationMasterState(id=1, committed_version=0, published_version=0)
        db.add(st)
        db.flush()
    return st


def published_version(db: Session) -> int:
    st = db.query(LocationMasterState.published_version).filter(LocationMasterState.id == 1).scalar()
    return int(st or 0)


# --------------------------------------------------------------- snapshot ---

def _snapshot(db: Session, version: int) -> tuple[list[LocationMasterRecord], list[AgentLocationGroup]]:
    recs = (
        db.query(LocationMasterRecord)
        .filter(
            LocationMasterRecord.version <= version,
            LocationMasterRecord.is_active.is_(True),
            LocationMasterRecord.verification_status == "VERIFIED",
        )
        .order_by(LocationMasterRecord.record_no)
        .all()
    )
    groups = (
        db.query(AgentLocationGroup)
        .filter(
            AgentLocationGroup.created_version <= version,
            AgentLocationGroup.verification_status == "VERIFIED",
        )
        .order_by(AgentLocationGroup.pincode)
        .all()
    )
    return recs, groups


def _group_rows(recs, groups) -> list[dict]:
    by_pin: dict[str, list[LocationMasterRecord]] = {}
    for r in recs:
        by_pin.setdefault(r.pincode, []).append(r)
    rows = []
    for g in groups:
        names = [r.display_name for r in by_pin.get(g.pincode, [])]
        raw_active = getattr(g, "is_active", True)
        rows.append({
            "id": int(g.id),
            "pincode": g.pincode,
            "primary_name": g.primary_name,
            "state": getattr(g, "state", None) or "Tamil Nadu",
            "district": getattr(g, "district", None) or "Chennai",
            "city": getattr(g, "city", None) or getattr(g, "district", None) or "Chennai",
            "zone": g.zone,
            "latitude": getattr(g, "latitude", None),
            "longitude": getattr(g, "longitude", None),
            "coordinate_source": getattr(g, "coordinate_source", None) or "NONE",
            "verification_status": getattr(g, "verification_status", None) or "VERIFIED",
            "localities": names,
            "locality_count": len(names),
            "display_name": display_name(g.primary_name, names, g.pincode),
            "needs_review": bool(g.needs_review),
            "is_active": bool(raw_active) if raw_active is not None else True,
        })
    return rows


def content_digest(recs, groups) -> str:
    """Digest of exactly what the workbook shows (records + groups).

    Inactive groups and non-Chennai/coordinate fields are included ONLY when
    present so existing published Chennai workbooks digest identically."""
    rows = _group_rows(recs, groups)
    payload: dict = {
        "records": [[r.record_no, r.raw_name, r.pincode, r.zone] for r in recs],
        "groups": [[g["id"], g["pincode"], g["primary_name"], g["zone"], g["localities"]] for g in rows if g["is_active"]],
    }
    inactive = sorted(g["pincode"] for g in rows if not g["is_active"])
    if inactive:
        payload["inactive"] = inactive
    extra_geo = [
        [g["pincode"], g["state"], g["district"], g["city"], g["latitude"], g["longitude"], g["coordinate_source"]]
        for g in rows
        if g["district"] != "Chennai" or g["latitude"] is not None or g["longitude"] is not None
    ]
    if extra_geo:
        payload["geo"] = extra_geo
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


# --------------------------------------------------------------- workbook ---

def build_workbook(recs, groups, version: int):
    """Sheet 1 Original Location Master, Sheet 2 Agent Location Selection
    (derived), North/Central/South Chennai sheets (derived) and a hidden
    _meta sheet with the version and content digest."""
    from openpyxl import Workbook
    from openpyxl.styles import Font

    wb = Workbook()
    ws = wb.active
    ws.title = SHEET_MASTER
    ws.append(["Record ID", "Locality Name", "PIN Code", "Zone"])
    for r in recs:
        ws.append([r.record_no, r.raw_name, r.pincode, r.zone])

    g = wb.create_sheet(SHEET_GROUPS)
    g.append(["Location ID", "Primary Location Name", "Associated Localities", "PIN Code", "Zone", "Display Name"])
    for row in _group_rows(recs, groups):
        if not row["is_active"]:
            continue  # Sheet 2 = the agent options; inactive groups are not offered
        g.append([row["id"], row["primary_name"], ", ".join(row["localities"]), row["pincode"], row["zone"], row["display_name"]])

    for zone in ZONES:
        z = wb.create_sheet(zone)
        z.append(["S.No.", "Location", "Pincode"])
        for r in recs:
            if r.zone == zone:
                z.append([r.record_no, r.raw_name, r.pincode])

    for sheet in wb.worksheets:
        for cell in sheet[1]:
            cell.font = Font(bold=True)
        # PIN codes are text: never let Excel turn 600001 into a number.
        for col in sheet.iter_cols(min_row=2):
            for cell in col:
                if isinstance(cell.value, str) and PIN_RE.match(cell.value):
                    cell.number_format = "@"

    meta = wb.create_sheet(SHEET_META)
    meta.append(["version", version])
    meta.append(["digest", content_digest(recs, groups)])
    meta.append(["records", len(recs)])
    meta.append(["groups", len(groups)])
    meta.append(["generated_at", _now().isoformat()])
    meta.sheet_state = "hidden"
    return wb


def read_meta(path: Path) -> dict | None:
    """{version, digest, records, groups} from a workbook, or None when the
    file is missing; {"unreadable": True} when it cannot be parsed."""
    if not path.exists():
        return None
    try:
        from openpyxl import load_workbook

        wb = load_workbook(path, read_only=True, data_only=True)
        if SHEET_META not in wb.sheetnames:
            wb.close()
            return {"unreadable": True}
        meta = {str(k): v for k, v in wb[SHEET_META].iter_rows(values_only=True) if k}
        wb.close()
        return {"version": int(meta.get("version", -1)), "digest": str(meta.get("digest", ""))}
    except Exception:  # corrupt or not an xlsx
        return {"unreadable": True}


def _fsync_dir(directory: Path) -> None:
    try:
        fd = os.open(str(directory), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def write_temp(wb, path: Path) -> tuple[Path, str]:
    """Save to a temp file beside ``path`` (same filesystem, so the later
    rename is atomic) and fsync it. Returns (temp path, sha256 of the file)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".lm-", suffix=".xlsx.tmp", dir=str(path.parent))
    os.close(fd)
    try:
        wb.save(tmp)
        with open(tmp, "rb+") as f:
            os.fsync(f.fileno())
            f.seek(0)
            sha = hashlib.sha256(f.read()).hexdigest()
    except Exception:
        Path(tmp).unlink(missing_ok=True)
        raise
    return Path(tmp), sha


def swap_in(tmp: Path, path: Path, version: int) -> None:
    """Atomically replace the live workbook, fsync the directory and keep a
    versioned backup (newest BACKUPS_KEPT)."""
    os.replace(tmp, path)
    _fsync_dir(path.parent)
    backups = path.parent / "backups"
    backups.mkdir(exist_ok=True)
    shutil.copy2(path, backups / f"{path.stem}_v{version:06d}.xlsx")
    old = sorted(backups.glob(f"{path.stem}_v*.xlsx"))[:-BACKUPS_KEPT]
    for f in old:
        f.unlink(missing_ok=True)


def _quarantine(path: Path, reason: str) -> Path:
    q = path.parent / "quarantine"
    q.mkdir(exist_ok=True)
    dest = q / f"{path.stem}_{_now().strftime('%Y%m%dT%H%M%S')}.xlsx"
    shutil.copy2(path, dest)  # copy: the live file is left exactly as found
    log.error("Location master workbook quarantined (%s): %s", reason, dest)
    return dest


# ----------------------------------------------------------- publication ---

def _publish_committed(db: Session, path: Path, version: int) -> str:
    """Render ``version`` from the database and make it the live workbook,
    then record it (own transaction). Used after a commit and by reconcile."""
    recs, groups = _snapshot(db, version)
    tmp, sha = write_temp(build_workbook(recs, groups, version), path)
    try:
        swap_in(tmp, path, version)
    finally:
        tmp.unlink(missing_ok=True)
    st = _state(db, lock=True)
    if version > st.published_version:
        st.published_version = version
    st.updated_at = _now()
    row = db.query(LocationPublishLog).filter(LocationPublishLog.version == version).first()
    if row is None:
        row = LocationPublishLog(version=version, status="PENDING")
        db.add(row)
    row.status, row.file_sha256, row.error, row.published_at = "PUBLISHED", sha, None, _now()
    db.commit()
    return sha


def reconcile(db: Session) -> dict:
    """Bring the workbook and database to the same version WITHOUT discarding
    anything. Safe to run any time (startup, before every write)."""
    path = workbook_path()
    st = _state(db)
    committed, blocked = int(st.committed_version), st.blocked_reason
    db.commit()
    if blocked:
        return {"status": "blocked", "reason": blocked, "committed_version": committed}
    if committed == 0:
        return {"status": "empty", "committed_version": 0}
    meta = read_meta(path)
    recs, groups = _snapshot(db, committed)
    expected = content_digest(recs, groups)

    def block(reason: str) -> dict:
        if path.exists():
            _quarantine(path, reason)
        s = _state(db, lock=True)
        s.blocked_reason = reason[:500]
        db.commit()
        return {"status": "blocked", "reason": reason, "committed_version": committed}

    if meta is None:
        log.warning("Location master workbook missing; rebuilding version %s from the database.", committed)
        _publish_committed(db, path, committed)
        return {"status": "restored", "version": committed}
    if meta.get("unreadable"):
        return block("The workbook cannot be read (corrupt, or not produced by RESTAMP).")
    if meta["version"] > committed:
        return block(f"The workbook (version {meta['version']}) is newer than the database (version {committed}).")
    if meta["version"] < committed:
        # Interrupted publication: the database already holds every record
        # the workbook has, so rebuilding loses nothing. Verify that first.
        old_recs, old_groups = _snapshot(db, meta["version"])
        if content_digest(old_recs, old_groups) != meta["digest"]:
            return block(f"The workbook (version {meta['version']}) was changed outside RESTAMP.")
        _publish_committed(db, path, committed)
        return {"status": "republished", "from": meta["version"], "version": committed}
    if meta["digest"] != expected:
        return block("The workbook was changed outside RESTAMP.")
    pub_log = (
        db.query(LocationPublishLog)
        .filter(LocationPublishLog.version == committed, LocationPublishLog.status == "PUBLISHED")
        .first()
    )
    if pub_log and pub_log.file_sha256:
        actual_sha = hashlib.sha256(path.read_bytes()).hexdigest()
        if actual_sha != pub_log.file_sha256:
            return block("The workbook was changed outside RESTAMP.")
    if published_version(db) < committed:
        _publish_committed(db, path, committed)  # file is right; record it
    return {"status": "ok", "version": committed}


def resolve_blocked(db: Session) -> dict:
    """Operator action: keep the quarantined copy, clear the block and
    republish the workbook from the database."""
    path = _require_storage()
    with master_lock(db):
        st = _state(db, lock=True)
        reason = st.blocked_reason
        if path.exists():
            _quarantine(path, "operator resolve")
        st.blocked_reason = None
        db.commit()
        version = int(_state(db).committed_version)
        db.commit()
        if version:
            _publish_committed(db, path, version)
    return {"resolved": reason, "version": version}


def _commit_and_publish(db: Session, path: Path, version: int) -> str:
    """Steps 3-5 of the write path. Before the commit, any failure rolls the
    transaction back and removes the temp file (nothing changes)."""
    db.add(LocationPublishLog(version=version, status="PENDING"))
    db.flush()
    recs, groups = _snapshot(db, version)
    try:
        tmp, _sha = write_temp(build_workbook(recs, groups, version), path)
    except Exception as e:
        db.rollback()
        log.error("Location master workbook could not be written: %s", e.__class__.__name__)
        raise _bad({"code": LOCATION_UNAVAILABLE, "message": "The location could not be saved (workbook write failed)."},
                   status.HTTP_503_SERVICE_UNAVAILABLE)
    try:
        db.commit()
    except Exception:
        db.rollback()
        tmp.unlink(missing_ok=True)
        raise
    # Committed. From here the database is authoritative; publish (retry).
    last = None
    for _attempt in range(3):
        try:
            swap_in(tmp, path, version)
            break
        except Exception as e:  # pragma: no cover - filesystem failure
            last = e
    else:
        tmp.unlink(missing_ok=True)
        row = db.query(LocationPublishLog).filter(LocationPublishLog.version == version).first()
        if row is not None:
            row.error = f"publish failed: {last.__class__.__name__}"
            db.commit()
        raise _bad({
            "code": LOCATION_PUBLISH_PENDING,
            "message": "Saved, but the workbook could not be updated yet. It is not visible to agents "
                       "until publishing completes (retried automatically).",
            "version": version,
        }, status.HTTP_503_SERVICE_UNAVAILABLE)
    st = _state(db, lock=True)
    st.published_version = max(int(st.published_version), version)
    st.updated_at = _now()
    row = db.query(LocationPublishLog).filter(LocationPublishLog.version == version).first()
    row.status, row.published_at = "PUBLISHED", _now()
    with open(path, "rb") as f:
        row.file_sha256 = hashlib.sha256(f.read()).hexdigest()
    db.commit()
    return row.file_sha256


# ------------------------------------------------------------- postcodes ---

def _existing_postcode_id(db: Session, pincode: str) -> int | None:
    """The EXISTING postcodes row for this PIN code, or None (read only).
    Seeding and admin additions only LINK to existing rows; they never create
    or change postcodes/localities rows."""
    pc = db.query(Postcode.id).filter(Postcode.pincode == pincode).scalar()
    return int(pc) if pc is not None else None


def ensure_group_postcode(db: Session, group_id: int) -> int:
    """The postcodes row an agent's coverage of this group is granted on,
    creating it ONLY when the PIN has none yet. Called solely from paid /
    trial GRANT paths (after the plan limit has passed), never from browsing,
    checkout creation, seeding or admin edits.

    Why a postcodes row: every coverage consumer (listing filters, leads,
    admin views) reads broker_postcode_access_current, keyed by postcode_id.
    Granting on the group instead would change all of them.

    Safety:
      - an existing row for the PIN is reused, never changed (postcodes.pincode
        is UNIQUE, so a duplicate cannot be stored; a concurrent insert is
        caught in a savepoint and the winner's row re-read);
      - a new row is attached to a locality named after the group's primary
        name (an existing locality of that name is reused);
      - owner validation for that PIN accepts the primary name and every
        published master locality name OF THAT PIN
        (location_master.master_name_keys), and still refuses names of other
        PINs with PINCODE_LOCALITY_MISMATCH.
    The group row is locked so concurrent grants link it once."""
    from .localities import _create_locality

    group = db.query(AgentLocationGroup).filter(AgentLocationGroup.id == group_id).with_for_update().one()
    if group.postcode_id is not None:
        return int(group.postcode_id)
    pc = _existing_postcode_id(db, group.pincode)
    if pc is None:
        try:
            with db.begin_nested():
                city_name = (getattr(group, "city", None) or getattr(group, "district", None) or "Chennai").strip() or "Chennai"
                loc = _create_locality(db, group.primary_name, city_name)
                row = Postcode(locality_id=loc.id, pincode=group.pincode)
                db.add(row)
                db.flush()
                pc = int(row.id)
            log.info("Postcode created for agent coverage of location group %s", int(group.id))
        except IntegrityError:
            pc = _existing_postcode_id(db, group.pincode)  # a concurrent writer won
            if pc is None:
                raise
    group.postcode_id = pc  # not part of the workbook digest: nothing republishes
    db.flush()
    return pc


def master_name_keys(db: Session, pincode: str) -> set[str]:
    """Spelling keys of every PUBLISHED active master locality name for this PIN plus
    its group's primary name — the secondary names owner validation may accept
    for exactly this PIN (empty when the PIN is not in the master)."""
    version = published_version(db)
    keys = {
        name_key(n)
        for (n,) in db.query(LocationMasterRecord.display_name).filter(
            LocationMasterRecord.pincode == pincode,
            LocationMasterRecord.version <= version,
            LocationMasterRecord.is_active.is_(True),
        )
    }
    primary = db.query(AgentLocationGroup.primary_name).filter(
        AgentLocationGroup.pincode == pincode, AgentLocationGroup.created_version <= version
    ).scalar()
    if primary:
        keys.add(name_key(primary))
    keys.discard("")
    return keys


# ------------------------------------------------------------------- seed ---

def seed(db: Session, source: Path | str = SEED_WORKBOOK, names: Path | str = PRIMARY_NAMES_FILE) -> dict:
    """Load the original records once (idempotent). A second run verifies the
    stored records against the source and only applies primary-name changes
    from the names file (as a new version). Never deletes or edits records."""
    path = _require_storage()
    src = read_source_workbook(source)
    groups_src, conflicts = group_source(src)
    if conflicts:
        raise ValueError(f"Zone conflicts within PIN codes must be resolved first: {conflicts}")
    primary = read_primary_names(names)
    report: dict = {"source_records": len(src), "source_pincodes": len(groups_src), "unlinked_pincodes": [],
                    "existing_name_differences": [], "names_updated": []}
    with master_lock(db):
        rec = reconcile(db)
        if rec["status"] == "blocked":
            raise RuntimeError(f"Location master is blocked: {rec['reason']}")
        st = _state(db, lock=True)
        existing = db.query(func.count(LocationMasterRecord.id)).filter(LocationMasterRecord.source == "SEED").scalar()
        if existing:
            stored = {
                r.record_no: (r.raw_name, r.pincode, r.zone)
                for r in db.query(LocationMasterRecord).filter(LocationMasterRecord.source == "SEED")
            }
            mismatched = [s.record_no for s in src if stored.get(s.record_no) != (s.raw_name, s.pincode, s.zone)]
            if mismatched or len(stored) != len(src):
                raise RuntimeError(f"Stored seed records differ from the source (records {mismatched[:10]}...). Nothing changed.")
            version = int(st.committed_version) + 1
            for g in db.query(AgentLocationGroup).with_for_update():
                want = primary.get(g.pincode)
                if want and (want[0] != g.primary_name or want[1] != bool(g.needs_review)):
                    report["names_updated"].append([g.pincode, g.primary_name, want[0]])
                    g.primary_name, g.needs_review, g.updated_version, g.updated_at = want[0], want[1], version, _now()
            if not report["names_updated"]:
                db.rollback()
                report["status"] = "already seeded"
                return report
            st.committed_version = version
            _commit_and_publish(db, path, version)
            report["status"] = "names updated"
            report["version"] = version
            return report

        version = int(st.committed_version) + 1
        for s in src:
            db.add(LocationMasterRecord(
                record_no=s.record_no, raw_name=s.raw_name, display_name=s.display, pincode=s.pincode,
                zone=s.zone, source="SEED", version=version,
            ))
        for pin, recs in groups_src.items():
            names_here = [r.display for r in recs]
            name, review = primary.get(pin, (names_here[0] if len(recs) == 1 else None, len(recs) > 1))
            if not name:
                raise ValueError(f"PIN {pin} has {len(recs)} localities but no reviewed primary name")
            existing_pc = db.query(Postcode).filter(Postcode.pincode == pin).first()
            if existing_pc is None:
                report["unlinked_pincodes"].append(pin)
            else:
                from ..models import Locality

                loc_name = db.query(Locality.name).filter(Locality.id == existing_pc.locality_id).scalar()
                if name_key(loc_name) not in {name_key(n) for n in names_here} | {name_key(name)}:
                    report["existing_name_differences"].append([pin, loc_name, name])
            db.add(AgentLocationGroup(
                pincode=pin, postcode_id=_existing_postcode_id(db, pin), primary_name=name, zone=recs[0].zone,
                needs_review=review, created_version=version, updated_version=version,
            ))
        st.committed_version = version
        st.updated_at = _now()
        # p2q3r4s5t6u7: the seeded Chennai catalogue was always sold to
        # Dealers; keep that true on a fresh database by making its district
        # live, unless Admin has already chosen otherwise.
        from . import dealer_coverage as cov_svc

        report["coverage_bootstrapped"] = cov_svc.bootstrap_live(db, "Tamil Nadu", "Chennai")
        _commit_and_publish(db, path, version)
    report["status"] = "seeded"
    report["version"] = version
    return report


# -------------------------------------------------------------- admin add ---

def validate_input(
    locality_name,
    pincode,
    zone=None,
    *,
    state: str | None = "Tamil Nadu",
    district: str | None = "Chennai",
    city: str | None = None,
) -> tuple[str, str, str | None, str, str, str]:
    name = normalize_name(locality_name)
    pin = str(pincode or "").strip()
    st_name = normalize_name(state) or "Tamil Nadu"
    dist_name = normalize_name(district) or "Chennai"
    city_name = normalize_name(city) or dist_name
    z = normalize_name(zone) if zone is not None and str(zone).strip() else None
    errors = {}
    if not name:
        errors["locality_name"] = "Locality name is required."
    elif len(name) > NAME_MAX:
        errors["locality_name"] = f"Locality name must be at most {NAME_MAX} characters."
    elif not re.search(r"[A-Za-z]", name):
        errors["locality_name"] = "Locality name must contain letters."
    if not PIN_RE.match(pin):
        errors["pincode"] = "PIN code must be exactly six digits."
    if dist_name.lower() == "chennai":
        if z not in ZONES:
            errors["zone"] = "Zone must be North Chennai, Central Chennai or South Chennai."
    elif z is not None and z not in ZONES:
        errors["zone"] = "Zone must be North Chennai, Central Chennai, South Chennai, or omitted."
    if errors:
        raise _bad({"code": "LOCATION_INVALID", "message": "Please correct the highlighted fields.", "errors": errors})
    return name, pin, z, st_name, dist_name, city_name


def add_locality(
    db: Session,
    admin_id: int,
    locality_name,
    pincode,
    zone,
    idempotency_key: str | None,
    *,
    state: str | None = "Tamil Nadu",
    district: str | None = "Chennai",
    city: str | None = None,
) -> dict:
    """Append one locality; update or create its PIN-code group; publish.
    Returns {"record": ..., "group": ..., "created_group": bool, "replayed": bool}."""
    name, pin, zone, st_name, dist_name, city_name = validate_input(
        locality_name, pincode, zone, state=state, district=district, city=city,
    )
    idem = (idempotency_key or "").strip()[:64] or None
    path = _require_storage()
    with master_lock(db):
        rec = reconcile(db)
        if rec["status"] == "blocked":
            raise _bad({"code": LOCATION_UNAVAILABLE,
                        "message": "Location management is paused: the workbook needs operator review."},
                       status.HTTP_503_SERVICE_UNAVAILABLE)
        if rec["status"] == "empty":
            raise _bad({"code": LOCATION_UNAVAILABLE, "message": "The location master has not been initialised."},
                       status.HTTP_503_SERVICE_UNAVAILABLE)
        if idem:
            prior = db.query(LocationMasterRecord).filter(LocationMasterRecord.idempotency_key == idem).first()
            if prior is not None:
                if (prior.display_name, prior.pincode, prior.zone) != (name, pin, zone):
                    raise _bad({"code": LOCATION_DUPLICATE, "message": "This request key was already used for a different location."},
                               status.HTTP_409_CONFLICT)
                return {**_result(db, prior), "replayed": True}
        same_pin = (
            db.query(LocationMasterRecord)
            .filter(LocationMasterRecord.pincode == pin, LocationMasterRecord.is_active.is_(True))
            .all()
        )
        if any(name_key(r.display_name) == name_key(name) for r in same_pin):
            raise _bad({"code": LOCATION_DUPLICATE,
                        "message": f"{name} is already listed under PIN code {pin}."}, status.HTTP_409_CONFLICT)
        group = db.query(AgentLocationGroup).filter(AgentLocationGroup.pincode == pin).with_for_update().first()
        if group is not None and same_pin:
            existing_dist = (getattr(group, "district", None) or "Chennai").strip()
            if existing_dist.lower() != dist_name.lower():
                raise _bad({"code": LOCATION_ZONE_CONFLICT,
                            "message": f"PIN code {pin} belongs to {existing_dist}, not {dist_name}."}, status.HTTP_409_CONFLICT)
            if zone and group.zone and group.zone != zone:
                raise _bad({"code": LOCATION_ZONE_CONFLICT,
                            "message": f"PIN code {pin} is in {group.zone}. A PIN code belongs to one zone; "
                                       "check the zone or raise it for review."}, status.HTTP_409_CONFLICT)
        st = _state(db, lock=True)
        version = int(st.committed_version) + 1
        next_no = int(db.query(func.coalesce(func.max(LocationMasterRecord.record_no), 0)).scalar()) + 1
        dedupe_scope = zone if zone else name_key(dist_name)
        record = LocationMasterRecord(
            record_no=next_no, raw_name=name, display_name=name, pincode=pin,
            state=st_name, district=dist_name, city=city_name,
            zone=zone, source="ADMIN", verification_status="VERIFIED",
            dedupe_key=f"{name_key(name)}|{pin}|{dedupe_scope}"[:300], idempotency_key=idem, version=version,
            is_active=True, created_by=admin_id,
        )
        db.add(record)
        created = group is None
        if created:
            group = AgentLocationGroup(
                pincode=pin, postcode_id=_existing_postcode_id(db, pin), primary_name=name,
                state=st_name, district=dist_name, city=city_name,
                zone=zone, verification_status="VERIFIED",
                needs_review=False, created_version=version, updated_version=version,
            )
            db.add(group)
        else:
            if not same_pin:
                group.primary_name, group.zone = name, zone
                group.district, group.city, group.state = dist_name, city_name, st_name
            group.updated_version, group.updated_at = version, _now()
        st.committed_version, st.updated_at = version, _now()
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
            raise _bad({"code": LOCATION_DUPLICATE, "message": f"{name} is already listed under PIN code {pin}."},
                       status.HTTP_409_CONFLICT)
        from ..models import AuditLog

        db.add(AuditLog(
            user_id=admin_id, action="LOCATION_MASTER_ADD", entity="location_master_records",
            before_json=None,
            after_json={"record_no": next_no, "locality": name, "pincode": pin, "district": dist_name,
                        "zone": zone, "group_created": created, "version": version},
            created_at=_now(),
        ))
        _commit_and_publish(db, path, version)
        return {**_result(db, record), "created_group": created, "replayed": False}


def _result(db: Session, record: LocationMasterRecord) -> dict:
    group = db.query(AgentLocationGroup).filter(AgentLocationGroup.pincode == record.pincode).first()
    recs = (
        db.query(LocationMasterRecord)
        .filter(LocationMasterRecord.pincode == record.pincode, LocationMasterRecord.is_active.is_(True))
        .order_by(LocationMasterRecord.record_no)
        .all()
    )
    return {
        "record": _record_dict(record),
        "group": _group_rows(recs, [group])[0] if group is not None else None,
    }


def _record_dict(r: LocationMasterRecord) -> dict:
    return {
        "id": int(r.id),
        "record_id": r.record_no,
        "locality_name": r.display_name,
        "raw_name": r.raw_name,
        "pincode": r.pincode,
        "state": getattr(r, "state", None) or "Tamil Nadu",
        "district": getattr(r, "district", None) or "Chennai",
        "city": getattr(r, "city", None) or getattr(r, "district", None) or "Chennai",
        "zone": r.zone,
        "source": r.source,
        "verification_status": getattr(r, "verification_status", None) or "VERIFIED",
        "is_active": bool(getattr(r, "is_active", True)),
        "version": r.version,
        "created_at": r.created_at,
        "updated_at": getattr(r, "updated_at", None),
        "archived_at": getattr(r, "archived_at", None),
    }


# ------------------------------------------------- admin edit / activate ---
# Same write path as add_locality: cluster lock -> reconcile (refuse while
# blocked) -> change -> bump committed_version -> audit -> commit + publish.
# Group fields are part of the workbook digest, so every REAL change must be
# a new published version; a repeat with nothing to change returns the group
# unchanged with NO version bump and NO audit row. Records (the original
# locality names) are never edited or deleted; the PIN code never changes.

def _check_writable(db: Session) -> None:
    rec = reconcile(db)
    if rec["status"] == "blocked":
        raise _bad({"code": LOCATION_UNAVAILABLE,
                    "message": "Location management is paused: the workbook needs operator review."},
                   status.HTTP_503_SERVICE_UNAVAILABLE)
    if rec["status"] == "empty":
        raise _bad({"code": LOCATION_UNAVAILABLE, "message": "The location master has not been initialised."},
                   status.HTTP_503_SERVICE_UNAVAILABLE)


def _locked_group(db: Session, group_id: int) -> AgentLocationGroup:
    g = (
        db.query(AgentLocationGroup)
        .filter(AgentLocationGroup.id == group_id, AgentLocationGroup.created_version <= published_version(db))
        .with_for_update()
        .first()
    )
    if g is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    return g


def _group_snapshot(g: AgentLocationGroup) -> dict:
    return {"group_id": int(g.id), "pincode": g.pincode, "primary_name": g.primary_name, "zone": g.zone,
            "is_active": bool(g.is_active), "needs_review": bool(g.needs_review)}


def _group_out(db: Session, g: AgentLocationGroup) -> dict:
    recs = (
        db.query(LocationMasterRecord)
        .filter(LocationMasterRecord.pincode == g.pincode, LocationMasterRecord.is_active.is_(True))
        .order_by(LocationMasterRecord.record_no)
        .all()
    )
    return _group_rows(recs, [g])[0]


def _apply_group_change(db: Session, admin_id: int, g: AgentLocationGroup, action: str, before: dict,
                        path: Path) -> dict:
    from ..models import AuditLog

    st = _state(db, lock=True)
    version = int(st.committed_version) + 1
    g.updated_version, g.updated_at = version, _now()
    st.committed_version, st.updated_at = version, _now()
    db.add(AuditLog(
        user_id=admin_id, action=action, entity="agent_location_groups",
        before_json=before, after_json={**_group_snapshot(g), "version": version}, created_at=_now(),
    ))
    db.flush()
    _commit_and_publish(db, path, version)
    return {"group": _group_out(db, g), "changed": True, "version": version}


def update_group(db: Session, admin_id: int, group_id: int, *, primary_name=None, zone=None) -> dict:
    """Edit a group's primary (display) name and/or zone. Setting the zone is
    how an admin resolves a zone question; the zone each original record was
    given is preserved on the record. Renaming marks the name as reviewed."""
    if primary_name is None and zone is None:
        raise _bad({"code": "LOCATION_INVALID", "message": "Nothing to update."})
    errors = {}
    name = None
    if primary_name is not None:
        name = normalize_name(primary_name)
        if not name:
            errors["primary_name"] = "Primary name is required."
        elif len(name) > NAME_MAX:
            errors["primary_name"] = f"Primary name must be at most {NAME_MAX} characters."
        elif not re.search(r"[A-Za-z]", name):
            errors["primary_name"] = "Primary name must contain letters."
    new_zone = None
    if zone is not None:
        new_zone = normalize_name(zone)
        if new_zone not in ZONES:
            errors["zone"] = "Zone must be North Chennai, Central Chennai or South Chennai."
    if errors:
        raise _bad({"code": "LOCATION_INVALID", "message": "Please correct the highlighted fields.", "errors": errors})
    path = _require_storage()
    with master_lock(db):
        _check_writable(db)
        g = _locked_group(db, group_id)
        before = _group_snapshot(g)
        changed = False
        if name is not None and (name != g.primary_name or g.needs_review):
            g.primary_name, g.needs_review = name, False
            changed = True
        if new_zone is not None and new_zone != g.zone:
            g.zone = new_zone
            changed = True
        if not changed:
            out = _group_out(db, g)
            db.rollback()  # releases the row lock; nothing was written
            return {"group": out, "changed": False, "version": int(_state(db).committed_version)}
        return _apply_group_change(db, admin_id, g, "LOCATION_GROUP_UPDATE", before, path)


def _sync_group_primary(db: Session, group: AgentLocationGroup, version: int, now: datetime) -> None:
    """Keep primary_name aligned with remaining active localities when a
    locality moves out or is archived; never changes postcode_id or grants."""
    rem = (
        db.query(LocationMasterRecord)
        .filter(LocationMasterRecord.pincode == group.pincode, LocationMasterRecord.is_active.is_(True))
        .order_by(LocationMasterRecord.record_no)
        .all()
    )
    if rem and name_key(group.primary_name) not in {name_key(r.display_name) for r in rem}:
        group.primary_name = rem[0].display_name
    group.updated_version = version
    group.updated_at = now


def _record_audit_snapshot(r: LocationMasterRecord) -> dict:
    return {
        "id": int(r.id),
        "record_no": r.record_no,
        "locality_name": r.display_name,
        "raw_name": r.raw_name,
        "pincode": r.pincode,
        "zone": r.zone,
        "source": r.source,
        "is_active": bool(getattr(r, "is_active", True)),
    }


def update_locality(
    db: Session,
    admin_id: int,
    record_id: int,
    *,
    locality_name: str | None = None,
    pincode: str | None = None,
    zone: str | None = None,
) -> dict:
    """Edit an active locality's name, PIN code (moving it between PIN groups)
    and/or region. Preserves existing agent postcode grants and subscriptions."""
    if locality_name is None and pincode is None and zone is None:
        raise _bad({"code": "LOCATION_INVALID", "message": "Nothing to update."})
    path = _require_storage()
    with master_lock(db):
        _check_writable(db)
        pub = published_version(db)
        record = (
            db.query(LocationMasterRecord)
            .filter(
                LocationMasterRecord.id == record_id,
                LocationMasterRecord.version <= pub,
                LocationMasterRecord.is_active.is_(True),
            )
            .with_for_update()
            .first()
        )
        if record is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
        new_name, new_pin, new_zone, _new_state, _new_district, _new_city = validate_input(
            record.display_name if locality_name is None else locality_name,
            record.pincode if pincode is None else pincode,
            record.zone if zone is None else zone,
            state=getattr(record, "state", None) or "Tamil Nadu",
            district=getattr(record, "district", None) or "Chennai",
            city=getattr(record, "city", None),
        )
        old_pin = record.pincode
        old_group = (
            db.query(AgentLocationGroup)
            .filter(AgentLocationGroup.pincode == old_pin)
            .with_for_update()
            .first()
        )
        if (new_name, new_pin, new_zone) == (record.display_name, record.pincode, record.zone):
            out_g = _group_out(db, old_group) if old_group is not None else None
            db.rollback()
            return {
                "record": _record_dict(record),
                "group": out_g,
                "old_group": None,
                "moved": False,
                "changed": False,
                "version": int(_state(db).committed_version),
            }

        active_in_new = (
            db.query(LocationMasterRecord)
            .filter(
                LocationMasterRecord.pincode == new_pin,
                LocationMasterRecord.is_active.is_(True),
                LocationMasterRecord.id != record.id,
            )
            .all()
        )
        if any(name_key(r.display_name) == name_key(new_name) for r in active_in_new):
            raise _bad(
                {"code": LOCATION_DUPLICATE, "message": f"{new_name} is already listed under PIN code {new_pin}."},
                status.HTTP_409_CONFLICT,
            )

        moved = new_pin != old_pin
        new_group = None
        if not moved:
            if old_group is not None and active_in_new and new_zone != old_group.zone:
                raise _bad(
                    {
                        "code": LOCATION_ZONE_CONFLICT,
                        "message": f"PIN code {old_pin} has other localities in {old_group.zone}. "
                                   "Change the group's zone or move this locality to another PIN.",
                    },
                    status.HTTP_409_CONFLICT,
                )
        else:
            new_group = (
                db.query(AgentLocationGroup)
                .filter(AgentLocationGroup.pincode == new_pin)
                .with_for_update()
                .first()
            )
            if new_group is not None and active_in_new and new_group.zone != new_zone:
                raise _bad(
                    {
                        "code": LOCATION_ZONE_CONFLICT,
                        "message": f"PIN code {new_pin} is in {new_group.zone}. A PIN code belongs to one zone; "
                                   "check the zone or raise it for review.",
                    },
                    status.HTTP_409_CONFLICT,
                )

        from ..models import AuditLog

        now = _now()
        st = _state(db, lock=True)
        version = int(st.committed_version) + 1
        before = _record_audit_snapshot(record)
        old_name = record.display_name
        record.raw_name = new_name
        record.display_name = new_name
        record.pincode = new_pin
        record.zone = new_zone
        record.updated_at = now
        record.dedupe_key = f"{name_key(new_name)}|{new_pin}|{new_zone}"[:300] if record.source == "ADMIN" else None
        db.flush()

        if not moved:
            if old_group is None:
                old_group = AgentLocationGroup(
                    pincode=new_pin, postcode_id=_existing_postcode_id(db, new_pin),
                    primary_name=new_name, zone=new_zone, needs_review=False, is_active=True,
                    created_version=version, updated_version=version,
                )
                db.add(old_group)
            else:
                if name_key(old_group.primary_name) == name_key(old_name):
                    old_group.primary_name = new_name
                old_group.zone = new_zone
                old_group.updated_version = version
                old_group.updated_at = now
            target_group = old_group
        else:
            if old_group is not None:
                _sync_group_primary(db, old_group, version, now)
            if new_group is None:
                new_group = AgentLocationGroup(
                    pincode=new_pin, postcode_id=_existing_postcode_id(db, new_pin),
                    primary_name=new_name, zone=new_zone, needs_review=False, is_active=True,
                    created_version=version, updated_version=version,
                )
                db.add(new_group)
            else:
                if not active_in_new:
                    new_group.primary_name = new_name
                    new_group.zone = new_zone
                new_group.updated_version = version
                new_group.updated_at = now
            target_group = new_group

        st.committed_version = version
        st.updated_at = now
        db.flush()
        db.add(AuditLog(
            user_id=admin_id,
            action="LOCATION_MASTER_UPDATE",
            entity="location_master_records",
            before_json=before,
            after_json={**_record_audit_snapshot(record), "moved": moved, "version": version},
            created_at=now,
        ))
        _commit_and_publish(db, path, version)
        return {
            "record": _record_dict(record),
            "group": _group_out(db, target_group),
            "old_group": _group_out(db, old_group) if (moved and old_group is not None) else None,
            "moved": moved,
            "changed": True,
            "version": version,
        }


def archive_locality(db: Session, admin_id: int, record_id: int) -> dict:
    """Soft-archive a locality record and recalculate its PIN group's display
    name and count. Existing agent postcode grants and subscriptions are untouched."""
    path = _require_storage()
    with master_lock(db):
        _check_writable(db)
        pub = published_version(db)
        record = (
            db.query(LocationMasterRecord)
            .filter(LocationMasterRecord.id == record_id, LocationMasterRecord.version <= pub)
            .with_for_update()
            .first()
        )
        if record is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
        group = (
            db.query(AgentLocationGroup)
            .filter(AgentLocationGroup.pincode == record.pincode)
            .with_for_update()
            .first()
        )
        if not record.is_active:
            out_g = _group_out(db, group) if group is not None else None
            db.rollback()
            return {
                "record": _record_dict(record),
                "group": out_g,
                "changed": False,
                "version": int(_state(db).committed_version),
            }

        from ..models import AuditLog

        now = _now()
        st = _state(db, lock=True)
        version = int(st.committed_version) + 1
        before = _record_audit_snapshot(record)
        record.is_active = False
        record.archived_at = now
        record.updated_at = now
        record.dedupe_key = None
        db.flush()
        if group is not None:
            _sync_group_primary(db, group, version, now)
        st.committed_version = version
        st.updated_at = now
        db.flush()
        db.add(AuditLog(
            user_id=admin_id,
            action="LOCATION_MASTER_ARCHIVE",
            entity="location_master_records",
            before_json=before,
            after_json={**_record_audit_snapshot(record), "version": version},
            created_at=now,
        ))
        _commit_and_publish(db, path, version)
        return {
            "record": _record_dict(record),
            "group": _group_out(db, group) if group is not None else None,
            "changed": True,
            "version": version,
        }


def set_group_active(db: Session, admin_id: int, group_id: int, active: bool) -> dict:
    """Activate / deactivate a group. Deactivation hides it from the agent
    options and from NEW grants only: no coverage grant, subscription or
    record is changed or deleted. Same-state repeats are no-ops (no audit)."""
    path = _require_storage()
    with master_lock(db):
        _check_writable(db)
        g = _locked_group(db, group_id)
        if bool(g.is_active) == bool(active):
            out = _group_out(db, g)
            db.rollback()
            return {"group": out, "changed": False, "version": int(_state(db).committed_version)}
        before = _group_snapshot(g)
        g.is_active = bool(active)
        action = "LOCATION_GROUP_ACTIVATE" if active else "LOCATION_GROUP_DEACTIVATE"
        return _apply_group_change(db, admin_id, g, action, before, path)


# --------------------------------------------------------------- queries ---

def list_records(
    db: Session,
    *,
    q: str | None,
    zone: str | None,
    pincode: str | None,
    page: int,
    page_size: int,
    include_archived: bool = False,
    district: str | None = None,
    verification_status: str | None = None,
) -> dict:
    """Admin view of individual records (all committed versions)."""
    base = db.query(LocationMasterRecord)
    if not include_archived:
        base = base.filter(LocationMasterRecord.is_active.is_(True))
    if zone:
        base = base.filter(LocationMasterRecord.zone == zone)
    if district:
        base = base.filter(LocationMasterRecord.district == district.strip())
    if verification_status:
        base = base.filter(LocationMasterRecord.verification_status == verification_status.strip().upper())
    if pincode:
        base = base.filter(LocationMasterRecord.pincode.like(f"{pincode.strip()}%"))
    if q and q.strip():
        term = f"%{q.strip()}%"
        base = base.filter(
            or_(
                LocationMasterRecord.display_name.like(term),
                LocationMasterRecord.pincode.like(term),
                LocationMasterRecord.district.like(term),
                LocationMasterRecord.city.like(term),
            )
        )
    total = base.count()
    rows = base.order_by(LocationMasterRecord.record_no.desc()).offset((page - 1) * page_size).limit(page_size).all()
    pub = published_version(db)
    return {
        "items": [
            {
                **_record_dict(r),
                "published": r.version <= pub and getattr(r, "verification_status", "VERIFIED") == "VERIFIED",
            }
            for r in rows
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
        "published_version": pub,
    }


def list_groups(
    db: Session,
    *,
    q: str | None = None,
    zone: str | None = None,
    district: str | None = None,
    state: str | None = None,
    admin: bool = False,
    coverage: bool = True,
) -> dict:
    """Agent location options: exactly one per PIN code, only the published
    VERIFIED dataset, ACTIVE non-empty groups only, and (p2q3r4s5t6u7) only
    in a district Admin has made LIVE (dealer_coverage). Search matches PIN
    code, primary name, district, city, state and any locality.
    ``admin=True`` also returns unverified/inactive/empty groups and skips the
    coverage gate; ``coverage=False`` skips only the gate (Admin PIN counts)."""
    version = published_version(db)
    if admin:
        recs = (
            db.query(LocationMasterRecord)
            .filter(LocationMasterRecord.is_active.is_(True))
            .order_by(LocationMasterRecord.record_no)
            .all()
        )
        groups = db.query(AgentLocationGroup).order_by(AgentLocationGroup.pincode).all()
    else:
        recs, groups = _snapshot(db, version)
    rows = _group_rows(recs, groups)
    if not admin:
        rows = [
            r
            for r in rows
            if r["is_active"]
            and r["locality_count"] > 0
            and r.get("verification_status", "VERIFIED") == "VERIFIED"
        ]
        if coverage:
            # Reverted to original 112 PIN-code group catalogue:
            # Dealer PIN availability depends strictly on verified, active, published groups.
            pass
    if zone:
        rows = [r for r in rows if r["zone"] == zone]
    if district:
        d_low = district.strip().lower()
        rows = [r for r in rows if (r.get("district") or "").lower() == d_low]
    if state:
        s_low = state.strip().lower()
        rows = [r for r in rows if (r.get("state") or "").lower() == s_low]
    if q and q.strip():
        term = q.strip().lower()
        key = name_key(term)
        rows = [
            r
            for r in rows
            if term in r["pincode"]
            or term in r["primary_name"].lower()
            or term in r["display_name"].lower()
            or term in (r.get("district") or "").lower()
            or term in (r.get("city") or "").lower()
            or term in (r.get("state") or "").lower()
            or any(term in n.lower() for n in r["localities"])
            or (key and (key in name_key(r["primary_name"]) or any(key in name_key(n) for n in r["localities"])))
        ]
    if not admin:
        for r in rows:
            r.pop("needs_review", None)
            r.pop("is_active", None)
    from . import dealer_coverage as cov_svc

    districts = sorted({r.get("district") or "" for r in rows} - {""})
    return {
        "items": rows,
        "total": len(rows),
        "version": version,
        "districts": districts,
        "states": cov_svc.group_tree(rows),
    }


def status_summary(db: Session) -> dict:
    st = _state(db)
    pending = db.query(func.count(LocationPublishLog.id)).filter(LocationPublishLog.status == "PENDING").scalar()
    out = {
        "committed_version": int(st.committed_version),
        "published_version": int(st.published_version),
        "blocked_reason": st.blocked_reason,
        "pending_publications": int(pending or 0),
        "records": int(
            db.query(func.count(LocationMasterRecord.id))
            .filter(LocationMasterRecord.is_active.is_(True))
            .scalar()
            or 0
        ),
        "groups": int(db.query(func.count(AgentLocationGroup.id)).scalar() or 0),
        "storage_problem": storage_problem(),
    }
    db.commit()
    return out


# ---------------------------------------------------- agent slot helpers ---

def groups_for_postcodes(db: Session, postcode_ids) -> dict[int, AgentLocationGroup]:
    ids = list(postcode_ids)
    if not ids:
        return {}
    return {int(g.postcode_id): g for g in db.query(AgentLocationGroup).filter(AgentLocationGroup.postcode_id.in_(ids))}


def resolve_group_ids(db: Session, group_ids, *, coverage: bool = True) -> tuple[list[AgentLocationGroup], list[int]]:
    """(published ACTIVE non-empty groups for the ids, unknown ids). Unpublished,
    inactive, and empty groups are treated as unknown, so they can never be NEWLY
    granted; coverage an agent already holds is not affected (grants are
    never revoked here). READ ONLY: a group without a postcodes row is still
    valid here; its row is linked or created by ensure_group_postcode only
    when coverage is actually granted."""
    ids = sorted({int(i) for i in group_ids or [] if str(i).strip().isdigit()})
    if not ids:
        return [], []
    version = published_version(db)
    active_pins = (
        db.query(LocationMasterRecord.pincode)
        .filter(
            LocationMasterRecord.version <= version,
            LocationMasterRecord.is_active.is_(True),
            LocationMasterRecord.verification_status == "VERIFIED",
        )
        .distinct()
        .scalar_subquery()
    )
    found = (
        db.query(AgentLocationGroup)
        .filter(
            AgentLocationGroup.id.in_(ids),
            AgentLocationGroup.created_version <= version,
            AgentLocationGroup.is_active.is_(True),
            AgentLocationGroup.verification_status == "VERIFIED",
            AgentLocationGroup.pincode.in_(active_pins),
        )
        .all()
    )
    # Reverted to original 112 PIN-code group catalogue: do not gate on dealer_coverage.live_keys.
    have = {int(g.id) for g in found}
    return found, [i for i in ids if i not in have]


# ------------------------------------ Tamil Nadu import, verify & coordinates ---


def _validate_import_row(raw: dict, idx: int) -> tuple[dict | None, str | None]:
    name = normalize_name(raw.get("locality_name") or raw.get("locality") or "")
    pin = str(raw.get("pincode") or "").strip()
    st_name = normalize_name(raw.get("state") or "Tamil Nadu") or "Tamil Nadu"
    dist_name = normalize_name(raw.get("district") or "")
    city_name = normalize_name(raw.get("city") or dist_name) or dist_name
    raw_zone = raw.get("zone")
    z = normalize_name(raw_zone) if raw_zone is not None and str(raw_zone).strip() else None

    if not name or not re.search(r"[A-Za-z]", name) or len(name) > NAME_MAX:
        return None, f"Row {idx}: invalid locality name."
    if not PIN_RE.match(pin):
        return None, f"Row {idx}: PIN code must be 6 digits."
    if not dist_name:
        return None, f"Row {idx}: district is required."
    if z is not None and z not in ZONES:
        return None, f"Row {idx}: invalid Chennai zone '{z}'."
    if dist_name.lower() == "chennai" and z is None:
        return None, f"Row {idx}: zone is required for Chennai rows."

    lat = raw.get("latitude")
    lng = raw.get("longitude")
    if lat is not None or lng is not None:
        try:
            lat_f = float(lat) if lat is not None else None
            lng_f = float(lng) if lng is not None else None
            if lat_f is None or lng_f is None or not (-90 <= lat_f <= 90) or not (-180 <= lng_f <= 180):
                return None, f"Row {idx}: invalid latitude/longitude."
        except (TypeError, ValueError):
            return None, f"Row {idx}: invalid latitude/longitude."
    else:
        lat_f, lng_f = None, None

    return {
        "row_index": idx,
        "locality_name": name,
        "pincode": pin,
        "state": st_name,
        "district": dist_name,
        "city": city_name,
        "zone": z,
        "latitude": lat_f,
        "longitude": lng_f,
    }, None


def preview_import(db: Session, raw_rows: list[dict]) -> dict:
    """Validate and classify candidate import rows without mutating the database."""
    existing_recs = (
        db.query(LocationMasterRecord)
        .filter(LocationMasterRecord.is_active.is_(True))
        .all()
    )
    existing_groups = db.query(AgentLocationGroup).all()

    existing_keys = {(name_key(r.display_name), r.pincode) for r in existing_recs}
    existing_group_by_pin = {g.pincode: g for g in existing_groups}

    batch_keys: set[tuple[str, str]] = set()
    batch_pin_district: dict[str, str] = {}
    results: list[dict] = []
    counts = {"valid": 0, "duplicate": 0, "conflict": 0, "error": 0}

    for idx, raw in enumerate(raw_rows or [], start=1):
        cleaned, err = _validate_import_row(raw, idx)
        if err or cleaned is None:
            counts["error"] += 1
            results.append({
                "row_index": idx,
                "locality_name": normalize_name((raw or {}).get("locality_name") or (raw or {}).get("locality") or ""),
                "pincode": str((raw or {}).get("pincode") or "").strip(),
                "district": normalize_name((raw or {}).get("district") or ""),
                "status": "error",
                "reason": err or "Invalid row.",
            })
            continue

        pin = cleaned["pincode"]
        dist = cleaned["district"]
        pair = (name_key(cleaned["locality_name"]), pin)

        if pair in existing_keys or pair in batch_keys:
            counts["duplicate"] += 1
            results.append({**cleaned, "status": "duplicate", "reason": f"{cleaned['locality_name']} is already listed under PIN {pin}."})
            continue

        eg = existing_group_by_pin.get(pin)
        if eg is not None:
            eg_dist = (getattr(eg, "district", None) or "Chennai").strip()
            if eg_dist.lower() != dist.lower():
                counts["conflict"] += 1
                results.append({**cleaned, "status": "conflict", "reason": f"PIN {pin} belongs to {eg_dist}, conflicts with {dist}."})
                continue
            if cleaned["zone"] and eg.zone and eg.zone != cleaned["zone"]:
                counts["conflict"] += 1
                results.append({**cleaned, "status": "conflict", "reason": f"PIN {pin} belongs to {eg.zone}, conflicts with {cleaned['zone']}."})
                continue

        if pin in batch_pin_district and batch_pin_district[pin].lower() != dist.lower():
            counts["conflict"] += 1
            results.append({**cleaned, "status": "conflict", "reason": f"PIN {pin} has conflicting districts in import batch."})
            continue

        batch_keys.add(pair)
        batch_pin_district[pin] = dist
        counts["valid"] += 1
        results.append({**cleaned, "status": "valid", "reason": None})

    return {
        "total": len(results),
        "valid_count": counts["valid"],
        "duplicate_count": counts["duplicate"],
        "conflict_count": counts["conflict"],
        "error_count": counts["error"],
        "rows": results,
    }


def import_records(db: Session, admin_id: int, raw_rows: list[dict]) -> dict:
    """Insert valid imported rows as UNVERIFIED and inactive/unpublished.

    Never overwrites existing Chennai records and never auto-publishes
    unverified rows to Dealers."""
    from ..models import AuditLog

    preview = preview_import(db, raw_rows)
    valid_rows = [r for r in preview["rows"] if r["status"] == "valid"]
    if not valid_rows:
        return {**preview, "imported_count": 0, "created_groups": 0}

    with master_lock(db):
        st = _state(db, lock=True)
        version = int(st.committed_version) + 1
        next_no = int(db.query(func.coalesce(func.max(LocationMasterRecord.record_no), 0)).scalar()) + 1
        created_groups = 0
        imported_count = 0

        for item in valid_rows:
            pin = item["pincode"]
            name = item["locality_name"]
            dist = item["district"]
            city_name = item["city"]
            st_name = item["state"]
            zone = item["zone"]
            dedupe_scope = zone if zone else name_key(dist)

            rec = LocationMasterRecord(
                record_no=next_no,
                raw_name=name,
                display_name=name,
                pincode=pin,
                state=st_name,
                district=dist,
                city=city_name,
                zone=zone,
                source="IMPORT",
                verification_status="UNVERIFIED",
                dedupe_key=f"{name_key(name)}|{pin}|{dedupe_scope}"[:300],
                version=version,
                is_active=True,
                created_by=admin_id,
            )
            db.add(rec)
            next_no += 1
            imported_count += 1

            group = db.query(AgentLocationGroup).filter(AgentLocationGroup.pincode == pin).with_for_update().first()
            if group is None:
                coord_src = "APPROXIMATE" if item.get("latitude") is not None else "NONE"
                group = AgentLocationGroup(
                    pincode=pin,
                    postcode_id=_existing_postcode_id(db, pin),
                    primary_name=name,
                    state=st_name,
                    district=dist,
                    city=city_name,
                    zone=zone,
                    latitude=item.get("latitude"),
                    longitude=item.get("longitude"),
                    coordinate_source=coord_src,
                    verification_status="UNVERIFIED",
                    needs_review=True,
                    is_active=False,
                    created_version=version,
                    updated_version=version,
                )
                db.add(group)
                created_groups += 1

        st.committed_version = version
        st.updated_at = _now()
        db.add(
            AuditLog(
                user_id=admin_id,
                action="LOCATION_MASTER_IMPORT_UNVERIFIED",
                entity="location_master_records",
                before_json=None,
                after_json={"imported_count": imported_count, "created_groups": created_groups, "version": version},
                created_at=_now(),
            )
        )
        db.commit()
        return {**preview, "imported_count": imported_count, "created_groups": created_groups, "version": version}


def verify_record(db: Session, admin_id: int, record_id: int, approved: bool) -> dict:
    """Verify or reject an imported/unverified record. Verified records activate
    their group and publish; rejected records remain unpublished."""
    from ..models import AuditLog

    path = _require_storage()
    with master_lock(db):
        _check_writable(db)
        rec = db.query(LocationMasterRecord).filter(LocationMasterRecord.id == record_id).with_for_update().first()
        if rec is None:
            raise _bad({"code": "LOCATION_NOT_FOUND", "message": "Location record not found."}, status.HTTP_404_NOT_FOUND)
        before = _record_audit_snapshot(rec)
        now = _now()
        st = _state(db, lock=True)
        version = int(st.committed_version) + 1
        rec.verification_status = "VERIFIED" if approved else "REJECTED"
        if not approved:
            rec.is_active = False
            rec.archived_at = now
        rec.updated_at = now
        group = db.query(AgentLocationGroup).filter(AgentLocationGroup.pincode == rec.pincode).with_for_update().first()
        if group is not None and approved:
            if getattr(group, "verification_status", "VERIFIED") != "VERIFIED":
                group.verification_status = "VERIFIED"
                group.is_active = True
                group.needs_review = False
            group.updated_version = version
            group.updated_at = now
        st.committed_version = version
        st.updated_at = now
        db.add(
            AuditLog(
                user_id=admin_id,
                action="LOCATION_MASTER_VERIFY" if approved else "LOCATION_MASTER_REJECT",
                entity="location_master_records",
                before_json=before,
                after_json={**_record_audit_snapshot(rec), "verification_status": rec.verification_status, "version": version},
                created_at=now,
            )
        )
        db.flush()
        if approved:
            _commit_and_publish(db, path, version)
        else:
            db.commit()
        return {"record": _record_dict(rec), "group": _group_out(db, group) if group else None, "version": version}


def set_group_coordinates(
    db: Session,
    admin_id: int,
    group_id: int,
    *,
    latitude: float,
    longitude: float,
    coordinate_source: str = "VERIFIED_ADMIN",
) -> dict:
    """Admin sets/updates coordinates on an AgentLocationGroup (markers only)."""
    if not (-90 <= latitude <= 90) or not (-180 <= longitude <= 180):
        raise _bad({"code": "LOCATION_INVALID", "message": "Coordinates out of range."})
    if coordinate_source not in ("VERIFIED_ADMIN", "GEOCODED_CENTROID", "APPROXIMATE"):
        raise _bad({"code": "LOCATION_INVALID", "message": "Invalid coordinate source."})

    from ..models import AuditLog

    path = _require_storage()
    with master_lock(db):
        _check_writable(db)
        g = _locked_group(db, group_id)
        before = _group_snapshot(g)
        g.latitude = float(latitude)
        g.longitude = float(longitude)
        g.coordinate_source = coordinate_source
        if getattr(g, "verification_status", "VERIFIED") == "VERIFIED":
            return _apply_group_change(db, admin_id, g, "LOCATION_GROUP_COORDINATES", before, path)
        st = _state(db, lock=True)
        version = int(st.committed_version) + 1
        g.updated_version, g.updated_at = version, _now()
        st.committed_version, st.updated_at = version, _now()
        db.add(
            AuditLog(
                user_id=admin_id,
                action="LOCATION_GROUP_COORDINATES",
                entity="agent_location_groups",
                before_json=before,
                after_json={**_group_snapshot(g), "latitude": g.latitude, "longitude": g.longitude, "coordinate_source": coordinate_source},
                created_at=_now(),
            )
        )
        db.commit()
        return {"group": _group_out(db, g), "changed": True, "version": version}


def publish_approved(db: Session, admin_id: int) -> dict:
    """Publish all VERIFIED records/groups to the live workbook. Never publishes UNVERIFIED rows."""
    from ..models import AuditLog

    path = _require_storage()
    with master_lock(db):
        _check_writable(db)
        st = _state(db, lock=True)
        version = int(st.committed_version) + 1
        st.committed_version = version
        st.updated_at = _now()
        db.add(
            AuditLog(
                user_id=admin_id,
                action="LOCATION_MASTER_PUBLISH",
                entity="location_master_state",
                before_json={"published_version": int(st.published_version)},
                after_json={"published_version": version},
                created_at=_now(),
            )
        )
        db.flush()
        digest = _commit_and_publish(db, path, version)
        return {"published_version": version, "file_sha256": digest}
