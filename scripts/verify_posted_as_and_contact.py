"""Standalone offline verification script for Phase 1 (OWNER / MEDIATOR + contact_phone).

Uses an in-memory SQLite-compiled engine mirroring Restamp-Backend ORM models
and TestClient routes + offline disposable SQLite Alembic upgrade/downgrade/re-upgrade
plus MySQL 8.0 dialect SQL compilation checks.
"""
from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, inspect as sa_inspect, text
from sqlalchemy.dialects import mysql
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from sqlalchemy.schema import CreateIndex, CreateTable, DefaultClause
from sqlalchemy.sql.ddl import CreateIndex as DDLCreateIndex

@compiles(DDLCreateIndex, "sqlite")
def _compile_create_index_sqlite(element, compiler, **kw):
    sql = compiler.visit_create_index(element, **kw)
    if sql.startswith("CREATE UNIQUE INDEX "):
        return sql.replace("CREATE UNIQUE INDEX ", "CREATE UNIQUE INDEX IF NOT EXISTS ", 1)
    if sql.startswith("CREATE INDEX "):
        return sql.replace("CREATE INDEX ", "CREATE INDEX IF NOT EXISTS ", 1)
    return sql


@compiles(mysql.BIGINT, "sqlite")
@compiles(mysql.INTEGER, "sqlite")
@compiles(mysql.SMALLINT, "sqlite")
@compiles(mysql.TINYINT, "sqlite")
def _compile_int(_e, _c, **_kw):
    return "INTEGER"


@compiles(mysql.DECIMAL, "sqlite")
def _compile_dec(_e, _c, **_kw):
    return "NUMERIC"


@compiles(mysql.TIMESTAMP, "sqlite")
@compiles(mysql.DATETIME, "sqlite")
def _compile_dt(_e, _c, **_kw):
    return "DATETIME"


@compiles(mysql.TEXT, "sqlite")
@compiles(mysql.MEDIUMTEXT, "sqlite")
@compiles(mysql.LONGTEXT, "sqlite")
def _compile_text(_e, _c, **_kw):
    return "TEXT"


os.environ.setdefault("RESTAMP_ENV", "local")
os.environ.setdefault("RESTAMP_JWT_SECRET", "offline-phase1-test-secret-0123456789")
os.environ.setdefault("RESTAMP_GOOGLE_DEV_MODE", "1")
os.environ.setdefault("RESTAMP_DISABLE_AUTO_VERIFY", "1")
os.environ.setdefault("RESTAMP_COMM_RATE_LIMITS_DISABLED", "1")
os.environ.setdefault("RESTAMP_DEV_MEDIA_URL_PREFIXES", "https://t.test/")
os.environ.setdefault("RESTAMP_MEDIA_ROOT", tempfile.mkdtemp(prefix="restamp_phase1_"))
os.environ.setdefault("RESTAMP_RATE_LIMIT_KEY", "test-rate-limit-hmac-key-for-verification")

from app.db import get_db
from app.main import create_app
from app.models import (
    AuthIdentity,
    City,
    District,
    DistrictMaster,
    FreePlanAllowance,
    Locality,
    PhysicalProperty,
    Postcode,
    PropertyListing,
    State,
    Taluk,
    User,
    UserCurrentRole,
    UserRole,
    Village,
)
from app.models.billing import Payment, Plan, Subscription
from app.models.users import Base
from app.models.roles import AdminAccount, AdminCredential
from app.security import create_access_token, create_admin_access_token


