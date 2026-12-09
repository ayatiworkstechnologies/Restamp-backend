"""Admin-controlled, district-based Dealer location coverage.

Admin chooses two levels only: states/UTs, then districts of those states.
There is NO PIN-level choice. A Dealer may buy a PIN group exactly when:

  * the group is published, active, VERIFIED and has at least one published
    VERIFIED active locality record (location_master.list_groups /
    resolve_group_ids already enforce this), AND
  * its (state, district) is LIVE here: the district row is_active and its
    state row is_active.

So a newly verified + published PIN in a live district is available with no
further Admin action, and an unverified/rejected/unpublished one never is.

Draft vs live: ``selected`` is what Admin saved; ``is_active`` is what
Dealers are served. ``publish`` copies selected -> is_active. The explicit
deactivate/reactivate endpoints change both immediately (blocking new
purchases at once). Nothing here touches dealer_pin_subscriptions: coverage
already bought stays valid until its own expires_at.

Identity: a district is (states.id, name_key(district)). Groups and records
store state/district as text, so they are matched by the parent state's
name AND the district key, never the district name alone.
"""
from __future__ import annotations

from datetime import datetime, timezone

from fastapi import HTTPException, status
from sqlalchemy import func
from sqlalchemy.orm import Session

from ..models import AuditLog, City, District, State
from ..models.location_master import (
    AgentLocationGroup,
    DistrictMaster,
    DealerCoverageDistrict,
    DealerCoverageState,
    LocationMasterRecord,
)
from . import location_master as lm_svc

MAX_SELECTION = 1000


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _bad(detail: str, code: int = status.HTTP_422_UNPROCESSABLE_CONTENT) -> HTTPException:
    return HTTPException(status_code=code, detail=detail)


def coverage_key(state_name, district_name) -> tuple[str, str]:
    return (" ".join(str(state_name or "").split()).lower(), lm_svc.name_key(district_name))


def live_keys(db: Session) -> set[tuple[str, str]]:
    """(state name lower, district key) pairs Dealers may buy in right now."""
    rows = (
        db.query(State.name, DealerCoverageDistrict.district_key)
        .join(DealerCoverageDistrict, DealerCoverageDistrict.state_id == State.id)
        .join(DealerCoverageState, DealerCoverageState.state_id == State.id)
        .filter(DealerCoverageDistrict.is_active.is_(True), DealerCoverageState.is_active.is_(True))
        .all()
    )
    return {(" ".join(str(s).split()).lower(), k) for s, k in rows}


def is_live(keys: set[tuple[str, str]], state_name, district_name) -> bool:
    return coverage_key(state_name, district_name) in keys


def group_tree(rows: list[dict]) -> list[dict]:
    """Group Dealer PIN rows as state -> district (organisation only)."""
    tree: dict[str, dict[str, int]] = {}
    for r in rows:
        tree.setdefault(r.get("state") or "", {}).setdefault(r.get("district") or "", 0)
        tree[r.get("state") or ""][r.get("district") or ""] += 1
    return [
        {"state": s, "districts": [{"district": d, "pin_count": n} for d, n in sorted(ds.items())]}
        for s, ds in sorted(tree.items())
    ]


# ------------------------------------------------------------- catalogue ---

def _state_or_404(db: Session, state_id: int) -> State:
    st = db.query(State).filter(State.id == int(state_id)).first()
    if st is None:
        raise _bad("State not found", status.HTTP_404_NOT_FOUND)
    return st


def _district_catalogue(db: Session, state: State) -> dict[str, str]:
    """{district key: display name} known for ONE state: the location chain
    (districts under the state's cities) plus Agent Location Master
    records/groups recorded under the same state name."""
    out: dict[str, str] = {}
    # q3r4s5t6u7v8: the India district master (selectable even before any
    # area of the district is imported).
    for name, key in db.query(DistrictMaster.name, DistrictMaster.name_key).filter(
        DistrictMaster.state_id == state.id, DistrictMaster.is_active.is_(True)
    ):
        if key:
            out.setdefault(key, lm_svc.normalize_name(name))
    for (name,) in (
        db.query(District.name).join(City, District.city_id == City.id).filter(City.state_id == state.id).distinct()
    ):
        k = lm_svc.name_key(name)
        if k:
            out.setdefault(k, lm_svc.normalize_name(name))
    s_low = state.name.strip().lower()
    for model in (LocationMasterRecord, AgentLocationGroup):
        for (name,) in db.query(model.district).filter(func.lower(func.trim(model.state)) == s_low).distinct():
            k = lm_svc.name_key(name)
            if k:
                out[k] = lm_svc.normalize_name(name)  # master spelling wins
    for row in db.query(DealerCoverageDistrict).filter(DealerCoverageDistrict.state_id == state.id):
        out.setdefault(row.district_key, row.district_name)
    return out


