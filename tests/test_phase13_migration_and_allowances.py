"""Phase 13 tests: migration f7a8b9c0d1e2 safety, Admin allowance preservation,
idempotency, and DB-over-env precedence for Owner free allowance.

Never executes Alembic against a live/staging/production DB: loads the
migration module directly and runs its SQL statements against the isolated
test session via monkeypatched ``alembic.op.execute``.
"""
from __future__ import annotations

import importlib.util
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import text

from app.models import (
    ContactCreditAccount,
    FreePlanAllowance,
    Payment,
    Plan,
    Subscription,
)
from app.services import capabilities, contact_credits, free_allowances, subscriptions
from tests.conftest import make_postcode


def _load_migration():
    path = (
        Path(__file__).resolve().parents[1]
        / "alembic"
        / "versions"
        / "f7a8b9c0d1e2_lifetime_free_allowances.py"
    )
    spec = importlib.util.spec_from_file_location("mig_f7a8b9c0d1e2", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _run_migration_on_session(session, monkeypatch):
    mod = _load_migration()
    monkeypatch.setattr(mod.op, "execute", lambda stmt: session.execute(stmt))
    mod.upgrade()
    session.flush()


def _mk_user(session, tag: str) -> int:
    session.execute(
        text(
            "INSERT INTO users (display_name, status) VALUES (:n, 'ACTIVE')"
        ),
        {"n": f"MigUser {tag}"},
    )
    uid = int(session.execute(text("SELECT LAST_INSERT_ID()")).scalar())
    session.flush()
    return uid


def _mk_listing(session, owner_id: int, tag: str, *, sub_id: int | None = None, deleted: bool = False) -> int:
    pc_id = make_postcode(session, tag=f"-m{tag}")
    session.execute(
        text(
            "INSERT INTO physical_properties (postcode_id, user_id, address_line, area_value, area_unit) "
            "VALUES (:pc, :u, '1 Mig Rd', 1000, 'sqft')"
        ),
        {"pc": pc_id, "u": owner_id},
    )
    pp_id = int(session.execute(text("SELECT LAST_INSERT_ID()")).scalar())
    deleted_at = datetime.now(timezone.utc).replace(tzinfo=None) if deleted else None
    session.execute(
        text(
            "INSERT INTO property_listings "
            "(physical_property_id, user_id, subscription_id, title, price_paise, price_period, "
            " transaction_type, property_type, verification_status, listing_status, deleted_at) "
            "VALUES (:pp, :u, :sid, :t, 500000000, 'TOTAL', 'BUY', 'APARTMENT', 'VERIFIED', 'AVAILABLE', :del)"
        ),
        {"pp": pp_id, "u": owner_id, "sid": sub_id, "t": f"Mig {tag}", "del": deleted_at},
    )
    lid = int(session.execute(text("SELECT LAST_INSERT_ID()")).scalar())
    session.flush()
    return lid


def test_migration_preserves_admin_configured_values_and_paid_records(client, monkeypatch):
    _c, session = client
    uid = _mk_user(session, "preserve")

    # Seed Admin-configured free plans (Buyer=6, Owner=5) with stale durations
    bp = session.query(Plan).filter(Plan.code == "RESTAMP_BUYER_FREE").first()
    if bp is None:
        bp = Plan(
            code="RESTAMP_BUYER_FREE", role="BUYER", name="RESTAMP FREE",
            price_paise=0, duration_days=15, lead_limit=6, status="ACTIVE",
            visible=True, billing_cycle="one_time", version=1,
        )
        session.add(bp)
    else:
        bp.duration_days = 15
        bp.lead_limit = 6

    op_plan = session.query(Plan).filter(Plan.code == "RESTAMP_OWNER_FREE").first()
    if op_plan is None:
        op_plan = Plan(
            code="RESTAMP_OWNER_FREE", role="OWNER", name="Free Plan",
            price_paise=0, duration_days=30, listing_limit=5, status="ACTIVE",
            visible=True, billing_cycle="one_time", version=1,
        )
        session.add(op_plan)
    else:
        op_plan.duration_days = 30
        op_plan.listing_limit = 5

    # Paid plan & paid subscription + payment record must stay untouched
    paid_end = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0) + timedelta(days=45)
    paid = Plan(
        code="PAID_KEEP_45", role="OWNER", name="Paid 45",
        price_paise=99900, duration_days=45, listing_limit=10, status="ACTIVE",
        visible=True, billing_cycle="one_time", version=1,
    )
    session.add(paid)
    session.flush()

    pay_buyer_free = Payment(
        user_id=uid, provider="FREE_PLAN", amount_paise=0, currency="INR",
        status="SUCCESS", plan_id=bp.id, idempotency_key=f"mig_bf_{uid}",
    )
    pay_owner_free = Payment(
        user_id=uid, provider="FREE_PLAN", amount_paise=0, currency="INR",
        status="SUCCESS", plan_id=op_plan.id, idempotency_key=f"mig_of_{uid}",
    )
    pay = Payment(
        user_id=uid, provider="CCAVENUE", amount_paise=99900, currency="INR",
        status="SUCCESS", plan_id=paid.id, idempotency_key=f"mig_paid_{uid}",
        provider_order_id=f"ORD_MIG_{uid}",
    )
    session.add_all([pay_buyer_free, pay_owner_free, pay])
    session.flush()
    pay_id = pay.id

    free_end = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=15)
    bsub = Subscription(
        user_id=uid, plan_id=bp.id, payment_id=pay_buyer_free.id, status="ACTIVE",
        start_date=datetime.now(timezone.utc).replace(tzinfo=None),
        end_date=free_end, snapshot_duration_days=15,
    )
    osub = Subscription(
        user_id=uid, plan_id=op_plan.id, payment_id=pay_owner_free.id, status="ACTIVE",
        start_date=datetime.now(timezone.utc).replace(tzinfo=None),
        end_date=free_end, snapshot_duration_days=30,
    )
    psub = Subscription(
        user_id=uid, plan_id=paid.id, payment_id=pay.id, status="ACTIVE",
        start_date=datetime.now(timezone.utc).replace(tzinfo=None),
        end_date=paid_end, snapshot_duration_days=45,
    )
    session.add_all([bsub, osub, psub])

    # Set Admin-configured free_plan_allowances rows (Buyer=6, Owner=5)
    for role, limit in (("BUYER", 6), ("OWNER", 5)):
        row = session.get(FreePlanAllowance, role)
        if row is None:
            session.add(FreePlanAllowance(role=role, allowance_limit=limit, version=2))
        else:
            row.allowance_limit = limit
            row.version = 2

    # Seed historical Buyer consumption (4 used) and Owner free listings (2 incl. 1 soft-deleted)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    cc = session.get(ContactCreditAccount, uid)
    if cc is None:
        session.add(ContactCreditAccount(user_id=uid, free_unlocks_used=4, credit_balance=10, created_at=now, updated_at=now))
    else:
        cc.free_unlocks_used = 4
        cc.credit_balance = 10
    _mk_listing(session, uid, "p1", sub_id=None, deleted=False)
    _mk_listing(session, uid, "p2", sub_id=None, deleted=True)
    session.flush()

    # Run migration TWICE to verify idempotency
    _run_migration_on_session(session, monkeypatch)
    _run_migration_on_session(session, monkeypatch)

    session.expire_all()
    bp_after = session.query(Plan).filter(Plan.code == "RESTAMP_BUYER_FREE").one()
    op_after = session.query(Plan).filter(Plan.code == "RESTAMP_OWNER_FREE").one()
    assert bp_after.duration_days is None and bp_after.lead_limit == 6
    assert op_after.duration_days is None and op_after.listing_limit == 5
    assert session.get(FreePlanAllowance, "BUYER").allowance_limit == 6
    assert session.get(FreePlanAllowance, "OWNER").allowance_limit == 5

    # Active free subscriptions cleared expiry; paid subscription & payment intact
    bsub_after = session.get(Subscription, bsub.id)
    osub_after = session.get(Subscription, osub.id)
    psub_after = session.get(Subscription, psub.id)
    pay_after = session.get(Payment, pay_id)
    assert bsub_after.end_date is None and bsub_after.snapshot_duration_days is None
    assert osub_after.end_date is None and osub_after.snapshot_duration_days is None
    assert psub_after.end_date == paid_end and psub_after.snapshot_duration_days == 45
    assert pay_after.status == "SUCCESS" and pay_after.amount_paise == 99900

    # Historical consumption untouched
    cc_after = session.get(ContactCreditAccount, uid)
    assert cc_after.free_unlocks_used == 4 and cc_after.credit_balance == 10
    assert subscriptions.free_owner_listing_count(session, uid) == 2