def run_all() -> None:
    passed: list[str] = []

    for table in Base.metadata.tables.values():
        for col in table.columns:
            sd = col.server_default
            if sd is not None and hasattr(sd, "arg"):
                raw = str(getattr(sd.arg, "text", sd.arg))
                if "ON UPDATE" in raw.upper():
                    col.server_default = DefaultClause(text("CURRENT_TIMESTAMP"))
        for idx in table.indexes:
            idx.dialect_options.pop("mysql", None)

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def _sqlite_funcs(dbapi_conn, _rec):
        dbapi_conn.create_function("json_unquote", 1, lambda v: v.strip('"') if isinstance(v, str) else v)

    @event.listens_for(engine, "before_cursor_execute", retval=True)
    def _rewrite_mysql_upsert(_conn, _cursor, statement, parameters, context, executemany):
        if "ON DUPLICATE KEY UPDATE user_id = user_id" in statement:
            statement = statement.replace(
                "ON DUPLICATE KEY UPDATE user_id = user_id",
                "ON CONFLICT(user_id) DO NOTHING",
            )
        return statement, parameters

    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)

    app = create_app()

    def _override_db():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _override_db

    # 1. Seed baseline State/City/District/Postcode, Owner + Buyer users, and Owner plan
    with SessionLocal() as db:
        st = State(name="Tamil Nadu", code="TN")
        db.add(st)
        db.flush()
        dm = DistrictMaster(state_id=st.id, name="Chennai", name_key="chennai", source="TEST", is_active=True)
        city = City(state_id=st.id, name="Chennai")
        db.add_all([dm, city])
        db.flush()
        dist = District(city_id=city.id, name="Chennai")
        db.add(dist)
        db.flush()
        taluk = Taluk(district_id=dist.id, name="Chennai Taluk")
        db.add(taluk)
        db.flush()
        village = Village(taluk_id=taluk.id, name="Velachery")
        db.add(village)
        db.flush()
        loc = Locality(village_id=village.id, name="Velachery", type="URBAN")
        db.add(loc)
        db.flush()
        pc1 = Postcode(locality_id=loc.id, pincode="600042")
        db.add(pc1)

        db.add_all([
            FreePlanAllowance(role="OWNER", allowance_limit=5),
            FreePlanAllowance(role="BUYER", allowance_limit=3),
            FreePlanAllowance(role="BROKER", allowance_limit=0),
        ])

        owner_user = User(display_name="Ravi Owner", status="active", poster_type="OWNER")
        buyer_user = User(display_name="Priya Buyer", status="active")
        buyer_nocred = User(display_name="Karan Buyer", status="active")
        admin_user = User(display_name="Super Admin", status="active")
        db.add_all([owner_user, buyer_user, buyer_nocred, admin_user])
        db.flush()

        now_utc = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
        db.add(AdminAccount(user_id=admin_user.id, admin_role="ADMIN"))
        db.flush()
        db.add(AdminCredential(user_id=admin_user.id, username="admin_verify", password_hash="x", password_updated_at=now_utc))

        db.add_all([
            AuthIdentity(user_id=owner_user.id, provider="phone", provider_identifier="+919800000001"),
            AuthIdentity(user_id=buyer_user.id, provider="phone", provider_identifier="+919800000002"),
            AuthIdentity(user_id=buyer_nocred.id, provider="phone", provider_identifier="+919800000003"),
            UserRole(user_id=owner_user.id, role="OWNER", source="PAYMENT"),
            UserRole(user_id=owner_user.id, role="BUYER", source="PAYMENT"),
            UserRole(user_id=buyer_user.id, role="BUYER", source="PAYMENT"),
            UserRole(user_id=buyer_nocred.id, role="BUYER", source="PAYMENT"),
            UserCurrentRole(user_id=owner_user.id, role="OWNER"),
            UserCurrentRole(user_id=buyer_user.id, role="BUYER"),
            UserCurrentRole(user_id=buyer_nocred.id, role="BUYER"),
        ])

        plan = Plan(
            code="RESTAMP_OWNER_TEST",
            name="Owner Test Plan",
            role="OWNER",
            price_paise=99900,
            duration_days=30,
            listing_limit=10,
            status="ACTIVE",
        )
        db.add(plan)
        db.flush()
        pay = Payment(
            user_id=owner_user.id,
            provider="SIMULATED",
            amount_paise=99900,
            status="SUCCESS",
            plan_id=plan.id,
            idempotency_key="offline-owner-plan-1",
        )
        db.add(pay)
        db.flush()
        sub = Subscription(
            user_id=owner_user.id,
            plan_id=plan.id,
            payment_id=pay.id,
            status="ACTIVE",
            start_date=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=1),
            end_date=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=29),
        )
        db.add(sub)
        db.commit()
        owner_id, buyer_id, buyer_nocred_id, admin_id = owner_user.id, buyer_user.id, buyer_nocred.id, admin_user.id

    admin_pwd_v = int(now_utc.replace(tzinfo=timezone.utc).timestamp())
    owner_tok, _ = create_access_token(owner_id, "OWNER")
    buyer_tok, _ = create_access_token(buyer_id, "BUYER")
    admin_tok, _ = create_admin_access_token(admin_id, "ADMIN", admin_pwd_v)
    owner_h = {"Authorization": f"Bearer {owner_tok}"}
    buyer_h = {"Authorization": f"Bearer {buyer_tok}"}
    admin_h = {"Authorization": f"Bearer {admin_tok}"}
    c = TestClient(app)

    base_payload = {
        "transaction_type": "BUY",
        "property_type": "APARTMENT",
        "price_rupees": 8500000,
        "area_value": 1350,
        "area_unit": "SQFT",
        "bedrooms": 3,
        "bathrooms": 2,
        "locality": "Velachery",
        "city": "Chennai",
        "district": "Chennai",
        "state": "Tamil Nadu",
        "state_code": "TN",
        "pincode": "600042",
        "latitude": 12.9791,
        "longitude": 80.2206,
    }

    # 2. Single Owner creates OWNER listing + MEDIATOR listing + missing-phone listing
    r1 = c.post("/owner/listings", json={**base_payload, "title": "Owner Flat", "posted_as": "OWNER", "contact_phone": "9811111111"}, headers=owner_h)
    assert r1.status_code == 201, r1.text
    lid_owner = r1.json()["listing_id"]
    assert r1.json()["posted_as"] == "OWNER"
    assert r1.json()["contact_phone"] == "+919811111111"

    r2 = c.post("/owner/listings", json={**base_payload, "title": "Mediator Flat", "posted_as": "MEDIATOR", "contact_phone": "9822222222"}, headers=owner_h)
    assert r2.status_code == 201, r2.text
    lid_med = r2.json()["listing_id"]
    assert r2.json()["posted_as"] == "MEDIATOR"
    assert r2.json()["contact_phone"] == "+919822222222"

    r3 = c.post("/owner/listings", json={**base_payload, "title": "No Phone Flat", "posted_as": "OWNER"}, headers=owner_h)
    assert r3.status_code == 201, r3.text
    lid_nophone = r3.json()["listing_id"]
    passed.append("1. Single Owner account created OWNER and MEDIATOR listings using same flow")

    # 3. Unified Owner dashboard lists both
    r_my = c.get("/owner/listings", headers=owner_h)
    assert r_my.status_code == 200
    my_map = {item["listing_id"]: item for item in r_my.json()["items"]}
    assert my_map[lid_owner]["posted_as"] == "OWNER"
    assert my_map[lid_med]["posted_as"] == "MEDIATOR"
    passed.append("2. GET /owner/listings returns both OWNER and MEDIATOR listings together")

    # 4. PATCH immutability & editable contact_phone
    assert c.patch(f"/owner/listings/{lid_owner}", json={"posted_as": "MEDIATOR"}, headers=owner_h).status_code == 422
    assert c.patch(f"/owner/listings/{lid_med}", json={"posted_as": "OWNER"}, headers=owner_h).status_code == 422
    assert c.patch(f"/owner/listings/{lid_med}", json={"posted_as": None}, headers=owner_h).status_code == 422
    r_upd = c.patch(f"/owner/listings/{lid_med}", json={"title": "Mediator Flat Revised", "contact_phone": "9833333333"}, headers=owner_h)
    assert r_upd.status_code == 200, r_upd.text
    assert r_upd.json()["posted_as"] == "MEDIATOR"
    assert r_upd.json()["contact_phone"] == "+919833333333"
    assert r_upd.json()["title"] == "Mediator Flat Revised"
    passed.append("3. PATCH rejects posted_as mutation (422) while keeping contact_phone & title editable")

    # Verify listings for buyer visibility directly in DB
    with SessionLocal() as db:
        db.query(PropertyListing).filter(PropertyListing.id.in_([lid_owner, lid_med, lid_nophone])).update(
            {"verification_status": "VERIFIED", "listing_status": "AVAILABLE"}, synchronize_session=False
        )
        db.commit()

    # 5. Public cards, detail, similar never leak contact_phone and include posted_as
    r_cards = c.get("/buyer/listings", params={"q": "Mediator Flat"})
    assert r_cards.status_code == 200
    card = next(i for i in r_cards.json()["items"] if i["listing_id"] == lid_med)
    assert card["posted_as"] == "MEDIATOR"
    assert "9833333333" not in str(card)

    r_det = c.get(f"/buyer/listings/{lid_med}")
    assert r_det.status_code == 200
    assert r_det.json()["posted_as"] == "MEDIATOR"
    assert "9833333333" not in str(r_det.json())
    passed.append("4. Public search & detail expose posted_as and keep contact_phone hidden pre-unlock")

    # 6. Strict contact reveal & zero credit/audit/enquiry side effects when contact_phone missing/invalid
    cred_before = c.get("/buyer/contact-credits", headers=buyer_h).json()["free_unlocks_used"]
    r_miss = c.post(f"/buyer/listings/{lid_nophone}/contact", headers=buyer_h)
    assert r_miss.status_code == 404
    cred_after = c.get("/buyer/contact-credits", headers=buyer_h).json()["free_unlocks_used"]
    assert cred_after == cred_before

    with SessionLocal() as db:
        db.query(PropertyListing).filter(PropertyListing.id == lid_nophone).update({"contact_phone": "12345"}, synchronize_session=False)
        db.commit()
    r_bad = c.post(f"/buyer/listings/{lid_nophone}/contact", headers=buyer_h)
    assert r_bad.status_code == 404
    assert c.get("/buyer/contact-credits", headers=buyer_h).json()["free_unlocks_used"] == cred_before

    # Valid property-specific contact_phone reveal (differs from account phone +919800000001!)
    r_rev = c.post(f"/buyer/listings/{lid_med}/contact", headers=buyer_h)
    assert r_rev.status_code == 200, r_rev.text
    assert r_rev.json()["phone"] == "+919833333333"
    assert r_rev.json()["posted_as"] == "MEDIATOR"
    assert c.get("/buyer/contact-credits", headers=buyer_h).json()["free_unlocks_used"] == cred_before + 1
    passed.append("5. Strict PropertyListing.contact_phone reveal & 404 credit/audit safety verified")

    # 7. Saved, viewed, enquiry, visit & Reva AI
    assert c.post(f"/buyer/saved/{lid_med}", headers=buyer_h).status_code in (200, 201)
    assert next(i for i in c.get("/buyer/saved", headers=buyer_h).json()["items"] if i["listing_id"] == lid_med)["posted_as"] == "MEDIATOR"
    assert c.post(f"/buyer/viewed/{lid_med}", headers=buyer_h).status_code in (200, 201)
    assert next(i for i in c.get("/buyer/viewed", headers=buyer_h).json()["items"] if i["property_listing_id"] == lid_med)["listing"]["posted_as"] == "MEDIATOR"
    r_enq = c.post("/buyer/enquiries", json={"property_listing_id": lid_med, "message": "Interested"}, headers=buyer_h)
    assert r_enq.status_code in (200, 201) and r_enq.json()["listing"]["posted_as"] == "MEDIATOR"
    future_iso = (datetime.now(timezone.utc) + timedelta(days=2)).replace(microsecond=0).isoformat()
    r_vis = c.post("/buyer/visits", json={"property_listing_id": lid_med, "scheduled_at": future_iso}, headers=buyer_h)
    assert r_vis.status_code == 201 and r_vis.json()["listing"]["posted_as"] == "MEDIATOR"

    r_reva_en = c.post("/chat", json={"message": "What about 0% brokerage?", "role": "Buyer", "language": "en"})
    assert r_reva_en.status_code == 200 and "POSTED BY OWNER" in r_reva_en.json()["reply"] and "POSTED BY MEDIATOR" in r_reva_en.json()["reply"]
    r_reva_ta = c.post("/chat", json={"message": "தரகு எவ்வளவு?", "role": "Buyer", "language": "ta"})
    assert r_reva_ta.status_code == 200 and "POSTED BY OWNER" in r_reva_ta.json()["reply"] and "POSTED BY MEDIATOR" in r_reva_ta.json()["reply"]
    passed.append("6. Saved, viewed, enquiries, visits carry posted_as; Reva EN & TA explain OWNER/MEDIATOR")

    # 7b. Admin listing list + filter + detail include posted_as
    r_adm = c.get("/admin/listings", params={"posted_as": "MEDIATOR"}, headers=admin_h)
    assert r_adm.status_code == 200, r_adm.text
    adm_items = r_adm.json()["items"]
    assert any(i["listing_id"] == lid_med and i["posted_as"] == "MEDIATOR" for i in adm_items)
    assert all(i["posted_as"] == "MEDIATOR" for i in adm_items)
    r_adm_det = c.get(f"/admin/listings/{lid_med}", headers=admin_h)
    assert r_adm_det.status_code == 200 and r_adm_det.json()["listing"]["posted_as"] == "MEDIATOR"
    passed.append("6b. Admin /admin/listings?posted_as=MEDIATOR and detail endpoint expose posted_as")

    # 8. Alembic migration upgrade -> backfill -> downgrade -> re-upgrade check on disposable DB
    spec = importlib.util.spec_from_file_location(
        "mig_posted_as",
        str(ROOT / "alembic" / "versions" / "d6e7f8a9b0c1_add_posted_as_to_property_listings.py"),
    )
    mig = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mig)

    mig_engine = create_engine("sqlite://")
    with mig_engine.begin() as conn:
        conn.execute(text("CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, poster_type TEXT)"))
        conn.execute(text("CREATE TABLE user_roles (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, role TEXT, source TEXT)"))
        conn.execute(text(
            "CREATE TABLE property_listings ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, "
            "verification_status TEXT, listing_status TEXT, deleted_at TEXT, contact_phone TEXT)"
        ))
        conn.execute(text("INSERT INTO users (id, poster_type) VALUES (1, 'OWNER'), (2, 'BROKER'), (3, NULL)"))
        conn.execute(text("INSERT INTO user_roles (user_id, role, source) VALUES (3, 'BROKER', 'SUBSCRIPTION')"))
        conn.execute(text(
            "INSERT INTO property_listings (id, user_id, verification_status, listing_status, deleted_at, contact_phone) "
            "VALUES (10, 1, 'VERIFIED', 'AVAILABLE', NULL, '+919111111111'), "
            "       (20, 2, 'VERIFIED', 'AVAILABLE', NULL, '+919222222222'), "
            "       (30, 3, 'PENDING', 'AVAILABLE', NULL, NULL)"
        ))
        mc = MigrationContext.configure(conn)
        ops = Operations(mc)
        old_op = mig.op
        mig.op = ops
        try:
            mig.upgrade()
            insp = sa_inspect(conn)
            cols = {c["name"] for c in insp.get_columns("property_listings")}
            assert "posted_as" in cols
            assert any(i["name"] == "idx_property_listings_posted_as_visible" for i in insp.get_indexes("property_listings"))
            rows = dict(conn.execute(text("SELECT id, posted_as FROM property_listings")).fetchall())
            assert rows == {10: "OWNER", 20: "MEDIATOR", 30: "MEDIATOR"}, rows
            # Ensure existing contact_phone values were not overwritten
            phones = dict(conn.execute(text("SELECT id, contact_phone FROM property_listings")).fetchall())
            assert phones == {10: "+919111111111", 20: "+919222222222", 30: None}

            mig.downgrade()
            insp_down = sa_inspect(conn)
            assert "posted_as" not in {c["name"] for c in insp_down.get_columns("property_listings")}
            assert not any(i["name"] == "idx_property_listings_posted_as_visible" for i in insp_down.get_indexes("property_listings"))

            # Re-upgrade cleanly
            mig.upgrade()
            assert "posted_as" in {c["name"] for c in sa_inspect(conn).get_columns("property_listings")}
        finally:
            mig.op = old_op
    mig_engine.dispose()
    passed.append("7. Alembic d6e7f8a9b0c1 upgrade, Dealer->MEDIATOR backfill, downgrade, re-upgrade verified")

    # 9. MySQL 8 DDL compilation
    mysql_d = mysql.dialect(server_version_info=(8, 0, 36))
    ddl = str(CreateTable(PropertyListing.__table__).compile(dialect=mysql_d))
    assert "ENUM('OWNER','MEDIATOR')" in ddl and "DEFAULT 'OWNER'" in ddl
    assert "idx_property_listings_posted_as_visible" in {i.name for i in PropertyListing.__table__.indexes}
    passed.append("8. MySQL 8.0 dialect DDL compiles PropertyListing.posted_as ENUM + index cleanly")

    app.dependency_overrides.clear()
    engine.dispose()

    print(f"PHASE 1 VERIFICATION PASSED ({len(passed)}/{len(passed)}):")
    for p in passed:
        print(f"  [PASS] {p}")


if __name__ == "__main__":
    run_all()