def _district_counts(db: Session, state: State) -> dict[str, dict]:
    """Per district key: eligible PINs (published, verified, active, non-empty
    groups; coverage NOT applied), verified locality records, pending and
    rejected records. All counts come from the backend catalogue."""
    s_low = state.name.strip().lower()
    counts: dict[str, dict] = {}

    def slot(name):
        return counts.setdefault(lm_svc.name_key(name), {
            "eligible_pins": 0, "verified_localities": 0, "pending_records": 0, "rejected_records": 0,
            "unpublished_records": 0, "eligible_areas": 0})

    eligible = lm_svc.list_groups(db, state=state.name, coverage=False)["items"]
    for g in eligible:
        c = slot(g.get("district"))
        c["eligible_pins"] += 1
        c["verified_localities"] += int(g.get("locality_count") or 0)
    pub = lm_svc.published_version(db)
    rows = (
        db.query(LocationMasterRecord.district, LocationMasterRecord.verification_status,
                 LocationMasterRecord.version <= pub, func.count())
        .filter(func.lower(func.trim(LocationMasterRecord.state)) == s_low, LocationMasterRecord.is_active.is_(True))
        .group_by(LocationMasterRecord.district, LocationMasterRecord.verification_status,
                  LocationMasterRecord.version <= pub)
        .all()
    )
    for district, vs, published, n in rows:
        if vs == "UNVERIFIED":
            slot(district)["pending_records"] += int(n)
        elif vs == "REJECTED":
            slot(district)["rejected_records"] += int(n)
        elif not published:
            slot(district)["unpublished_records"] += int(n)
    from . import dealer_areas as area_svc

    for r, g in area_svc._eligible(db, None, coverage=False):
        if (g.state or "").strip().lower() == s_low:
            slot(g.district)["eligible_areas"] += 1
    return counts


def admin_states(db: Session, q: str | None = None) -> list[dict]:
    rows = {int(r.state_id): r for r in db.query(DealerCoverageState)}
    sel = dict(
        db.query(DealerCoverageDistrict.state_id, func.count())
        .filter(DealerCoverageDistrict.selected.is_(True)).group_by(DealerCoverageDistrict.state_id).all()
    )
    live = dict(
        db.query(DealerCoverageDistrict.state_id, func.count())
        .filter(DealerCoverageDistrict.is_active.is_(True)).group_by(DealerCoverageDistrict.state_id).all()
    )
    term = (q or "").strip().lower()
    out = []
    for st in db.query(State).order_by(State.name):
        if term and term not in st.name.lower() and term != (st.code or "").lower():
            continue
        r = rows.get(int(st.id))
        out.append({
            "state_id": int(st.id), "name": st.name, "code": st.code,
            "selected": bool(r and r.selected), "is_active": bool(r and r.is_active),
            "published_at": r.published_at if r else None,
            "selected_districts": int(sel.get(st.id, 0)), "active_districts": int(live.get(st.id, 0)),
        })
    return out


def admin_districts(db: Session, state_id: int, q: str | None = None) -> dict:
    st = _state_or_404(db, state_id)
    cat = _district_catalogue(db, st)
    counts = _district_counts(db, st)
    rows = {r.district_key: r for r in db.query(DealerCoverageDistrict).filter(DealerCoverageDistrict.state_id == st.id)}
    term = (q or "").strip().lower()
    items = []
    for key, name in sorted(cat.items(), key=lambda kv: kv[1].lower()):
        if term and term not in name.lower():
            continue
        r = rows.get(key)
        c = counts.get(key) or {"eligible_pins": 0, "verified_localities": 0, "pending_records": 0,
                                "rejected_records": 0, "unpublished_records": 0, "eligible_areas": 0}
        items.append({
            "id": int(r.id) if r else None, "state_id": int(st.id), "state": st.name,
            "district": name, "district_key": key,
            "selected": bool(r and r.selected), "is_active": bool(r and r.is_active),
            "published_at": r.published_at if r else None,
            "deactivated_at": r.deactivated_at if r else None,
            **c,
        })
    sr = db.query(DealerCoverageState).filter(DealerCoverageState.state_id == st.id).first()
    return {
        "state_id": int(st.id), "state": st.name,
        "state_selected": bool(sr and sr.selected), "state_active": bool(sr and sr.is_active),
        "items": items, "total": len(items),
    }