def test_migration_initializes_missing_allowances_and_null_plan_limits_to_3(client, monkeypatch):
    _c, session = client

    # Delete free_plan_allowances rows and set plan limits to NULL
    session.execute(text("DELETE FROM free_plan_allowances WHERE role IN ('BUYER', 'OWNER')"))
    bp = session.query(Plan).filter(Plan.code == "RESTAMP_BUYER_FREE").first()
    if bp is None:
        bp = Plan(
            code="RESTAMP_BUYER_FREE", role="BUYER", name="RESTAMP FREE",
            price_paise=0, duration_days=15, lead_limit=None, status="ACTIVE",
            visible=True, billing_cycle="one_time", version=1,
        )
        session.add(bp)
    else:
        bp.duration_days = 15
        bp.lead_limit = None

    op_plan = session.query(Plan).filter(Plan.code == "RESTAMP_OWNER_FREE").first()
    if op_plan is None:
        op_plan = Plan(
            code="RESTAMP_OWNER_FREE", role="OWNER", name="Free Plan",
            price_paise=0, duration_days=15, listing_limit=None, status="ACTIVE",
            visible=True, billing_cycle="one_time", version=1,
        )
        session.add(op_plan)
    else:
        op_plan.duration_days = 15
        op_plan.listing_limit = None
    session.flush()

    _run_migration_on_session(session, monkeypatch)
    _run_migration_on_session(session, monkeypatch)

    session.expire_all()
    assert session.get(FreePlanAllowance, "BUYER").allowance_limit == 3
    assert session.get(FreePlanAllowance, "OWNER").allowance_limit == 3
    assert session.query(Plan).filter(Plan.code == "RESTAMP_BUYER_FREE").one().lead_limit == 3
    assert session.query(Plan).filter(Plan.code == "RESTAMP_OWNER_FREE").one().listing_limit == 3


