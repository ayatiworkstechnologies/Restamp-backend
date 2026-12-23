"""Buyer "My Activity" sources: a contact reveal is neither a call nor a message.

Regression for the website showing N calls and N messages after N "View
Number" reveals. Each reveal (POST /buyer/listings/{id}/contact) creates an
audited unlock plus an empty NEW lead so the OWNER sees the lead. That lead
shell must not count as a buyer message, and a reveal alone never records a
call-button tap.

- GET /buyer/enquiries (default) is unchanged: every enquiry, lead shells
  included (mobile app and all-leads views keep their contract).
- GET /buyer/enquiries?has_messages=true returns only enquiries the buyer
  wrote in, and `total` is that real count (filtered in SQL).
- GET /buyer/call-events stays empty after reveals; only POST
  /buyer/listings/{id}/call-events (an actual Call tap) adds a row.
- Every list is the caller's own: another buyer sees none of it.

Rollback-isolated `client` fixture; local test DB only.
"""
from sqlalchemy import text

from tests.conftest import auth_header
from tests.test_buyer_6b1 import seed_listing
from tests.test_visits import _SEQ, _buyer, _owner


def _owned_listing(session, owner_id):
    """A visible seeded listing owned (both ownership columns) by a real,
    phone-registered owner, so the audited contact reveal can succeed."""
    lid = seed_listing(session, title="ACTSRC listing")
    session.execute(
        text("UPDATE property_listings SET user_id = :u, contact_phone = '+919840000001' WHERE id = :l"),
        {"u": owner_id, "l": lid},
    )
    session.execute(
        text("UPDATE physical_properties pp JOIN property_listings pl ON pl.physical_property_id = pp.id "
             "SET pp.user_id = :u WHERE pl.id = :l"),
        {"u": owner_id, "l": lid},
    )
    session.flush()
    return lid


def _new_buyer(c):
    _SEQ["n"] += 1
    return auth_header(_buyer(c, f"+91941000{_SEQ['n']:04d}")["access_token"])


def test_reveal_is_not_a_message_or_a_call(client):
    c, session = client
    owner, _ = _owner(c)
    revealed_lid = _owned_listing(session, owner["user_id"])
    messaged_lid = _owned_listing(session, owner["user_id"])
    bh = _new_buyer(c)

    r = c.post(f"/buyer/listings/{revealed_lid}/contact", headers=bh)
    assert r.status_code == 200, r.text
    r = c.post("/buyer/enquiries", json={"property_listing_id": messaged_lid, "message": "Is it available?"},
               headers=bh)
    assert r.status_code == 201, r.text

    # Default contract unchanged: the reveal's lead shell is still listed.
    everything = c.get("/buyer/enquiries", headers=bh).json()
    assert everything["total"] == 2
    assert {i["property_listing_id"] for i in everything["items"]} == {revealed_lid, messaged_lid}

    # Messages view: only the thread the buyer actually wrote in, real total.
    msgs = c.get("/buyer/enquiries", params={"has_messages": "true"}, headers=bh)
    assert msgs.status_code == 200, msgs.text
    body = msgs.json()
    assert body["total"] == 1
    assert [i["property_listing_id"] for i in body["items"]] == [messaged_lid]

    # A reveal alone never records a call tap.
    calls = c.get("/buyer/call-events", headers=bh).json()
    assert calls["total"] == 0 and calls["items"] == []

    # An actual Call tap does, once (60 s dedupe).
    assert c.post(f"/buyer/listings/{revealed_lid}/call-events", headers=bh).status_code == 201
    assert c.post(f"/buyer/listings/{revealed_lid}/call-events", headers=bh).status_code == 200
    calls = c.get("/buyer/call-events", headers=bh).json()
    assert calls["total"] == 1 and calls["items"][0]["property_listing_id"] == revealed_lid

    # Still not a message.
    assert c.get("/buyer/enquiries", params={"has_messages": "true"}, headers=bh).json()["total"] == 1

    # Activity is per account.
    other = _new_buyer(c)
    assert c.get("/buyer/enquiries", params={"has_messages": "true"}, headers=other).json()["total"] == 0
    assert c.get("/buyer/call-events", headers=other).json()["total"] == 0


def test_follow_up_message_on_a_reveal_lead_makes_it_a_message(client):
    c, session = client
    owner, _ = _owner(c)
    lid = _owned_listing(session, owner["user_id"])
    bh = _new_buyer(c)
    assert c.post(f"/buyer/listings/{lid}/contact", headers=bh).status_code == 200
    assert c.get("/buyer/enquiries", params={"has_messages": "true"}, headers=bh).json()["total"] == 0
    # Writing on the same listing reuses the active lead and adds a message.
    r = c.post("/buyer/enquiries", json={"property_listing_id": lid, "message": "Can I visit Sunday?"}, headers=bh)
    assert r.status_code in (200, 201), r.text
    body = c.get("/buyer/enquiries", params={"has_messages": "true"}, headers=bh).json()
    assert body["total"] == 1 and body["items"][0]["property_listing_id"] == lid


def test_enquiries_filter_requires_auth_and_validates(client):
    c, _session = client
    assert c.get("/buyer/enquiries", params={"has_messages": "true"}).status_code == 401
    bh = _new_buyer(c)
    assert c.get("/buyer/enquiries", params={"has_messages": "maybe"}, headers=bh).status_code == 422