def admin_districts_multi(db: Session, state_ids: list[int], q: str | None = None) -> dict:
    """Districts of SEVERAL states in one list (each labelled with its
    parent state), for the combined Admin district selector."""
    items = []
    for sid in sorted({int(s) for s in state_ids})[:100]:
        items.extend(admin_districts(db, sid, q)["items"])
    items.sort(key=lambda d: (d["district"].lower(), d["state"].lower()))
    return {"items": items, "total": len(items)}


def admin_areas(db: Session, state_id: int, district: str) -> dict:
    """Every Location Master record of ONE district with its status, so Admin
    sees eligible areas and pending / rejected / unpublished ones separately."""
    st = _state_or_404(db, state_id)
    key = lm_svc.name_key(district)
    pub = lm_svc.published_version(db)
    from . import dealer_areas as area_svc

    eligible = {int(r.id) for r, _g in area_svc._eligible(db, None, coverage=False)}
    recs = (
        db.query(LocationMasterRecord)
        .filter(func.lower(func.trim(LocationMasterRecord.state)) == st.name.strip().lower(),
                LocationMasterRecord.is_active.is_(True))
        .order_by(LocationMasterRecord.display_name)
        .all()
    )
    items = []
    for r in recs:
        if lm_svc.name_key(r.district) != key:
            continue
        if r.verification_status != "VERIFIED":
            st_label = "PENDING" if r.verification_status == "UNVERIFIED" else "REJECTED"
        elif r.version > pub:
            st_label = "UNPUBLISHED"
        elif int(r.id) in eligible:
            st_label = "ELIGIBLE"
        else:
            st_label = "INACTIVE_PIN"
        items.append({"id": int(r.id), "name": r.display_name, "pincode": r.pincode, "status": st_label})
    return {"state": st.name, "district": district, "items": items, "total": len(items)}


# ------------------------------------------------------------- mutations ---

def bootstrap_live(db: Session, state_name: str, district_name: str) -> bool:
    """Make (state, district) live IF no coverage row exists for it yet.
    Used only by the initial catalogue seed; never overrides an Admin
    choice. False when the state is not in ``states`` or a row exists."""
    st = db.query(State).filter(func.lower(State.name) == state_name.strip().lower()).first()
    key = lm_svc.name_key(district_name)
    if st is None or not key:
        return False
    if db.query(DealerCoverageDistrict.id).filter(
        DealerCoverageDistrict.state_id == st.id, DealerCoverageDistrict.district_key == key
    ).first() is not None:
        return False
    now = _now()
    sr = db.query(DealerCoverageState).filter(DealerCoverageState.state_id == st.id).first()
    if sr is None:
        db.add(DealerCoverageState(state_id=st.id, selected=True, is_active=True, published_at=now))
    db.add(DealerCoverageDistrict(state_id=st.id, district_name=lm_svc.normalize_name(district_name)[:100],
                                  district_key=key[:100], selected=True, is_active=True, published_at=now))
    db.flush()
    return True


def _audit(db: Session, admin_id: int, action: str, before, after) -> None:
    db.add(AuditLog(user_id=admin_id, action=action, entity="dealer_coverage",
                    before_json=before, after_json=after, created_at=_now()))


def _state_row(db: Session, state_id: int) -> DealerCoverageState:
    row = db.query(DealerCoverageState).filter(DealerCoverageState.state_id == state_id).with_for_update().first()
    if row is None:
        row = DealerCoverageState(state_id=state_id, selected=False, is_active=False)
        db.add(row)
        db.flush()
    return row