def test_allowance_adjust_below_and_above_usage_and_db_over_env_precedence(client, monkeypatch):
    _c, session = client
    uid = _mk_user(session, "adjust")
    session.execute(
        text("INSERT IGNORE INTO user_roles (user_id, role) VALUES (:u, 'OWNER'), (:u, 'BUYER')"),
        {"u": uid},
    )
    # Remove plan rows safely (clear dependent FK rows inside rolled-back test tx)
    session.execute(
        text(
            "DELETE s FROM subscriptions s JOIN plans p ON p.id = s.plan_id "
            "WHERE p.code IN ('RESTAMP_OWNER_FREE', 'RESTAMP_BUYER_FREE')"
        )
    )
    session.execute(
        text(
            "DELETE pv FROM plan_versions pv JOIN plans p ON p.id = pv.plan_id "
            "WHERE p.code IN ('RESTAMP_OWNER_FREE', 'RESTAMP_BUYER_FREE')"
        )
    )
    session.execute(text("DELETE FROM plans WHERE code IN ('RESTAMP_OWNER_FREE', 'RESTAMP_BUYER_FREE')"))
    session.execute(text("DELETE FROM free_plan_allowances WHERE role IN ('OWNER', 'BUYER')"))
    session.flush()

    # Env fallback applies ONLY when neither Plan nor FreePlanAllowance row exists
    monkeypatch.setenv("RESTAMP_FREE_OWNER_POSTING_LIMIT", "7")
    assert subscriptions.owner_free_limit(session) == 7
    assert capabilities.free_owner_allowance(session, uid) == 7

    # Once Admin DB row exists (even with different value 5), DB takes precedence over env=7
    session.add(FreePlanAllowance(role="OWNER", allowance_limit=5, version=1))
    session.flush()
    assert subscriptions.owner_free_limit(session) == 5
    assert capabilities.free_owner_allowance(session, uid) == 5

    # Buyer usage 4: reduce to 2 -> remaining 0; increase to 6 -> remaining 2
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    session.add(FreePlanAllowance(role="BUYER", allowance_limit=2, version=1))
    session.add(ContactCreditAccount(user_id=uid, free_unlocks_used=4, credit_balance=0, created_at=now, updated_at=now))
    session.flush()
    s_low = contact_credits.summary(session, uid)
    assert s_low["free_unlocks_remaining"] == 0
    assert s_low["free_unlocks_used"] == 4

    free_allowances.update_allowances(session, uid, {"BUYER": 6})
    session.flush()
    s_high = contact_credits.summary(session, uid)
    assert s_high["free_unlocks_remaining"] == 2
    assert s_high["free_unlocks_used"] == 4
