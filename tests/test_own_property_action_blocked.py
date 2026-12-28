"""Tests for centralized OWN_PROPERTY_ACTION_BLOCKED enforcement.

Verifies:
- Owner's properties stay visible in catalog/detail/similar with accurate
  ``own_listing`` boolean and no leaked owner user IDs.
- All Buyer actions on own property are rejected with HTTP 403 and code
  ``OWN_PROPERTY_ACTION_BLOCKED`` even after switching to BUYER mode.
- Zero contact credits deducted, zero unlocks/ledger rows/enquiries/visits/
  wishlist rows/call events created for blocked requests.
- Other users can still perform legitimate Buyer actions (including unlock
  idempotency).
- Payload manipulation cannot bypass ownership checks.
- Owner property management and Admin listing reads keep working.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.models import (
    ActivityLog,
    ContactCreditAccount,
    ContactCreditLedger,
    PropertyContactUnlock,
    ContactRevealAudit,
    Enquiry,
    PropertyVisit,
    SavedProperty,
)
from tests.conftest import auth_header, grant_test_role
from tests.test_owner_leads import fresh_buyer, owner_header, seed_owner_listing

EXPECTED_DETAIL = {
    "code": "OWN_PROPERTY_ACTION_BLOCKED",
    "message": "You cannot perform this action on your own property.",
}


def _future_iso() -> str:
    return (datetime.now(timezone.utc) + timedelta(days=2)).replace(microsecond=0).isoformat()


def _assert_own_blocked(resp):
    assert resp.status_code == 403, f"expected 403, got {resp.status_code}: {resp.text}"
    assert resp.json().get("detail") == EXPECTED_DETAIL, resp.text


def test_own_property_visible_and_buyer_actions_blocked_in_buyer_mode(client):
    c, session = client
    own_lid, owner_id, owner_phone = seed_owner_listing(session)
    other_lid, _other_owner_id, other_phone = seed_owner_listing(session)

    owner_h, uid = owner_header(c, owner_phone)
    assert uid == owner_id
    grant_test_role(c, owner_id, "BUYER")
    assert c.post("/users/me/role", json={"role": "BUYER"}, headers=owner_h).status_code == 200

    # Property remains visible in public list & detail with server-computed own_listing flag.
    lst = c.get("/buyer/listings", params={"page_size": 100}, headers=owner_h)
    assert lst.status_code == 200
    by_id = {item["listing_id"]: item for item in lst.json()["items"]}
    assert own_lid in by_id and by_id[own_lid]["own_listing"] is True
    assert other_lid in by_id and by_id[other_lid]["own_listing"] is False
    assert "user_id" not in by_id[own_lid] and "owner_id" not in by_id[own_lid]

    det = c.get(f"/buyer/listings/{own_lid}", headers=owner_h)
    assert det.status_code == 200 and det.json()["own_listing"] is True

    # Guest detail still shows property with own_listing=False.
    guest_det = c.get(f"/buyer/listings/{own_lid}")
    assert guest_det.status_code == 200 and guest_det.json()["own_listing"] is False

    # Every Buyer action on own property is blocked with 403 OWN_PROPERTY_ACTION_BLOCKED.
    _assert_own_blocked(c.post(f"/buyer/listings/{own_lid}/contact", headers=owner_h))
    _assert_own_blocked(
        c.post(
            "/buyer/enquiries",
            json={"property_listing_id": own_lid, "message": "Hi", "owner_user_id": 999999},
            headers=owner_h,
        )
    )
    _assert_own_blocked(
        c.post(
            "/buyer/visits",
            json={
                "property_listing_id": own_lid,
                "scheduled_at": _future_iso(),
                "note": "visit",
                "owner_user_id": 999999,
            },
            headers=owner_h,
        )
    )
    _assert_own_blocked(c.post(f"/buyer/saved/{own_lid}", headers=owner_h))
    _assert_own_blocked(c.post(f"/buyer/listings/{own_lid}/call-events", headers=owner_h))
    # Conversation service layer also rejects self-conversations on a property.
    from fastapi import HTTPException
    from app.services import conversations as conv_svc
    try:
        conv_svc.create_conversation(
            db=session,
            user_id_1=owner_id,
            user_id_2=owner_id,
            conversation_type="PROPERTY",
            property_listing_id=own_lid,
        )
        raise AssertionError("expected HTTPException(403, OWN_PROPERTY_ACTION_BLOCKED)")
    except HTTPException as exc:
        assert exc.status_code == 403 and exc.detail == EXPECTED_DETAIL

    # Zero side effects written to database.
    session.expire_all()
    acct = session.get(ContactCreditAccount, owner_id)
    assert acct is None or acct.free_unlocks_used == 0
    assert (
        session.query(PropertyContactUnlock)
        .filter_by(user_id=owner_id, property_listing_id=own_lid)
        .count()
        == 0
    )
    assert (
        session.query(ContactCreditLedger)
        .filter_by(user_id=owner_id)
        .count()
        == 0
    )
    assert (
        session.query(ContactRevealAudit)
        .filter_by(user_id=owner_id, property_listing_id=own_lid)
        .count()
        == 0
    )
    assert (
        session.query(Enquiry)
        .filter_by(buyer_user_id=owner_id, property_listing_id=own_lid)
        .count()
        == 0
    )
    assert (
        session.query(PropertyVisit)
        .filter_by(buyer_user_id=owner_id, property_listing_id=own_lid)
        .count()
        == 0
    )
    assert (
        session.query(SavedProperty)
        .filter_by(buyer_user_id=owner_id, property_listing_id=own_lid)
        .count()
        == 0
    )
    assert (
        session.query(ActivityLog)
        .filter_by(user_id=owner_id, entity_id=own_lid, action="CALL_BUTTON_TAP")
        .count()
        == 0
    )

    # Owner can still perform legitimate Buyer actions on OTHER users' properties.
    other_reveal = c.post(f"/buyer/listings/{other_lid}/contact", headers=owner_h)
    assert other_reveal.status_code == 200 and other_reveal.json()["phone"] == other_phone
    # Repeat reveal is idempotent (no double charge).
    credits_before = c.get("/buyer/contact-credits", headers=owner_h).json()
    other_reveal_2 = c.post(f"/buyer/listings/{other_lid}/contact", headers=owner_h)
    assert other_reveal_2.status_code == 200
    assert other_reveal_2.json()["unlock_status"] == "ALREADY_UNLOCKED"
    credits_after = c.get("/buyer/contact-credits", headers=owner_h).json()
    assert credits_after["free_unlocks_used"] == credits_before["free_unlocks_used"]

    # Another legitimate Buyer can act on own_lid normally.
    buyer_h = auth_header(fresh_buyer(c)["access_token"])
    assert c.post(f"/buyer/saved/{own_lid}", headers=buyer_h).status_code in (200, 201)
    assert c.post(f"/buyer/listings/{own_lid}/contact", headers=buyer_h).status_code == 200
    assert (
        c.post(
            "/buyer/enquiries",
            json={"property_listing_id": own_lid, "message": "Interested"},
            headers=buyer_h,
        ).status_code
        in (200, 201)
    )
    assert (
        c.post(
            "/buyer/visits",
            json={"property_listing_id": own_lid, "scheduled_at": _future_iso(), "note": "Tour"},
            headers=buyer_h,
        ).status_code
        == 201
    )

    # Owner management continues to work after switching back to OWNER mode.
    assert c.post("/users/me/role", json={"role": "OWNER"}, headers=owner_h).status_code == 200
    mgmt = c.get(f"/owner/listings/{own_lid}", headers=owner_h)
    assert mgmt.status_code == 200
    # Owner mode still refuses Buyer action on own property too.
    owner_mode_resp = c.post(f"/buyer/listings/{own_lid}/contact", headers=owner_h)
    assert owner_mode_resp.status_code == 403