def save_selection(db: Session, admin_id: int, state_ids: list[int], districts: list[dict]) -> dict:
    """Replace the DRAFT selection (``selected``). Live coverage is unchanged
    until publish. Every district must belong to one of ``state_ids`` and to
    that state's catalogue; duplicates collapse to one."""
    sids = sorted({int(s) for s in state_ids})
    if len(sids) > 100 or len(districts) > MAX_SELECTION:
        raise _bad("Too many items selected")
    states = {int(s.id): s for s in db.query(State).filter(State.id.in_(sids))} if sids else {}
    if len(states) != len(sids):
        raise _bad("Unknown state")
    wanted: dict[tuple[int, str], str] = {}
    catalogues: dict[int, dict[str, str]] = {}
    for d in districts:
        sid = int(d["state_id"])
        if sid not in states:
            raise _bad("District state is not selected")
        cat = catalogues.setdefault(sid, _district_catalogue(db, states[sid]))
        key = lm_svc.name_key(d["district"])
        if key not in cat:
            raise _bad("Unknown district for state")
        wanted[(sid, key)] = cat[key]

    now = _now()
    before = {"states": [int(r.state_id) for r in db.query(DealerCoverageState).filter(DealerCoverageState.selected.is_(True))],
              "districts": [[int(r.state_id), r.district_key] for r in
                            db.query(DealerCoverageDistrict).filter(DealerCoverageDistrict.selected.is_(True))]}
    for r in db.query(DealerCoverageState).with_for_update():
        r.selected = int(r.state_id) in states
        r.updated_by, r.updated_at = admin_id, now
    for sid in states:
        _state_row(db, sid).selected = True
    existing = {(int(r.state_id), r.district_key): r for r in db.query(DealerCoverageDistrict).with_for_update()}
    for k, r in existing.items():
        r.selected = k in wanted
        r.updated_by, r.updated_at = admin_id, now
    for (sid, key), name in wanted.items():
        if (sid, key) not in existing:
            db.add(DealerCoverageDistrict(state_id=sid, district_name=name[:100], district_key=key[:100],
                                          selected=True, is_active=False, updated_by=admin_id, updated_at=now))
    _audit(db, admin_id, "DEALER_COVERAGE_SAVE", before,
           {"states": sids, "districts": [[s, k] for s, k in sorted(wanted)]})
    db.flush()
    return overview(db)


def publish(db: Session, admin_id: int) -> dict:
    """Make the saved draft live: is_active = selected for every state and
    district. Turning a district off records deactivated_at; existing Dealer
    subscriptions are never touched."""
    now = _now()
    changed = []
    for r in db.query(DealerCoverageState).with_for_update():
        if bool(r.is_active) != bool(r.selected):
            changed.append(["state", int(r.state_id), bool(r.selected)])
        r.is_active = bool(r.selected)
        if r.selected:
            r.published_at = now
        r.updated_by, r.updated_at = admin_id, now
    for r in db.query(DealerCoverageDistrict).with_for_update():
        if bool(r.is_active) != bool(r.selected):
            changed.append(["district", int(r.state_id), r.district_key, bool(r.selected)])
            if not r.selected:
                r.deactivated_at = now
        r.is_active = bool(r.selected)
        if r.selected:
            r.published_at = now
        r.updated_by, r.updated_at = admin_id, now
    _audit(db, admin_id, "DEALER_COVERAGE_PUBLISH", None, {"changes": changed})
    db.flush()
    return overview(db)


def set_state_active(db: Session, admin_id: int, state_id: int, active: bool) -> dict:
    """Immediate (no publish step). Deactivating blocks every district of the
    state for NEW purchases; district choices are kept for reactivation."""
    _state_or_404(db, state_id)
    r = _state_row(db, int(state_id))
    before = {"selected": bool(r.selected), "is_active": bool(r.is_active)}
    r.selected = r.is_active = bool(active)
    now = _now()
    if active:
        r.published_at = now
    r.updated_by, r.updated_at = admin_id, now
    _audit(db, admin_id, "DEALER_COVERAGE_STATE_" + ("ACTIVATE" if active else "DEACTIVATE"),
           before, {"state_id": int(state_id), "is_active": bool(active)})
    db.flush()
    return overview(db)


def set_district_active(db: Session, admin_id: int, district_id: int, active: bool) -> dict:
    """Immediate. Deactivate: no NEW purchase in this district from now on;
    bought coverage runs to its own expiry. Reactivate also activates the
    parent state so the change actually takes effect."""
    r = db.query(DealerCoverageDistrict).filter(DealerCoverageDistrict.id == int(district_id)).with_for_update().first()
    if r is None:
        raise _bad("District not found", status.HTTP_404_NOT_FOUND)
    before = {"selected": bool(r.selected), "is_active": bool(r.is_active)}
    now = _now()
    r.selected = r.is_active = bool(active)
    if active:
        r.published_at = now
        sr = _state_row(db, int(r.state_id))
        if not sr.is_active:
            sr.selected = sr.is_active = True
            sr.published_at, sr.updated_by, sr.updated_at = now, admin_id, now
    else:
        r.deactivated_at = now
    r.updated_by, r.updated_at = admin_id, now
    _audit(db, admin_id, "DEALER_COVERAGE_DISTRICT_" + ("ACTIVATE" if active else "DEACTIVATE"),
           before, {"district_id": int(r.id), "is_active": bool(active)})
    db.flush()
    return overview(db)


