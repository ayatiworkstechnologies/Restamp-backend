"""Comprehensive integration tests for Global Search, Standardized Property Types,
State/District filtering, Autocomplete, and User Location Capture.

Requires a disposable local MySQL database via `RESTAMP_DATABASE_URL` when run
under pytest (`tests/conftest.py`). For SQLite-compiled verification without
MySQL, see `scripts/verify_global_search_and_location.py`.
"""
from __future__ import annotations

from sqlalchemy.orm import Session

from app.models import (
    AmenityMaster,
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
    Village,
)
from tests.conftest import register_phone


def _seed_nationwide_fixtures(c, db: Session) -> dict[str, int]:
    def ensure_state(name: str, code: str) -> State:
        st = db.query(State).filter(State.name == name).first()
        if st is None:
            st = State(name=name, code=code)
            db.add(st)
            db.flush()
        return st

    def ensure_postcode(state: State, city_name: str, dist_name: str, loc_name: str, pincode: str) -> Postcode:
        city = db.query(City).filter(City.state_id == state.id, City.name == city_name).first()
        if city is None:
            city = City(state_id=state.id, name=city_name)
            db.add(city)
            db.flush()
        dist = db.query(District).filter(District.city_id == city.id, District.name == dist_name).first()
        if dist is None:
            dist = District(city_id=city.id, name=dist_name)
            db.add(dist)
            db.flush()
        dm = (
            db.query(DistrictMaster)
            .filter(DistrictMaster.state_id == state.id, DistrictMaster.name == dist_name)
            .first()
        )
        if dm is None:
            db.add(
                DistrictMaster(
                    state_id=state.id,
                    name=dist_name,
                    name_key=dist_name.lower(),
                    source="TEST",
                    is_active=True,
                )
            )
        taluk = db.query(Taluk).filter(Taluk.district_id == dist.id, Taluk.name == f"{dist_name} Taluk").first()
        if taluk is None:
            taluk = Taluk(district_id=dist.id, name=f"{dist_name} Taluk")
            db.add(taluk)
            db.flush()
        village = db.query(Village).filter(Village.taluk_id == taluk.id, Village.name == loc_name).first()
        if village is None:
            village = Village(taluk_id=taluk.id, name=loc_name)
            db.add(village)
            db.flush()
        loc = db.query(Locality).filter(Locality.village_id == village.id, Locality.name == loc_name).first()
        if loc is None:
            loc = Locality(village_id=village.id, name=loc_name, type="URBAN")
            db.add(loc)
            db.flush()
        pc = db.query(Postcode).filter(Postcode.pincode == pincode).first()
        if pc is None:
            pc = Postcode(locality_id=loc.id, pincode=pincode)
            db.add(pc)
            db.flush()
        return pc

    def ensure_amenity(name: str) -> AmenityMaster:
        am = db.query(AmenityMaster).filter(AmenityMaster.name == name).first()
        if am is None:
            am = AmenityMaster(name=name, kind="AMENITY")
            db.add(am)
            db.flush()
        return am

    owner = register_phone(c, "+919876500111")
    owner_id = owner["user_id"]

    tn = ensure_state("Tamil Nadu", "TN")
    ka = ensure_state("Karnataka", "KA")
    mh = ensure_state("Maharashtra", "MH")
    tg = ensure_state("Telangana", "TG")

    pc_chennai = ensure_postcode(tn, "Chennai", "Chennai", "Anna Nagar", "600040")
    pc_coimbatore = ensure_postcode(tn, "Coimbatore", "Coimbatore", "RS Puram", "641002")
    pc_blr = ensure_postcode(ka, "Bengaluru", "Bengaluru Urban", "Indiranagar", "560038")
    pc_mumbai = ensure_postcode(mh, "Mumbai", "Mumbai Suburban", "Bandra West", "400050")
    pc_hyd = ensure_postcode(tg, "Hyderabad", "Hyderabad", "Jubilee Hills", "500033")

    am_pool = ensure_amenity("Swimming Pool")

    def make_listing(
        *,
        title: str,
        description: str,
        postcode_id: int,
        locality_text: str,
        property_type: str,
        property_subtype: str | None,
        transaction_type: str,
        price_paise: int,
        bedrooms: int | None,
        furnishing: str | None = "SEMI_FURNISHED",
        construction_status: str | None = "READY_TO_MOVE",
        verification_status: str = "VERIFIED",
        listing_status: str = "AVAILABLE",
        amenities: list[AmenityMaster] | None = None,
    ) -> int:
        phys = PhysicalProperty(
            postcode_id=postcode_id,
            user_id=owner_id,
            address_line=f"{locality_text} Main Road",
            area_value=1850,
            area_unit="SQFT",
            bedrooms=bedrooms,
            bathrooms=bedrooms or 1,
            locality_text=locality_text,
            furnishing=furnishing,
        )
        db.add(phys)
        db.flush()
        pl = PropertyListing(
            physical_property_id=phys.id,
            user_id=owner_id,
            title=title,
            description=description,
            price_paise=price_paise,
            price_period="MONTHLY" if transaction_type == "RENT" else "TOTAL",
            transaction_type=transaction_type,
            property_type=property_type,
            property_subtype=property_subtype,
            construction_status=construction_status,
            verification_status=verification_status,
            listing_status=listing_status,
        )
        db.add(pl)
        db.flush()
        for am in amenities or []:
            db.add(ListingAmenity(property_listing_id=pl.id, amenity_id=am.id))
        return int(pl.id)

    ids = {
        "tn_villa_3bhk": make_listing(
            title="3 BHK Luxury Villa in Anna Nagar",
            description="Gated villa with private garden and clubhouse access.",
            postcode_id=pc_chennai.id,
            locality_text="Anna Nagar",
            property_type="VILLA",
            property_subtype="Villa",
            transaction_type="BUY",
            price_paise=10500000 * 100,
            bedrooms=3,
            amenities=[am_pool],
        ),
        "tn_house": make_listing(
            title="Independent House in RS Puram Coimbatore",
            description="Spacious independent home near park.",
            postcode_id=pc_coimbatore.id,
            locality_text="RS Puram",
            property_type="HOUSE",
            property_subtype="Independent House",
            transaction_type="RESALE",
            price_paise=8500000 * 100,
            bedrooms=3,
        ),
        "ka_villa": make_listing(
            title="4 BHK Villa in Indiranagar Bangalore",
            description="Modern villa residence.",
            postcode_id=pc_blr.id,
            locality_text="Indiranagar",
            property_type="VILLA",
            property_subtype="Villa",
            transaction_type="BUY",
            price_paise=25000000 * 100,
            bedrooms=4,
            amenities=[am_pool],
        ),
        "mh_apt": make_listing(
            title="3 BHK Sea Facing Apartment in Bandra West",
            description="Premium flat overlooking Arabian Sea.",
            postcode_id=pc_mumbai.id,
            locality_text="Bandra West",
            property_type="APARTMENT",
            property_subtype="Flat",
            transaction_type="RENT",
            price_paise=125000 * 100,
            bedrooms=3,
        ),
        "mh_builder_floor": make_listing(
            title="2 BHK Builder Floor in Mumbai",
            description="Low-rise builder floor apartment.",
            postcode_id=pc_mumbai.id,
            locality_text="Bandra West",
            property_type="APARTMENT",
            property_subtype="Builder Floor",
            transaction_type="BUY",
            price_paise=18000000 * 100,
            bedrooms=2,
        ),
        "tg_commercial": make_listing(
            title="Commercial Office Space in Jubilee Hills",
            description="IT office floor for lease.",
            postcode_id=pc_hyd.id,
            locality_text="Jubilee Hills",
            property_type="COMMERCIAL",
            property_subtype="Office Space",
            transaction_type="LEASE",
            price_paise=200000 * 100,
            bedrooms=None,
        ),
        "pending_hidden": make_listing(
            title="Unverified 3 BHK Villa in Anna Nagar",
            description="Must remain hidden from buyers.",
            postcode_id=pc_chennai.id,
            locality_text="Anna Nagar",
            property_type="VILLA",
            property_subtype="Villa",
            transaction_type="BUY",
            price_paise=9500000 * 100,
            bedrooms=3,
            verification_status="PENDING",
        ),
    }
    db.flush()
    return ids


