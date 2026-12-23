"""Regression tests for area-based purchase deprecation (410 Gone) and PIN-group free trial."""
from __future__ import annotations

import uuid

from sqlalchemy import text

from app.models import AgentLocationGroup, LocationMasterRecord, Payment, Plan, Subscription
from tests.conftest import auth_header, make_postcode, register_master_group, register_phone


def _one_live_area(db) -> tuple[int, int]:
    rec = (
        db.query(LocationMasterRecord)
        .filter(
            LocationMasterRecord.verification_status == "VERIFIED",
            LocationMasterRecord.is_active.is_(True),
            LocationMasterRecord.district == "Chennai",
        )
        .first()
    )
    if rec is None:
        pc_id = make_postcode(db, "-dlct")
        gid = register_master_group(db, pc_id, "Test Chennai Area")
        grp = db.get(AgentLocationGroup, gid)
        assert grp is not None
        rec = (
            db.query(LocationMasterRecord)
            .filter(LocationMasterRecord.pincode == grp.pincode)
            .first()
        )
        assert rec is not None
        db.execute(
            text("UPDATE location_master_records SET district='Chennai' WHERE id=:i"),
            {"i": rec.id},
        )
        db.flush()
    grp = db.query(AgentLocationGroup).filter(AgentLocationGroup.pincode == rec.pincode).first()
    assert grp is not None
    return int(rec.id), int(grp.id)


def test_deprecated_area_purchase_routes_return_410_gone(client):
    c, db = client
    area_id, _ = _one_live_area(db)
    tok = register_phone(c, "+919580000001")["access_token"]
    h = auth_header(tok)

    # Deprecated area-based catalogue and purchased-areas endpoints return 410 Gone
    assert c.get("/locations/dealer-areas", headers=h).status_code == 410
    assert c.get("/broker/purchased-areas", headers=h).status_code == 410

    # /broker/trial rejects area_id with 410 Gone
    assert c.post("/broker/trial", json={"area_id": area_id}, headers=h).status_code == 410

    # /payments/checkout rejects area_ids with 410 Gone (or 503 when gateway unconfigured)
    r_chk = c.post(
        "/payments/checkout",
        json={"kind": "agent", "code": "RESTAMP_AGENT_PIN_30", "duration_days": 30, "area_ids": [area_id]},
        headers=h,
    )
    assert r_chk.status_code in (410, 503)

    # /subscriptions/bypass/dealer-pins rejects area_ids with 410 Gone (when bypass enabled) or 403/410
    r_bypass = c.post(
        "/subscriptions/bypass/dealer-pins",
        json={"area_ids": [area_id], "duration_days": 30, "idempotency_key": "depr-area-1"},
        headers=h,
    )
    assert r_bypass.status_code in (403, 410)


def test_pin_group_free_trial_and_duplicate_claim_prevention(client):
    c, db = client
    _, group_id = _one_live_area(db)
    tok = register_phone(c, "+919580000002")["access_token"]
    h = auth_header(tok)

    r_ok = c.post("/broker/trial", json={"group_id": group_id}, headers=h)
    assert r_ok.status_code == 200, r_ok.text
    assert r_ok.json()["has_plan"] is True

    # Cannot claim a second trial
    r_dup = c.post("/broker/trial", json={"group_id": group_id}, headers=h)
    assert r_dup.status_code == 409

    # Historical trial user (with prior RESTAMP_AGENT_TRIAL subscription) also blocked
    tok2 = register_phone(c, "+919580000003")["access_token"]
    uid2 = c.get("/auth/me", headers=auth_header(tok2)).json()["id"]

    trial_plan = db.query(Plan).filter(Plan.code == "RESTAMP_AGENT_TRIAL").first()
    if trial_plan is None:
        trial_plan = Plan(
            code="RESTAMP_AGENT_TRIAL",
            name="Dealer Free Trial",
            role="BROKER",
            price_paise=0,
            duration_days=None,
            status="ACTIVE",
            location_limit=1,
        )
        db.add(trial_plan)
        db.flush()
    hist_pay = Payment(
        user_id=uid2,
        provider="FREE_TRIAL",
        provider_payment_id=f"TRIAL-HIST-{uuid.uuid4().hex[:12]}",
        amount_paise=0,
        currency="INR",
        status="SUCCESS",
        plan_id=trial_plan.id,
        idempotency_key=uuid.uuid4().hex,
    )
    db.add(hist_pay)
    db.flush()
    db.add(Subscription(user_id=uid2, plan_id=trial_plan.id, payment_id=hist_pay.id, status="EXPIRED"))
    db.flush()
    r_hist = c.post("/broker/trial", json={"group_id": group_id}, headers=auth_header(tok2))
    assert r_hist.status_code == 409