def overview(db: Session) -> dict:
    """Admin summary: selected (draft) and live states/districts with
    automatically included PIN counts, and whether the draft is unpublished."""
    states = {int(s.id): s for s in db.query(State)}
    st_rows = {int(r.state_id): r for r in db.query(DealerCoverageState)}
    d_rows = db.query(DealerCoverageDistrict).order_by(DealerCoverageDistrict.district_name).all()
    eligible = lm_svc.list_groups(db, coverage=False)["items"]
    per_key: dict[tuple[str, str], int] = {}
    for g in eligible:
        k = coverage_key(g.get("state"), g.get("district"))
        per_key[k] = per_key.get(k, 0) + 1
    pending = (
        db.query(LocationMasterRecord.state, LocationMasterRecord.district, func.count())
        .filter(LocationMasterRecord.is_active.is_(True), LocationMasterRecord.verification_status == "UNVERIFIED")
        .group_by(LocationMasterRecord.state, LocationMasterRecord.district).all()
    )
    pend = {coverage_key(s, d): int(n) for s, d, n in pending}
    out_states: dict[int, dict] = {}
    for sid, r in st_rows.items():
        if not (r.selected or r.is_active) or sid not in states:
            continue
        out_states[sid] = {"state_id": sid, "state": states[sid].name, "selected": bool(r.selected),
                           "is_active": bool(r.is_active), "districts": []}
    dirty = any(bool(r.selected) != bool(r.is_active) for r in st_rows.values())
    live_pins = 0
    for r in d_rows:
        dirty = dirty or bool(r.selected) != bool(r.is_active)
        if not (r.selected or r.is_active) or int(r.state_id) not in states:
            continue
        st = states[int(r.state_id)]
        k = (" ".join(st.name.split()).lower(), r.district_key)
        sr = st_rows.get(int(r.state_id))
        entry = out_states.setdefault(int(r.state_id), {
            "state_id": int(r.state_id), "state": st.name, "selected": bool(sr and sr.selected),
            "is_active": bool(sr and sr.is_active), "districts": []})
        live = bool(r.is_active and sr and sr.is_active)
        if live:
            live_pins += per_key.get(k, 0)
        entry["districts"].append({
            "id": int(r.id), "district": r.district_name, "selected": bool(r.selected),
            "is_active": bool(r.is_active), "live": live, "eligible_pins": per_key.get(k, 0),
            "pending_records": pend.get(k, 0), "published_at": r.published_at,
            "deactivated_at": r.deactivated_at,
        })
    return {
        "states": sorted(out_states.values(), key=lambda s: s["state"]),
        "live_pin_count": live_pins,
        "unpublished_changes": dirty,
    }


# ------------------------------------------------------ district master ---

def import_district_master(db: Session, rows: list[dict], *, source: str = "IMPORT") -> dict:
    """Add (state, district[, lgd_code]) rows to the India district master.

    Additive and idempotent: an existing (state, district) is left as is;
    nothing is updated or deleted. A row whose state is not in ``states``
    (name or code), with an empty district, or whose LGD code already belongs
    to another district is rejected and reported, never guessed. Flushes;
    the caller commits."""
    by_name = {s.name.strip().lower(): s for s in db.query(State)}
    by_code = {(s.code or "").strip().lower(): s for s in by_name.values() if s.code}
    existing = {(int(d.state_id), d.name_key) for d in db.query(DistrictMaster)}
    codes = {d.lgd_code for d in db.query(DistrictMaster) if d.lgd_code}
    added, skipped, errors = 0, 0, []
    for i, raw in enumerate(rows, start=1):
        st_raw = str(raw.get("state") or "").strip().lower()
        st = by_name.get(st_raw) or by_code.get(st_raw)
        name = lm_svc.normalize_name(raw.get("district"))
        key = lm_svc.name_key(name)
        code = str(raw.get("lgd_code") or "").strip() or None
        if st is None:
            errors.append({"row": i, "reason": "unknown state"})
            continue
        if not key or len(name) > 100:
            errors.append({"row": i, "reason": "invalid district"})
            continue
        if (int(st.id), key) in existing:
            skipped += 1
            continue
        if code and code in codes:
            errors.append({"row": i, "reason": "duplicate lgd_code"})
            continue
        db.add(DistrictMaster(state_id=st.id, name=name, name_key=key, lgd_code=code, source=source[:50]))
        existing.add((int(st.id), key))
        if code:
            codes.add(code)
        added += 1
    db.flush()
    return {"added": added, "skipped_existing": skipped, "errors": errors}
