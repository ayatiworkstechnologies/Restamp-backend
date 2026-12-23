"""Phase 6B-4: POST /buyer/listings/{id}/contact (rollback-isolated)."""
from sqlalchemy import text

from tests.conftest import auth_header, make_postcode, register_phone

OWNER_PHONE = "+916100000001"

_owner_n = {"i": 0}


def seed_owner_listing(session, verification="VERIFIED", status="AVAILABLE", broker_listed=False):
    """Owner (with phone identity) + listing. broker_listed=True puts a different
    user_id on the listing row to prove owner resolution ignores it."""
    _owner_n["i"] += 1
    owner_phone = f"+91610000{_owner_n['i']:04d}"
    pc = make_postcode(session, f"-c4-{_owner_n['i']}")
    session.execute(text("INSERT INTO users (display_name) VALUES ('Owner')"))
    owner = session.execute(text("SELECT LAST_INSERT_ID()")).fetchone()[0]
    session.execute(
        text("INSERT INTO auth_identities (user_id, provider, provider_identifier) "
             "VALUES (:u, 'phone', :p)"),
        {"u": owner, "p": owner_phone},
    )
    lister = owner
    if broker_listed:
        session.execute(text("INSERT INTO users (display_name) VALUES ('Broker')"))
        lister = session.execute(text("SELECT LAST_INSERT_ID()")).fetchone()[0]
    session.execute(
        text("INSERT INTO physical_properties (postcode_id, user_id) VALUES (:p, :u)"),
        {"p": pc, "u": owner},
    )
    pp = session.execute(text("SELECT LAST_INSERT_ID()")).fetchone()[0]
    session.execute(
        text(
            "INSERT INTO property_listings (physical_property_id, user_id, title, "
            "price_paise, price_period, verification_status, listing_status, transaction_type, "
            "property_type, contact_phone) VALUES (:pp, :u, 'C1', 100, 'TOTAL', :v, :s, 'BUY', 'APARTMENT', :cp)"
        ),
        {"pp": pp, "u": lister, "v": verification, "s": status, "cp": owner_phone},
    )
    session.flush()
    lid = session.execute(text("SELECT LAST_INSERT_ID()")).fetchone()[0]
    return lid, owner, owner_phone


def audit_count(session):
    return session.execute(text("SELECT COUNT(*) FROM contact_reveal_audits")).fetchone()[0]


def test_buyer_reveal_and_audit(client):
    c, session = client
    lid, _owner, owner_phone = seed_owner_listing(session)
    tok = register_phone(c, "+916200000002")
    r = c.post(f"/buyer/listings/{lid}/contact", headers=auth_header(tok["access_token"]))
    assert r.status_code == 200, r.text
    # The owner's public-safe name rides along (seed owner "Owner"); never a phone.
    _b = r.json()  # Phase 3 adds unlock_status/free_unlocks_remaining/credit_balance (additive)
    assert {k: _b[k] for k in ("phone", "owner_name", "own_listing")} == {"phone": owner_phone, "owner_name": "Owner", "own_listing": False}
    assert _b["unlock_status"] in ("UNLOCKED_FREE", "ALREADY_UNLOCKED")
    row = session.execute(
        text(
            "SELECT user_id, property_listing_id FROM contact_reveal_audits "
            "WHERE user_id=:u AND property_listing_id=:l"
        ),
        {"u": tok["user_id"], "l": lid},
    ).fetchone()
    assert (row[0], row[1]) == (tok["user_id"], lid)


def test_auth_and_visibility_gates(client):
    c, session = client
    lid, _, _ = seed_owner_listing(session)
    assert c.post(f"/buyer/listings/{lid}/contact").status_code == 401
    tok = register_phone(c, "+916200000003")
    h = auth_header(tok["access_token"])
    c.post("/users/me/role", json={"role": "OWNER"}, headers=h)
    # Phase 1 (approved): buyer capability exists in every mode.
    assert c.post(f"/buyer/listings/{lid}/contact", headers=h).status_code == 200
    before = audit_count(session)
    for kwargs in ({"verification": "PENDING"}, {"status": "SOLD"}, {"status": "RENTED"}, {"status": "LEASED"}):
        bad, _, _ = seed_owner_listing(session, **kwargs)
        buyer = register_phone(c, f"+91620000{100 + before % 800:04d}")
        r = c.post(f"/buyer/listings/{bad}/contact", headers=auth_header(buyer["access_token"]))
        assert r.status_code == 404, kwargs
        assert r.json() == {"detail": "Not found"}
    # Phase 1: the OWNER-mode account has buyer capability -> plain 404.
    assert c.post("/buyer/listings/999999999/contact", headers=h).status_code == 404
    fresh = register_phone(c, "+916200000999")
    assert c.post("/buyer/listings/999999999/contact", headers=auth_header(fresh["access_token"])).status_code == 404
    assert audit_count(session) == before  # failures leave no audit rows


def test_owner_resolution_ignores_listing_user_and_repeat_audited(client):
    c, session = client
    # Consistent row: repeats allowed, each audited; public feeds never leak phones.
    lid, _owner, owner_phone = seed_owner_listing(session)
    tok = register_phone(c, "+916200000004")
    h = auth_header(tok["access_token"])
    assert c.post(f"/buyer/listings/{lid}/contact", headers=h).json()["phone"] == owner_phone
    assert c.post(f"/buyer/listings/{lid}/contact", headers=h).json()["phone"] == owner_phone
    n = session.execute(
        text("SELECT COUNT(*) FROM contact_reveal_audits WHERE user_id=:u AND property_listing_id=:l"),
        {"u": tok["user_id"], "l": lid},
    ).fetchone()[0]
    assert n == 2  # repeats allowed, each audited
    # Public endpoints never leak phones.
    assert "1610000" not in str(c.get("/buyer/listings").json())
    assert "1610000" not in str(c.get(f"/buyer/listings/{lid}").json())
    # Diverged ownership columns (listing.user_id != physical.user_id, only
    # reachable via direct SQL — the API always writes both identically):
    # fail closed with 404, no audit row, no phone disclosure.
    bad, _, _ = seed_owner_listing(session, broker_listed=True)
    before = audit_count(session)
    r = c.post(f"/buyer/listings/{bad}/contact", headers=h)
    assert r.status_code == 404
    assert r.json() == {"detail": "Not found"}
    assert audit_count(session) == before
