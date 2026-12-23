"""Dealer Dashboard Available Properties count accuracy & isolation tests."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from app.services import location_master as lm
from tests.test_agent_pin_crud_and_pricing import (  # noqa: F401
    _by_pin,
    _seed_listing,
    _user,
)
from tests.test_dealer_pin_area_properties import _purchase_pins


def _ensure_master(c, session, tmp_path=None, monkeypatch=None) -> dict:
    if tmp_path is not None and monkeypatch is not None:
        monkeypatch.setenv(
            "RESTAMP_LOCATION_MASTER_PATH",
            str(tmp_path / "master" / "agent_location_master.xlsx"),
        )
    pins = _by_pin(c)
    if not pins:
        for tbl in (
            "location_publish_log",
            "agent_location_groups",
            "location_master_records",
            "location_master_state",
        ):
            session.execute(text(f"DELETE FROM {tbl}"))
        session.flush()
        lm.seed(session)
        pins = _by_pin(c)
    return pins


def _ensure_postcode_for_pins(session, *pincodes: str) -> dict[str, int]:
    """Ensure each PIN has a linked Postcode row in this rolled-back test session."""
    village_id = session.execute(text("SELECT id FROM villages LIMIT 1")).scalar()
    if village_id is None:
        from app.services.localities import _create_locality

        loc = _create_locality(session, "Dashboard Base Locality", "Chennai")
        village_id = int(loc.village_id)
    else:
        village_id = int(village_id)
    out: dict[str, int] = {}
    for pin in pincodes:
        pc_id = session.execute(text("SELECT id FROM postcodes WHERE pincode = :p LIMIT 1"), {"p": pin}).scalar()
        if pc_id is None:
            session.execute(
                text("INSERT INTO localities (village_id, name, agent_enabled) VALUES (:v, :n, 1)"),
                {"v": village_id, "n": f"Dashboard Test {pin}"},
            )
            loc_id = int(session.execute(text("SELECT LAST_INSERT_ID()")).scalar())
            session.execute(
                text("INSERT INTO postcodes (locality_id, pincode) VALUES (:l, :p)"),
                {"l": loc_id, "p": pin},
            )
            pc_id = int(session.execute(text("SELECT LAST_INSERT_ID()")).scalar())
        session.execute(
            text("UPDATE agent_location_groups SET postcode_id = :pc WHERE pincode = :p AND postcode_id IS NULL"),
            {"pc": int(pc_id), "p": pin},
        )
        out[pin] = int(pc_id)
    session.flush()
    return out


def _seed_variant_listing(
    session,
    postcode_id: int,
    title: str,
    *,
    verification_status: str = "VERIFIED",
    listing_status: str = "AVAILABLE",
    deleted_at: datetime | None = None,
) -> int:
    lid = _seed_listing(session, postcode_id, title)
    session.execute(
        text(
            "UPDATE property_listings "
            "SET verification_status = :vs, listing_status = :ls, deleted_at = :da "
            "WHERE id = :id"
        ),
        {"vs": verification_status, "ls": listing_status, "da": deleted_at, "id": lid},
    )
    session.flush()
    return lid


def test_dealer_dashboard_available_properties_count_six_pins_and_exclusions(
    client, tmp_path, monkeypatch
):
    c, session = client
    pins = _ensure_master(c, session, tmp_path, monkeypatch)
    six_pins = ("600016", "600018", "600029", "600082", "600087", "600088")
    for p in (*six_pins, "600020"):
        assert p in pins, f"Missing seeded group for {p}"

    # Snapshot initial eligible counts in these 6 PINs before adding test rows.
    pc = _ensure_postcode_for_pins(session, *six_pins, "600020")

    # Add a second locality + spaced-PIN postcode ('600 018') under the same PIN group, plus an
    # unpurchased PIN ('600198') sharing locality_id with 600018 to confirm strict PIN scoping.
    loc_18 = session.execute(text("SELECT locality_id FROM postcodes WHERE id = :id"), {"id": pc["600018"]}).scalar()
    village_18 = session.execute(text("SELECT village_id FROM localities WHERE id = :id"), {"id": loc_18}).scalar()
    session.execute(
        text("INSERT INTO localities (village_id, name, agent_enabled) VALUES (:v, 'Alwarpet Dashboard Loc', 1)"),
        {"v": village_18},
    )
    loc_18_second = int(session.execute(text("SELECT LAST_INSERT_ID()")).scalar())
    session.execute(
        text("INSERT INTO postcodes (locality_id, pincode) VALUES (:l, '600 018')"),
        {"l": loc_18_second},
    )
    pc_18_second = int(session.execute(text("SELECT LAST_INSERT_ID()")).scalar())
    session.execute(
        text("INSERT INTO postcodes (locality_id, pincode) VALUES (:l, '600198')"),
        {"l": loc_18},
    )
    pc_unpurchased_same_loc = int(session.execute(text("SELECT LAST_INSERT_ID()")).scalar())
    session.flush()

    # Dealer A starts in BROKER role with 0 active PINs -> must get 00 even when properties exist.
    from tests.conftest import grant_test_role

    d_h, d_uid = _user(c)
    grant_test_role(c, d_uid, "BROKER")
    assert c.post("/users/me/role", json={"role": "BROKER"}, headers=d_h).status_code == 200
    assert c.get("/broker/dashboard", headers=d_h).json()["available_property_count"] == 0

    base_eligible = int(
        session.execute(
            text(
                "SELECT COUNT(DISTINCT pl.id) FROM property_listings pl "
                "JOIN physical_properties pp ON pp.id = pl.physical_property_id "
                "JOIN postcodes p ON p.id = pp.postcode_id "
                "WHERE pl.verification_status = 'VERIFIED' AND pl.listing_status = 'AVAILABLE' "
                "AND pl.deleted_at IS NULL AND p.pincode IN :pins"
            ),
            {"pins": six_pins},
        ).scalar()
    )
    # Pre-existing dev listings under 600018 also leave the count when that
    # PIN's subscription expires below, so the final expectation subtracts them.
    base_600018 = int(
        session.execute(
            text(
                "SELECT COUNT(DISTINCT pl.id) FROM property_listings pl "
                "JOIN physical_properties pp ON pp.id = pl.physical_property_id "
                "JOIN postcodes p ON p.id = pp.postcode_id "
                "WHERE pl.verification_status = 'VERIFIED' AND pl.listing_status = 'AVAILABLE' "
                "AND pl.deleted_at IS NULL AND p.pincode = '600018'"
            )
        ).scalar()
    )
    base_600088 = int(
        session.execute(
            text(
                "SELECT COUNT(DISTINCT pl.id) FROM property_listings pl "
                "JOIN physical_properties pp ON pp.id = pl.physical_property_id "
                "JOIN postcodes p ON p.id = pp.postcode_id "
                "WHERE pl.verification_status = 'VERIFIED' AND pl.listing_status = 'AVAILABLE' "
                "AND pl.deleted_at IS NULL AND p.pincode = '600088'"
            )
        ).scalar()
    )
    base_600016 = int(
        session.execute(
            text(
                "SELECT COUNT(DISTINCT pl.id) FROM property_listings pl "
                "JOIN physical_properties pp ON pp.id = pl.physical_property_id "
                "JOIN postcodes p ON p.id = pp.postcode_id "
                "WHERE pl.verification_status = 'VERIFIED' AND pl.listing_status = 'AVAILABLE' "
                "AND pl.deleted_at IS NULL AND p.pincode = '600016'"
            )
        ).scalar()
    )

    # Eligible properties inside Dealer A's 6 PINs (including second locality under 600018):
    _seed_variant_listing(session, pc["600016"], "St Thomas Eligible 1")
    _seed_variant_listing(session, pc["600018"], "Teynampet Eligible 1")
    _seed_variant_listing(session, pc_18_second, "Alwarpet 600018 Eligible 2")
    _seed_variant_listing(session, pc["600029"], "Aminijikarai Eligible 1")
    _seed_variant_listing(session, pc["600082"], "Agaram Eligible 1")
    _seed_variant_listing(session, pc["600087"], "Alwar Tirunagar Eligible 1")
    _seed_variant_listing(session, pc["600088"], "Adambakkam Eligible 1")
    _seed_variant_listing(session, pc["600088"], "Adambakkam Eligible 2")

    # Ineligible properties inside purchased PINs (must NEVER be counted):
    now_naive = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
    _seed_variant_listing(session, pc["600016"], "Pending Prop", verification_status="PENDING")
    _seed_variant_listing(session, pc["600018"], "Rejected Prop", verification_status="REJECTED")
    _seed_variant_listing(session, pc["600029"], "Sold Prop", listing_status="SOLD")
    _seed_variant_listing(session, pc["600082"], "Deleted Prop", deleted_at=now_naive)

    # Properties in unpurchased PINs (must NEVER be counted):
    _seed_variant_listing(session, pc["600020"], "Adyar Outside Coverage")
    _seed_variant_listing(session, pc_unpurchased_same_loc, "Same Locality Different Unpurchased PIN")

    # Purchase all 6 PINs across two separate transactions (30d + 60d, mirroring screenshot setup).
    _purchase_pins(
        c, d_h, [pins["600018"]["id"], pins["600088"]["id"]], duration_days=30, payment_id="pay_dash_1", monkeypatch=monkeypatch
    )
    _purchase_pins(
        c,
        d_h,
        [pins["600016"]["id"], pins["600029"]["id"], pins["600082"]["id"], pins["600087"]["id"]],
        duration_days=60,
        payment_id="pay_dash_2",
        monkeypatch=monkeypatch,
    )

    dash = c.get("/broker/dashboard", headers=d_h)
    listings_six = c.get("/broker/listings", params={"page_size": 100, "pincodes": list(six_pins)}, headers=d_h)
    listings_all = c.get("/broker/listings", params={"page_size": 100}, headers=d_h)
    purchased = c.get("/broker/purchased-locations", headers=d_h).json()
    assert purchased["active_count"] == 6
    assert dash.status_code == 200
    assert dash.json()["available_property_count"] == base_eligible + 8
    assert listings_six.json()["total"] == base_eligible + 8
    all_by_title = {i["title"]: i for i in listings_all.json()["items"]}
    assert all_by_title["Adyar Outside Coverage"]["contact_accessible"] is False
    assert all_by_title["Same Locality Different Unpurchased PIN"]["contact_accessible"] is False
    assert all_by_title["Teynampet Eligible 1"]["contact_accessible"] is True
    for excluded in ("Pending Prop", "Rejected Prop", "Sold Prop", "Deleted Prop"):
        assert excluded not in all_by_title

    # Expiring one PIN (600088 -> 2 eligible test listings) drops dashboard count immediately.
    past = now_naive - timedelta(minutes=10)
    session.execute(
        text("UPDATE dealer_pin_subscriptions SET expires_at = :e WHERE user_id = :u AND pincode = '600088'"),
        {"e": past, "u": d_uid},
    )
    session.flush()
    assert c.get("/broker/dashboard", headers=d_h).json()["available_property_count"] == base_eligible - base_600088 + 6

    # Revoking one PIN (600016 -> 1 eligible test listing) drops count 6 -> 5.
    session.execute(
        text("UPDATE dealer_pin_subscriptions SET revoked_at = :e WHERE user_id = :u AND pincode = '600016'"),
        {"e": past, "u": d_uid},
    )
    session.flush()
    assert c.get("/broker/dashboard", headers=d_h).json()["available_property_count"] == base_eligible - base_600088 - base_600016 + 5

    # Suspending/expiring parent subscription on remaining batch excludes its PINs immediately.
    session.execute(
        text(
            "UPDATE subscriptions s "
            "JOIN dealer_pin_subscriptions dps ON dps.subscription_id = s.id "
            "SET s.status = 'EXPIRED' "
            "WHERE dps.user_id = :u AND dps.pincode = '600018'"
        ),
        {"u": d_uid},
    )
    session.flush()
    # Subscription covering 600018 & 600088 only had 600018 left (2 test listings) -> drops 5 -> 3.
    assert c.get("/broker/dashboard", headers=d_h).json()["available_property_count"] == base_eligible - base_600088 - base_600016 - base_600018 + 3


def test_dealer_dashboard_isolation_and_role_enforcement(client, tmp_path, monkeypatch):
    c, session = client
    pins = _ensure_master(c, session, tmp_path, monkeypatch)
    pc = _ensure_postcode_for_pins(session, "600018", "600020")
    base_18 = int(
        session.execute(
            text(
                "SELECT COUNT(DISTINCT pl.id) FROM property_listings pl "
                "JOIN physical_properties pp ON pp.id = pl.physical_property_id "
                "JOIN postcodes p ON p.id = pp.postcode_id "
                "WHERE pl.verification_status = 'VERIFIED' AND pl.listing_status = 'AVAILABLE' "
                "AND pl.deleted_at IS NULL AND p.pincode = '600018'"
            )
        ).scalar()
    )
    base_20 = int(
        session.execute(
            text(
                "SELECT COUNT(DISTINCT pl.id) FROM property_listings pl "
                "JOIN physical_properties pp ON pp.id = pl.physical_property_id "
                "JOIN postcodes p ON p.id = pp.postcode_id "
                "WHERE pl.verification_status = 'VERIFIED' AND pl.listing_status = 'AVAILABLE' "
                "AND pl.deleted_at IS NULL AND p.pincode = '600020'"
            )
        ).scalar()
    )

    _seed_variant_listing(session, pc["600018"], "D1 Pin 18 A")
    _seed_variant_listing(session, pc["600018"], "D1 Pin 18 B")
    _seed_variant_listing(session, pc["600020"], "D2 Pin 20 Only")

    d1_h, _ = _user(c)
    d2_h, _ = _user(c)
    _purchase_pins(c, d1_h, [pins["600018"]["id"]], duration_days=30, payment_id="pay_iso_d1", monkeypatch=monkeypatch)
    _purchase_pins(c, d2_h, [pins["600020"]["id"]], duration_days=30, payment_id="pay_iso_d2", monkeypatch=monkeypatch)

    assert c.get("/broker/dashboard", headers=d1_h).json()["available_property_count"] == base_18 + 2
    assert c.get("/broker/dashboard", headers=d2_h).json()["available_property_count"] == base_20 + 1

    # Role guard: BUYER cannot call /broker/dashboard.
    buyer_h, _ = _user(c)
    assert c.get("/broker/dashboard", headers=buyer_h).status_code == 403