def test_global_search_and_user_location_end_to_end(client):
    c, db = client
    ids = _seed_nationwide_fixtures(c, db)

    # 1. Empty search returns nationwide recommendations across India without unpublished listings
    r = c.get("/buyer/listings")
    assert r.status_code == 200
    all_ids = {item["listing_id"] for item in r.json()["items"]}
    assert ids["tn_villa_3bhk"] in all_ids
    assert ids["ka_villa"] in all_ids
    assert ids["mh_apt"] in all_ids
    assert ids["pending_hidden"] not in all_ids

    # 2. Home / Villa unification
    r_villa = c.get("/buyer/listings", params={"q": "Villa"})
    assert {item["listing_id"] for item in r_villa.json()["items"]} >= {ids["tn_villa_3bhk"], ids["ka_villa"]}

    r_home = c.get("/buyer/listings", params={"q": "Home"})
    home_ids = {item["listing_id"] for item in r_home.json()["items"]}
    assert ids["tn_villa_3bhk"] in home_ids
    assert ids["tn_house"] in home_ids

    # 3. AND logic: "3 BHK Villa Chennai" matches ONLY the Chennai 3 BHK Villa
    r_and = c.get("/buyer/listings", params={"q": "3 BHK Villa Chennai"})
    and_ids = [item["listing_id"] for item in r_and.json()["items"]]
    assert and_ids == [ids["tn_villa_3bhk"]]

    # 4. Amenity keyword "Swimming Pool"
    r_pool = c.get("/buyer/listings", params={"q": "Swimming Pool"})
    assert {item["listing_id"] for item in r_pool.json()["items"]} >= {ids["tn_villa_3bhk"], ids["ka_villa"]}

    # 5. State + District filtering + Autocomplete suggestions
    r_tn = c.get("/buyer/listings", params={"state": "Tamil Nadu"})
    assert {item["listing_id"] for item in r_tn.json()["items"]} >= {ids["tn_villa_3bhk"], ids["tn_house"]}

    r_tn_dist = c.get("/buyer/listings", params={"state": "Tamil Nadu", "district": "Chennai"})
    assert [item["listing_id"] for item in r_tn_dist.json()["items"]] == [ids["tn_villa_3bhk"]]

    r_sugg = c.get("/buyer/search/suggestions", params={"q": "Vil"})
    assert r_sugg.status_code == 200
    assert len(r_sugg.json()["suggestions"]) >= 1

    # 6. User location capture, update, privacy across users, and delete
    u1 = register_phone(c, "+919876500222")
    u2 = register_phone(c, "+919876500333")
    h1 = {"Authorization": f"Bearer {u1['access_token']}"}
    h2 = {"Authorization": f"Bearer {u2['access_token']}"}

    assert c.get("/users/me/location", headers=h1).status_code == 200
    assert c.get("/users/me/location", headers=h1).json() is None

    put_res = c.put(
        "/users/me/location",
        headers=h1,
        json={
            "latitude": 12.9716,
            "longitude": 77.5946,
            "formatted_address": "Indiranagar, Bengaluru, Karnataka 560038",
            "locality": "Indiranagar",
            "city": "Bengaluru",
            "district": "Bengaluru Urban",
            "state": "Karnataka",
            "postal_code": "560038",
            "location_source": "GPS",
            "permission_status": "GRANTED",
        },
    )
    assert put_res.status_code == 200
    assert put_res.json()["city"] == "Bengaluru"

    # Privacy isolation: User 2 cannot read User 1's location
    assert c.get("/users/me/location", headers=h2).json() is None
    assert c.get("/users/me/location").status_code == 401

    # Search remains nationwide (not restricted to User 1's Karnataka location)
    r_after_loc = c.get("/buyer/listings", headers=h1)
    assert ids["tn_villa_3bhk"] in {i["listing_id"] for i in r_after_loc.json()["items"]}

    assert c.delete("/users/me/location", headers=h1).status_code == 204
    assert c.get("/users/me/location", headers=h1).json() is None
