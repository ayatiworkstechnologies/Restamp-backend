"""Focused tests replacing 2-minute auto-verification with manual Admin approval.

Covers all 12 requirements:
1. Submission creates PENDING status.
2. 2-minute worker & transition_verification_automatic never auto-approve.
3. Owner cannot self-verify or self-reject (403 ADMIN_VERIFICATION_REQUIRED).
4. Buyer and Dealer cannot approve (403).
5. Authorized Admin can approve (PENDING -> VERIFIED).
6. Authorized Admin can reject only with a non-empty reason.
7. Conflicting/invalid transitions are rejected safely (422).
8. PENDING and REJECTED properties are hidden from public buyer & dealer views.
9. Approved (VERIFIED) properties are publicly visible.
10. Audit history records every Admin decision.
11. Owner notifications are queued (with rejection reason) and Owner API returns rejection_reason.
12. Owner editing/resubmitting a REJECTED property returns it to PENDING (never silently VERIFIED).
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from app import worker
from app.models import AuditLog, Notification, PropertyListing
from app.services import owner_listings as owner_svc
from app.services import users_roles
from tests.conftest import (
    auth_header,
    fresh_pincode,
    grant_test_posting_plan,
    mint_admin_headers,
    paired_locality,
    register_phone,
)


def _create_listing(c, owner_h: dict, title: str, pincode: str) -> int:
    r = c.post(
        "/owner/listings",
        json={
            "title": title,
            "transaction_type": "BUY",
            "property_type": "APARTMENT",
            "price_rupees": 6_500_000,
            "area_value": 1100,
            "area_unit": "SQFT",
            "bedrooms": 2,
            "bathrooms": 2,
            "address_line": f"12 Park Rd {pincode}",
            "locality": paired_locality(c, pincode),
            "city": "Chennai",
            "pincode": pincode,
            "latitude": 13.0827,
            "longitude": 80.2707,
        },
        headers=owner_h,
    )
    assert r.status_code == 201, r.text
    return int(r.json()["listing_id"])


def test_manual_admin_verification_workflow_and_no_auto_verify(client):
    c, session = client

    owner = register_phone(c, "+919840510001")
    oh = auth_header(owner["access_token"])
    grant_test_posting_plan(c, oh, "OWNER")
    assert c.post("/users/me/role", json={"role": "OWNER"}, headers=oh).status_code == 200

    pin = fresh_pincode(c)
    lid_approve = _create_listing(c, oh, "ManualVerify Approve", pin)
    lid_reject = _create_listing(c, oh, "ManualVerify Reject", pin)

    # 1. Submission creates PENDING status
    row_a = session.get(PropertyListing, lid_approve)
    assert row_a.verification_status == "PENDING"

    # 2. Even with submitted_at > 2 minutes ago, worker & transition_verification_automatic do NOT auto-approve
    row_a.submitted_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=10)
    session.commit()
    assert owner_svc.transition_verification_automatic(session, lid_approve) is None
    assert asyncio.run(worker._process_due_listings()) == 0
    assert worker.run_worker_once() == 0
    session.expire_all()
    assert session.get(PropertyListing, lid_approve).verification_status == "PENDING"

    # 3. Owner cannot self-verify or self-reject
    v_self = c.post(f"/owner/listings/{lid_approve}/verify", headers=oh)
    assert v_self.status_code == 403 and v_self.json()["detail"]["code"] == "ADMIN_VERIFICATION_REQUIRED"
    r_self = c.post(f"/owner/listings/{lid_approve}/reject", json={"reason": "test"}, headers=oh)
    assert r_self.status_code == 403 and r_self.json()["detail"]["code"] == "ADMIN_VERIFICATION_REQUIRED"

    # 4. Buyer and Dealer cannot approve
    buyer = register_phone(c, "+919840510002")
    bh = auth_header(buyer["access_token"])
    assert c.post(f"/admin/listings/{lid_approve}/verify", headers=bh).status_code == 403

    from tests.conftest import grant_test_role

    dealer = register_phone(c, "+919840510003")
    dh = auth_header(dealer["access_token"])
    grant_test_role(c, dealer["user_id"], "BROKER")
    assert c.post("/users/me/role", json={"role": "BROKER"}, headers=dh).status_code == 200
    assert c.post(f"/admin/listings/{lid_approve}/verify", headers=dh).status_code == 403

    # 8. PENDING listings are NOT publicly visible to buyers or dealers
    assert c.get(f"/buyer/listings/{lid_approve}", headers=bh).status_code == 404
    assert c.get(f"/broker/listings/{lid_approve}", headers=dh).status_code == 404
    buyer_ids = {i["listing_id"] for i in c.get("/buyer/listings", params={"q": "ManualVerify"}, headers=bh).json()["items"]}
    broker_ids = {i["listing_id"] for i in c.get("/broker/listings", params={"q": "ManualVerify"}, headers=dh).json()["items"]}
    assert lid_approve not in buyer_ids and lid_reject not in buyer_ids
    assert lid_approve not in broker_ids and lid_reject not in broker_ids

    # Admin user with properties.approve & properties.reject
    admin = register_phone(c, "+919840510004")
    users_roles.grant_admin(session, admin["user_id"], "SUPER_ADMIN")
    ah = mint_admin_headers(session, admin["user_id"])

    # 6. Admin reject requires a non-empty reason
    assert c.post(f"/admin/listings/{lid_reject}/reject", json={"reason": "   "}, headers=ah).status_code == 422

    # Admin rejects lid_reject with reason
    rej = c.post(
        f"/admin/listings/{lid_reject}/reject",
        json={"reason": "Incomplete property address and exterior photo"},
        headers=ah,
    )
    assert rej.status_code == 200, rej.text
    assert rej.json()["listing"]["verification_status"] == "REJECTED"

    # 5. Admin approves lid_approve
    app = c.post(f"/admin/listings/{lid_approve}/verify", json={"notes": "Verified manually"}, headers=ah)
    assert app.status_code == 200, app.text
    assert app.json()["listing"]["verification_status"] == "VERIFIED"

    # 7. Conflicting transitions rejected safely (VERIFIED -> REJECTED, REJECTED -> VERIFIED)
    assert c.post(f"/admin/listings/{lid_approve}/reject", json={"reason": "Too late"}, headers=ah).status_code == 422
    assert c.post(f"/admin/listings/{lid_reject}/verify", headers=ah).status_code == 422

    # 8 & 9. Approved listing is publicly visible; Rejected listing stays hidden
    assert c.get(f"/buyer/listings/{lid_approve}", headers=bh).status_code == 200
    assert c.get(f"/broker/listings/{lid_approve}", headers=dh).status_code == 200
    assert c.get(f"/buyer/listings/{lid_reject}", headers=bh).status_code == 404
    assert c.get(f"/broker/listings/{lid_reject}", headers=dh).status_code == 404

    # 10. Audit history records every Admin decision
    assert len(app.json()["verification_history"]) >= 1
    assert app.json()["verification_history"][-1]["actor"] == "admin"
    audits = (
        session.query(AuditLog)
        .filter(AuditLog.user_id == admin["user_id"])
        .filter(AuditLog.action.in_(["ADMIN_LISTING_VERIFIED", "ADMIN_LISTING_REJECTED"]))
        .all()
    )
    assert {a.action for a in audits} == {"ADMIN_LISTING_VERIFIED", "ADMIN_LISTING_REJECTED"}

    # 11. Owner notifications queued (with rejection reason) and Owner API returns rejection_reason
    notifs = (
        session.query(Notification)
        .filter(Notification.user_id == owner["user_id"], Notification.entity_id.in_([lid_approve, lid_reject]))
        .all()
    )
    by_type = {n.type: n for n in notifs}
    assert "LISTING_VERIFIED" in by_type
    assert "LISTING_REJECTED" in by_type
    assert "Incomplete property address and exterior photo" in by_type["LISTING_REJECTED"].body

    owner_rej = c.get(f"/owner/listings/{lid_reject}", headers=oh).json()
    assert owner_rej["verification_status"] == "REJECTED"
    assert owner_rej["rejection_reason"] == "Incomplete property address and exterior photo"

    # 12. Owner edits & resubmits REJECTED listing -> moves to PENDING (never silently VERIFIED)
    assert c.patch(f"/owner/listings/{lid_reject}", json={"title": "Updated Address Listing"}, headers=oh).status_code == 200
    assert c.get(f"/owner/listings/{lid_reject}", headers=oh).json()["verification_status"] == "REJECTED"
    resub = c.post(f"/owner/listings/{lid_reject}/submit", headers=oh)
    assert resub.status_code == 200
    assert resub.json()["verification_status"] == "PENDING"
    assert c.get(f"/buyer/listings/{lid_reject}", headers=bh).status_code == 404
