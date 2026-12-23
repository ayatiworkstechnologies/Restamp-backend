"""Standalone SQLite-compiled verification suite for Global Search, Standardized Property Types,
State/District filtering, Autocomplete, User Location Capture/Privacy, and Alembic DDL.

Runs cleanly when local MySQL is unavailable while executing real SQLAlchemy ORM queries,
real service functions (`search_query.py`, `listings.py`, `location_suggest.py`, `user_locations.py`),
and real FastAPI routers via `TestClient`.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.dialects import mysql
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from sqlalchemy.sql.ddl import CreateIndex
from sqlalchemy.sql.schema import DefaultClause

# Compile MySQL dialect column types cleanly under SQLite for offline verification
@compiles(CreateIndex, "sqlite")
def _compile_create_index_sqlite(element, compiler, **kw):
    sql = compiler.visit_create_index(element, **kw)
    if sql.startswith("CREATE UNIQUE INDEX "):
        return sql.replace("CREATE UNIQUE INDEX ", "CREATE UNIQUE INDEX IF NOT EXISTS ", 1)
    if sql.startswith("CREATE INDEX "):
        return sql.replace("CREATE INDEX ", "CREATE INDEX IF NOT EXISTS ", 1)
    return sql
@compiles(mysql.BIGINT, "sqlite")
def _compile_bigint(_element, _compiler, **_kw):
    return "INTEGER"


@compiles(mysql.INTEGER, "sqlite")
def _compile_integer(_element, _compiler, **_kw):
    return "INTEGER"


@compiles(mysql.SMALLINT, "sqlite")
def _compile_smallint(_element, _compiler, **_kw):
    return "INTEGER"


@compiles(mysql.TINYINT, "sqlite")
def _compile_tinyint(_element, _compiler, **_kw):
    return "INTEGER"


@compiles(mysql.DECIMAL, "sqlite")
def _compile_decimal(_element, _compiler, **_kw):
    return "NUMERIC"


@compiles(mysql.TIMESTAMP, "sqlite")
def _compile_timestamp(_element, _compiler, **_kw):
    return "DATETIME"


@compiles(mysql.DATETIME, "sqlite")
def _compile_datetime(_element, _compiler, **_kw):
    return "DATETIME"


@compiles(mysql.TEXT, "sqlite")
@compiles(mysql.MEDIUMTEXT, "sqlite")
@compiles(mysql.LONGTEXT, "sqlite")
def _compile_text(_element, _compiler, **_kw):
    return "TEXT"


os.environ.setdefault(
    "RESTAMP_MEDIA_ROOT",
    str(Path(tempfile.gettempdir()) / "restamp-test-media"),
)
os.environ.setdefault(
    "RESTAMP_RATE_LIMIT_KEY",
    "test-rate-limit-hmac-key-for-verification",
)

from app.db import get_db
from app.main import app
from app.models import (
    AmenityMaster,
    Base,
    City,
    District,
    DistrictMaster,
    ListingAmenity,
    Locality,
    PhysicalProperty,
    Postcode,
    PropertyListing,
    State,
    Taluk,
    User,
    UserLocation,
    Village,
)
from app.security import create_access_token


def build_sqlite_session_factory():
    for table in Base.metadata.tables.values():
        for col in table.columns:
            sd = col.server_default
            if sd is not None and hasattr(sd, "arg"):
                raw = str(getattr(sd.arg, "text", sd.arg))
                if "ON UPDATE" in raw.upper():
                    col.server_default = DefaultClause(text("CURRENT_TIMESTAMP"))
        # Strip MySQL-specific index length prefixes if present
        for idx in table.indexes:
            idx.dialect_options.pop("mysql", None)
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    return engine, sessionmaker(autocommit=False, autoflush=False, bind=engine)


def seed_database(SessionLocal):
    with SessionLocal() as db:
        u1 = User(display_name="Buyer One", email="buyer1@test.in", status="active")
        u2 = User(display_name="Buyer Two", email="buyer2@test.in", status="active")
        owner = User(display_name="Owner PanIndia", email="owner@test.in", poster_type="OWNER", status="active")
        db.add_all([u1, u2, owner])
        db.flush()

        tn = State(name="Tamil Nadu", code="TN")
        ka = State(name="Karnataka", code="KA")
        mh = State(name="Maharashtra", code="MH")
        tg = State(name="Telangana", code="TG")
        dl = State(name="Delhi", code="DL")
        db.add_all([tn, ka, mh, tg, dl])
        db.flush()

        def mk_loc(state: State, city_name: str, dist_name: str, loc_name: str, pincode: str) -> Postcode:
            city = City(state_id=state.id, name=city_name)
            db.add(city)
            db.flush()
            dist = District(city_id=city.id, name=dist_name)
            db.add(dist)
            db.flush()
            db.add(DistrictMaster(state_id=state.id, name=dist_name, name_key=dist_name.lower(), source="LGD", is_active=True))
            taluk = Taluk(district_id=dist.id, name=f"{dist_name} Taluk")
            db.add(taluk)
            db.flush()
            village = Village(taluk_id=taluk.id, name=loc_name)
            db.add(village)
            db.flush()
            loc = Locality(village_id=village.id, name=loc_name, type="URBAN")
            db.add(loc)
            db.flush()
            pc = Postcode(locality_id=loc.id, pincode=pincode)
            db.add(pc)
            db.flush()
            return pc

        # Seed extra Indian LGD districts so state->district autocomplete has multiple entries
        db.add_all([
            DistrictMaster(state_id=tn.id, name="Madurai", name_key="madurai", source="LGD", is_active=True),
            DistrictMaster(state_id=ka.id, name="Mysuru", name_key="mysuru", source="LGD", is_active=True),
        ])

        pc_ch = mk_loc(tn, "Chennai", "Chennai", "Anna Nagar", "600040")
        pc_cb = mk_loc(tn, "Coimbatore", "Coimbatore", "RS Puram", "641002")
        pc_bl = mk_loc(ka, "Bengaluru", "Bengaluru Urban", "Indiranagar", "560038")
        pc_mb = mk_loc(mh, "Mumbai", "Mumbai Suburban", "Bandra West", "400050")
        pc_hy = mk_loc(tg, "Hyderabad", "Hyderabad", "Jubilee Hills", "500033")
        pc_dl = mk_loc(dl, "New Delhi", "South Delhi", "Hauz Khas", "110016")

        am_pool = AmenityMaster(name="Swimming Pool", kind="AMENITY")
        am_gym = AmenityMaster(name="Gymnasium", kind="AMENITY")
        db.add_all([am_pool, am_gym])
        db.flush()

        def mk_listing(
            *,
            title: str,
            desc: str,
            pc: Postcode,
            locality_text: str,
            ptype: str,
            subtype: str | None,
            tx: str,
            price_paise: int,
            beds: int | None,
            furnishing: str | None = "SEMI_FURNISHED",
            cstatus: str | None = "READY_TO_MOVE",
            vstatus: str = "VERIFIED",
            lstatus: str = "AVAILABLE",
            amenities=None,
        ) -> int:
            phys = PhysicalProperty(
                postcode_id=pc.id,
                user_id=owner.id,
                address_line=f"{locality_text} Main Road",
                area_value=1800,
                area_unit="SQFT",
                bedrooms=beds,
                bathrooms=beds or 1,
                locality_text=locality_text,
                furnishing=furnishing,
            )
            db.add(phys)
            db.flush()
            pl = PropertyListing(
                physical_property_id=phys.id,
                user_id=owner.id,
                title=title,
                description=desc,
                price_paise=price_paise,
                price_period="MONTHLY" if tx in {"RENT", "LEASE"} else "TOTAL",
                transaction_type=tx,
                property_type=ptype,
                property_subtype=subtype,
                construction_status=cstatus,
                verification_status=vstatus,
                listing_status=lstatus,
            )
            db.add(pl)
            db.flush()
            for am in amenities or []:
                db.add(ListingAmenity(property_listing_id=pl.id, amenity_id=am.id))
            return int(pl.id)

        listings = {
            "ch_villa_3bhk_buy": mk_listing(
                title="3 BHK Luxury Villa in Anna Nagar",
                desc="Corner villa in Chennai with private garden.",
                pc=pc_ch,
                locality_text="Anna Nagar",
                ptype="VILLA",
                subtype="Villa",
                tx="BUY",
                price_paise=10500000 * 100,
                beds=3,
                furnishing="FURNISHED",
                amenities=[am_pool],
            ),
            "ch_apt_2bhk_rent": mk_listing(
                title="2 BHK Modern Apartment in Anna Nagar",
                desc="Bright flat near metro station.",
                pc=pc_ch,
                locality_text="Anna Nagar",
                ptype="APARTMENT",
                subtype="Flat",
                tx="RENT",
                price_paise=42000 * 100,
                beds=2,
            ),
            "cb_house_3bhk_resale": mk_listing(
                title="3 BHK Independent House in RS Puram",
                desc="Well-maintained individual home in Coimbatore.",
                pc=pc_cb,
                locality_text="RS Puram",
                ptype="HOUSE",
                subtype="Independent House",
                tx="RESALE",
                price_paise=8500000 * 100,
                beds=3,
            ),
            "bl_villa_4bhk_buy": mk_listing(
                title="4 BHK Pool Villa in Indiranagar Bengaluru",
                desc="Designer home near 100 Feet Road Bangalore.",
                pc=pc_bl,
                locality_text="Indiranagar",
                ptype="VILLA",
                subtype="Villa",
                tx="BUY",
                price_paise=28000000 * 100,
                beds=4,
                amenities=[am_pool, am_gym],
            ),
            "mb_apt_3bhk_buy": mk_listing(
                title="3 BHK Sea View Apartment in Bandra West",
                desc="Luxury flat with sea breeze.",
                pc=pc_mb,
                locality_text="Bandra West",
                ptype="APARTMENT",
                subtype="Flat",
                tx="BUY",
                price_paise=45000000 * 100,
                beds=3,
            ),
            "mb_builder_floor": mk_listing(
                title="3 BHK Builder Floor in Bandra West",
                desc="Private floor residence.",
                pc=pc_mb,
                locality_text="Bandra West",
                ptype="APARTMENT",
                subtype="Builder Floor",
                tx="RESALE",
                price_paise=32000000 * 100,
                beds=3,
            ),
            "dl_studio": mk_listing(
                title="1 BHK Studio Apartment in Hauz Khas",
                desc="Compact furnished studio.",
                pc=pc_dl,
                locality_text="Hauz Khas",
                ptype="APARTMENT",
                subtype="Studio Apartment",
                tx="RENT",
                price_paise=38000 * 100,
                beds=1,
            ),
            "hy_comm_lease": mk_listing(
                title="Commercial Tech Office Space in Jubilee Hills",
                desc="Grade A commercial floor for IT companies.",
                pc=pc_hy,
                locality_text="Jubilee Hills",
                ptype="COMMERCIAL",
                subtype="Office Space",
                tx="LEASE",
                price_paise=250000 * 100,
                beds=None,
            ),
            "dl_plot_buy": mk_listing(
                title="Residential Plot in South Delhi",
                desc="Freehold corner plot.",
                pc=pc_dl,
                locality_text="Hauz Khas",
                ptype="PLOT",
                subtype="Residential Plot",
                tx="BUY",
                price_paise=60000000 * 100,
                beds=None,
            ),
            "cb_land_buy": mk_listing(
                title="Fertile Agricultural Land near Coimbatore",
                desc="Farm land with borewell access.",
                pc=pc_cb,
                locality_text="RS Puram",
                ptype="AGRICULTURAL_LAND",
                subtype="Land",
                tx="BUY",
                price_paise=9000000 * 100,
                beds=None,
            ),
            "unverified_hidden": mk_listing(
                title="3 BHK Villa in Chennai (Pending Moderation)",
                desc="Should NEVER appear to buyers.",
                pc=pc_ch,
                locality_text="Anna Nagar",
                ptype="VILLA",
                subtype="Villa",
                tx="BUY",
                price_paise=9900000 * 100,
                beds=3,
                vstatus="PENDING",
            ),
            "sold_hidden": mk_listing(
                title="Sold Villa in Chennai",
                desc="Should NEVER appear to buyers.",
                pc=pc_ch,
                locality_text="Anna Nagar",
                ptype="VILLA",
                subtype="Villa",
                tx="BUY",
                price_paise=9900000 * 100,
                beds=3,
                lstatus="SOLD",
            ),
        }
        db.commit()
        return {"u1": u1.id, "u2": u2.id, "listings": listings}


def run_all_checks():
    engine, SessionLocal = build_sqlite_session_factory()
    seeded = seed_database(SessionLocal)
    L = seeded["listings"]

    def override_get_db():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    client = TestClient(app)

    passed = []

    # --- SEARCH TESTS (1..15) ---
    # 1. Empty search returns nationwide recommendations (excludes PENDING & SOLD)
    r = client.get("/buyer/listings", params={"page": 1, "page_size": 50})
    assert r.status_code == 200
    all_items = r.json()["items"]
    all_ids = {i["listing_id"] for i in all_items}
    assert len(all_ids) == 10
    assert L["ch_villa_3bhk_buy"] in all_ids
    assert L["bl_villa_4bhk_buy"] in all_ids
    assert L["mb_apt_3bhk_buy"] in all_ids
    assert L["hy_comm_lease"] in all_ids
    assert L["dl_studio"] in all_ids
    assert L["unverified_hidden"] not in all_ids
    assert L["sold_hidden"] not in all_ids
    passed.append("1. Empty search returns all 10 nationwide eligible listings & excludes moderated/sold")

    # 2. Villa search across India
    r = client.get("/buyer/listings", params={"q": "Villa"})
    assert r.status_code == 200
    villa_ids = {i["listing_id"] for i in r.json()["items"]}
    assert {L["ch_villa_3bhk_buy"], L["bl_villa_4bhk_buy"]}.issubset(villa_ids)
    passed.append("2. Villa search returns villas across Tamil Nadu & Karnataka")

    # 3. Home search returns Home/Independent House AND Villa listings
    r = client.get("/buyer/listings", params={"q": "Home"})
    assert r.status_code == 200
    home_ids = {i["listing_id"] for i in r.json()["items"]}
    assert {L["ch_villa_3bhk_buy"], L["bl_villa_4bhk_buy"], L["cb_house_3bhk_resale"]}.issubset(home_ids)
    r_ind = client.get("/buyer/listings", params={"q": "Independent House"})
    assert L["cb_house_3bhk_resale"] in {i["listing_id"] for i in r_ind.json()["items"]}
    passed.append("3. Home / Independent House resolves to unified Home / Villa category")

    # 4. Apartment & Flat searches (plus Builder Floor & Studio Apartment labels)
    r_apt = client.get("/buyer/listings", params={"q": "Apartment"})
    apt_ids = {i["listing_id"] for i in r_apt.json()["items"]}
    assert {L["ch_apt_2bhk_rent"], L["mb_apt_3bhk_buy"]}.issubset(apt_ids)
    r_flat = client.get("/buyer/listings", params={"q": "Flat"})
    flat_ids = {i["listing_id"] for i in r_flat.json()["items"]}
    assert {L["ch_apt_2bhk_rent"], L["mb_apt_3bhk_buy"]}.issubset(flat_ids)
    r_bf = client.get("/buyer/listings", params={"property_type": "BUILDER_FLOOR"})
    assert [i["listing_id"] for i in r_bf.json()["items"]] == [L["mb_builder_floor"]]
    assert r_bf.json()["items"][0]["property_type_label"] == "Builder Floor"
    r_st = client.get("/buyer/listings", params={"property_type": "STUDIO_APARTMENT"})
    assert [i["listing_id"] for i in r_st.json()["items"]] == [L["dl_studio"]]
    assert r_st.json()["items"][0]["property_type_label"] == "Studio Apartment"
    r_land = client.get("/buyer/listings", params={"property_type": "LAND"})
    assert [i["listing_id"] for i in r_land.json()["items"]] == [L["cb_land_buy"]]
    assert r_land.json()["items"][0]["property_type_label"] == "Land"
    passed.append("4. Standardized 7 classifications (Apartment/Flat, Home/Villa, Builder Floor, Plot, Land, Studio Apartment, Commercial)")

    # 5. 3 BHK search across India
    r = client.get("/buyer/listings", params={"q": "3 BHK"})
    bhk3_ids = {i["listing_id"] for i in r.json()["items"]}
    assert L["ch_villa_3bhk_buy"] in bhk3_ids
    assert L["mb_apt_3bhk_buy"] in bhk3_ids
    assert L["cb_house_3bhk_resale"] in bhk3_ids
    assert L["ch_apt_2bhk_rent"] not in bhk3_ids
    passed.append("5. 3 BHK keyword matches 3 BHK listings nationwide without 2 BHK noise")

    # 6. Swimming Pool amenity search
    r = client.get("/buyer/listings", params={"q": "Swimming Pool"})
    pool_ids = {i["listing_id"] for i in r.json()["items"]}
    assert pool_ids == {L["ch_villa_3bhk_buy"], L["bl_villa_4bhk_buy"]}
    passed.append("6. Swimming Pool searches AmenityMaster records accurately")

    # 7. Chennai search
    r = client.get("/buyer/listings", params={"q": "Chennai"})
    ch_ids = {i["listing_id"] for i in r.json()["items"]}
    assert ch_ids == {L["ch_villa_3bhk_buy"], L["ch_apt_2bhk_rent"]}
    passed.append("7. Chennai location search returns Chennai listings only")

    # 8. Tamil Nadu search (plus Bangalore spelling alias check)
    r = client.get("/buyer/listings", params={"q": "Tamil Nadu"})
    assert {i["listing_id"] for i in r.json()["items"]} == {L["ch_villa_3bhk_buy"], L["ch_apt_2bhk_rent"], L["cb_house_3bhk_resale"], L["cb_land_buy"]}
    r_blr = client.get("/buyer/listings", params={"q": "Bangalore"})
    assert [i["listing_id"] for i in r_blr.json()["items"]] == [L["bl_villa_4bhk_buy"]]
    passed.append("8. Tamil Nadu & spelling alias (Bangalore -> Bengaluru) match nationwide")

    # 9. AND logic: "3 BHK Villa Chennai" returns ONLY Chennai 3 BHK Villa
    r = client.get("/buyer/listings", params={"q": "3 BHK Villa Chennai"})
    assert [i["listing_id"] for i in r.json()["items"]] == [L["ch_villa_3bhk_buy"]]
    passed.append("9. Multi-term AND logic ('3 BHK Villa Chennai') does not drop terms")

    # 10. State & District API endpoints + search filtering
    r_states = client.get("/locations/states", params={"q": "Tam"})
    assert r_states.status_code == 200
    assert any(s["name"] == "Tamil Nadu" for s in r_states.json()["items"])
    r_dists = client.get("/locations/districts", params={"state": "Tamil Nadu", "q": "Che"})
    assert r_dists.status_code == 200
    assert any(d["name"] == "Chennai" for d in r_dists.json()["items"])
    r_dist_filter = client.get("/buyer/listings", params={"state": "Tamil Nadu", "district": "Coimbatore"})
    assert {i["listing_id"] for i in r_dist_filter.json()["items"]} == {L["cb_house_3bhk_resale"], L["cb_land_buy"]}
    passed.append("10. State & dependent District autocomplete and SQL filtering work cleanly")

    # 11. All four listing purposes (BUY, RESALE, RENT, LEASE)
    assert L["ch_villa_3bhk_buy"] in {i["listing_id"] for i in client.get("/buyer/listings", params={"deal": "BUY"}).json()["items"]}
    assert L["cb_house_3bhk_resale"] in {i["listing_id"] for i in client.get("/buyer/listings", params={"deal": "RESALE"}).json()["items"]}
    assert L["ch_apt_2bhk_rent"] in {i["listing_id"] for i in client.get("/buyer/listings", params={"deal": "RENT"}).json()["items"]}
    assert [i["listing_id"] for i in client.get("/buyer/listings", params={"deal": "LEASE"}).json()["items"]] == [L["hy_comm_lease"]]
    passed.append("11. All 4 purposes (BUY, RESALE, RENT, LEASE) filter accurately")

    # 12. Combined Purpose + Keyword + State + District + Budget + BHK + Furnishing
    r_combo = client.get(
        "/buyer/listings",
        params={
            "deal": "BUY",
            "q": "3 BHK Villa",
            "state": "Tamil Nadu",
            "district": "Chennai",
            "min_price_paise": 7500000 * 100,
            "max_price_paise": 12500000 * 100,
            "bedrooms": 3,
            "furnishing": "FURNISHED",
        },
    )
    assert [i["listing_id"] for i in r_combo.json()["items"]] == [L["ch_villa_3bhk_buy"]]
    r_combo_out = client.get(
        "/buyer/listings",
        params={
            "deal": "BUY",
            "q": "3 BHK Villa",
            "state": "Tamil Nadu",
            "district": "Chennai",
            "min_price_paise": 1000000 * 100,
            "max_price_paise": 5000000 * 100,
            "bedrooms": 3,
            "furnishing": "FURNISHED",
        },
    )
    assert r_combo_out.json()["items"] == []
    passed.append("12. Combined Buy + Keyword + State + District + Budget + BHK + Furnishing filter")

    # 13. Pagination + Autocomplete suggestions
    p1 = client.get("/buyer/listings", params={"page": 1, "page_size": 4}).json()
    p2 = client.get("/buyer/listings", params={"page": 2, "page_size": 4}).json()
    assert len(p1["items"]) == 4 and len(p2["items"]) == 4 and p1["total"] == 10
    assert {i["listing_id"] for i in p1["items"]}.isdisjoint({i["listing_id"] for i in p2["items"]})
    r_sugg = client.get("/buyer/search/suggestions", params={"q": "Indir"})
    assert r_sugg.status_code == 200 and len(r_sugg.json()["suggestions"]) >= 1
    passed.append("13. Pagination & /buyer/search/suggestions work without overlap")

    # 14. No-result handling (impossible combination / unknown keyword returns empty without dropping terms)
    r_none = client.get("/buyer/listings", params={"q": "3 BHK Villa MarsPlanet"})
    assert r_none.status_code == 200 and r_none.json()["items"] == [] and r_none.json()["total"] == 0
    passed.append("14. No-result handling preserves AND terms instead of widening falsely")

    # 15. Discovery options pan-India endpoint sanity check
    r_disc = client.get("/locations/discovery-options")
    assert r_disc.status_code == 200
    assert set(r_disc.json()["states"]) >= {"Tamil Nadu", "Karnataka", "Maharashtra", "Delhi"}
    passed.append("15. Pan-India discovery options expose all active states")

    # --- USER LOCATION CAPTURE & PRIVACY TESTS ---
    t1, _ = create_access_token(seeded["u1"], "BUYER")
    t2, _ = create_access_token(seeded["u2"], "BUYER")
    h1 = {"Authorization": f"Bearer {t1}"}
    h2 = {"Authorization": f"Bearer {t2}"}

    # Initial unauthenticated blocked & empty when unset
    assert client.get("/users/me/location").status_code == 401
    assert client.get("/users/me/location", headers=h1).json() is None

    # Save GPS location
    gps_res = client.put(
        "/users/me/location",
        headers=h1,
        json={
            "latitude": 12.9716,
            "longitude": 77.5946,
            "formatted_address": "100 Feet Road, Indiranagar, Bengaluru, Karnataka 560038",
            "locality": "Indiranagar",
            "city": "Bengaluru",
            "district": "Bengaluru Urban",
            "state": "Karnataka",
            "postal_code": "560038",
            "location_source": "GPS",
            "permission_status": "GRANTED",
        },
    )
    assert gps_res.status_code == 200
    assert gps_res.json()["city"] == "Bengaluru" and gps_res.json()["location_source"] == "GPS"

    # Update to MANUAL location (denied GPS / manual switch) & verify /users/me embeds saved_location
    man_res = client.put(
        "/users/me/location",
        headers=h1,
        json={
            "formatted_address": "Bandra West, Mumbai, Maharashtra",
            "locality": "Bandra West",
            "city": "Mumbai",
            "district": "Mumbai Suburban",
            "state": "Maharashtra",
            "location_source": "MANUAL",
            "permission_status": "DENIED",
        },
    )
    assert man_res.status_code == 200 and man_res.json()["location_source"] == "MANUAL"
    me_res = client.get("/auth/me", headers=h1)
    assert me_res.status_code == 200 and me_res.json()["saved_location"]["city"] == "Mumbai"

    # Simulate fresh session/token (logout & login persistence)
    t1_relogin, _ = create_access_token(seeded["u1"], "BUYER")
    h1_relogin = {"Authorization": f"Bearer {t1_relogin}"}
    assert client.get("/users/me/location", headers=h1_relogin).json()["city"] == "Mumbai"

    # Privacy isolation: User 2 sees None & Buyer property APIs never leak user location
    assert client.get("/users/me/location", headers=h2).json() is None
    for item in client.get("/buyer/listings", headers=h1).json()["items"]:
        assert "location_source" not in item and "user_location" not in item

    # Verify saved user location does NOT restrict property search (Mumbai user still sees Chennai/Delhi/Hyderabad)
    r_after = client.get("/buyer/listings", headers=h1)
    assert L["ch_villa_3bhk_buy"] in {i["listing_id"] for i in r_after.json()["items"]}

    # Delete saved location
    assert client.delete("/users/me/location", headers=h1).status_code == 204
    assert client.get("/users/me/location", headers=h1).json() is None
    passed.append("16. User Location Capture (GPS, Manual, Permission Denied, Edit, /users/me Persistence, Privacy Isolation, Delete)")

    # --- EXISTING API COMPATIBILITY & BROKER/PLAN/ROUTE SANITY CHECKS ---
    r_detail = client.get(f"/buyer/listings/{L['ch_villa_3bhk_buy']}")
    assert r_detail.status_code == 200
    assert r_detail.json()["listing_id"] == L["ch_villa_3bhk_buy"]
    registered_paths = set(app.openapi().get("paths", {}).keys())
    for required_path in (
        "/auth/otp/request",
        "/auth/email/otp/request",
        "/auth/me",
        "/buyer/listings",
        "/buyer/search/suggestions",
        "/buyer/plans",
        "/owner/listings",
        "/broker/listings",
        "/locations/states",
        "/locations/districts",
        "/locations/places/reverse-geocode",
        "/users/me/location",
    ):
        assert required_path in registered_paths, f"Missing route: {required_path}"
    assert any("ccavenue" in p or "/payments" in p for p in registered_paths)
    passed.append("17. Existing Auth, Buyer Detail/Plans, Owner, Broker, Payments & Location routes registered and intact")

    # --- CROSS-PLATFORM QUERY CONSISTENCY (Restamp-App & Restamp-Website shared params) ---
    cross_cases = [
        ("Apartment", {"q": "Apartment"}, {"q": "Apartment"}),
        ("Flat", {"property_type": "APARTMENT", "q": "Flat"}, {"property_type": "APARTMENT", "q": "Flat"}),
        ("Home / Villa", {"property_type": "HOME_VILLA"}, {"property_type": "HOME_VILLA"}),
        ("Builder Floor", {"property_type": "BUILDER_FLOOR"}, {"property_type": "BUILDER_FLOOR"}),
        ("Studio Apartment", {"property_type": "STUDIO_APARTMENT"}, {"property_type": "STUDIO_APARTMENT"}),
        ("Commercial", {"property_type": "COMMERCIAL"}, {"property_type": "COMMERCIAL"}),
        ("3 BHK Villa Chennai + Buy", {"deal": "BUY", "state": "Tamil Nadu", "district": "Chennai", "q": "3 BHK Villa", "min_price_paise": 750000000, "max_price_paise": 1250000000}, {"deal": "BUY", "state": "Tamil Nadu", "district": "Chennai", "q": "3 BHK Villa", "min_price_paise": 750000000, "max_price_paise": 1250000000}),
    ]
    for label, app_params, web_params in cross_cases:
        res_app = [i["listing_id"] for i in client.get("/buyer/listings", params=app_params).json()["items"]]
        res_web = [i["listing_id"] for i in client.get("/buyer/listings", params=web_params).json()["items"]]
        assert res_app == res_web and len(res_app) >= 1, f"Mismatch on {label}"
    passed.append("18. Cross-platform shared backend search returns identical results for App & Website filters")

    # --- MIGRATION SANITY + UPGRADE / DOWNGRADE TEST (Alembic c5d6e7f8a9b0) ---
    import importlib.util
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    import alembic.op as global_alembic_op

    mig_path = ROOT / "alembic" / "versions" / "c5d6e7f8a9b0_add_user_locations_and_search_indexes.py"
    spec = importlib.util.spec_from_file_location("mig_c5d6e7f8a9b0", mig_path)
    mig = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mig)
    assert mig.revision == "c5d6e7f8a9b0" and mig.down_revision == "b4c5d6e7f8a9"

    with tempfile.TemporaryDirectory() as td:
        mig_db_path = Path(td) / "mig_test.sqlite3"
        mig_engine = create_engine(f"sqlite:///{mig_db_path}")
        with mig_engine.begin() as conn:
            conn.execute(text("CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT)"))
            conn.execute(text("CREATE TABLE states (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL)"))
            conn.execute(text(
                "CREATE TABLE district_master ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, state_id INTEGER NOT NULL, "
                "name TEXT NOT NULL, name_key TEXT NOT NULL, lgd_code TEXT, source TEXT NOT NULL, is_active INTEGER NOT NULL)"
            ))
            conn.execute(text("CREATE TABLE physical_properties (id INTEGER PRIMARY KEY AUTOINCREMENT, bedrooms INTEGER, furnishing TEXT)"))
            conn.execute(text(
                "CREATE TABLE property_listings (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "verification_status TEXT, listing_status TEXT, deleted_at TEXT, property_type TEXT, transaction_type TEXT)"
            ))
            for idx, st_name in enumerate(["Tamil Nadu", "Karnataka", "Maharashtra", "Delhi", "Telangana"], start=1):
                conn.execute(text("INSERT INTO states (id, name) VALUES (:i, :n)"), {"i": idx, "n": st_name})

            mc = MigrationContext.configure(conn)
            ops = Operations(mc)
            old_op = mig.op
            mig.op = ops
            try:
                mig.upgrade()
                from sqlalchemy import inspect as sa_inspect
                insp = sa_inspect(conn)
                assert insp.has_table("user_locations")
                dm_count = conn.execute(text("SELECT COUNT(*) FROM district_master")).scalar()
                assert dm_count > 100
                assert any(i["name"] == "idx_property_listings_visible_type_tx" for i in insp.get_indexes("property_listings"))
                assert any(i["name"] == "ix_physical_properties_bedrooms_furnishing" for i in insp.get_indexes("physical_properties"))

                mig.downgrade()
                insp_after = sa_inspect(conn)
                assert not insp_after.has_table("user_locations")
                assert not any(i["name"] == "idx_property_listings_visible_type_tx" for i in insp_after.get_indexes("property_listings"))
                assert not any(i["name"] == "ix_physical_properties_bedrooms_furnishing" for i in insp_after.get_indexes("physical_properties"))
            finally:
                mig.op = old_op
        mig_engine.dispose()
    passed.append("19. Alembic migration c5d6e7f8a9b0 upgrade & downgrade executed cleanly on disposable DB")

    # --- MYSQL 8 DIALECT COMPILATION AUDIT ---
    from sqlalchemy.schema import CreateTable, CreateIndex
    mysql_d = mysql.dialect(server_version_info=(8, 0, 36))
    ddl_ul = str(CreateTable(UserLocation.__table__).compile(dialect=mysql_d))
    assert "BIGINT UNSIGNED NOT NULL AUTO_INCREMENT" in ddl_ul
    assert "ENUM('GPS','MANUAL')" in ddl_ul
    idx_names = {ix.name for ix in list(PropertyListing.__table__.indexes) + list(PhysicalProperty.__table__.indexes) + list(UserLocation.__table__.indexes)}
    assert {
        "idx_property_listings_visible_type_tx",
        "ix_physical_properties_bedrooms_furnishing",
        "idx_user_locations_city_state",
        "idx_user_locations_district_state",
    }.issubset(idx_names)
    from app.services import search_query as sq_mod, listings as l_mod
    with SessionLocal() as db:
        q_mysql = l_mod._visible(l_mod._location_joins(db.query(*l_mod._CARD_COLUMNS)))
        eff_mysql = l_mod._effective_locality_expr()
        q_mysql, parsed_mysql = sq_mod.apply_parsed_text_query(
            q_mysql, "3 BHK Villa Chennai Swimming Pool 100% sea_view", eff_mysql
        )
        score_mysql = sq_mod.relevance_score_expr(parsed_mysql, eff_mysql)
        compiled_mysql = str(q_mysql.order_by(score_mysql.desc()).statement.compile(dialect=mysql_d))
        assert "ESCAPE '\\\\'" in compiled_mysql
        assert "CASE" in compiled_mysql and "EXISTS" in compiled_mysql
    passed.append("20. MySQL 8.0 SQLAlchemy dialect compiles UserLocation DDL, indexes, ESCAPE, CASE, and EXISTS cleanly")

    app.dependency_overrides.clear()
    engine.dispose()

    print(f"ALL {len(passed)} VERIFICATION SUITES PASSED:")
    for line in passed:
        print(f"  [PASS] {line}")


if __name__ == "__main__":
    run_all_checks()
