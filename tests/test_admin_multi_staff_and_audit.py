"""Module 5 tests: Multi-staff Admin login, strict RBAC enforcement, revocation & audit log filtering."""
from __future__ import annotations

import uuid

from tests.conftest import auth_header, register_phone
from tests.test_admin import _admin


def _phone():
    return f"+91644{int(uuid.uuid4().hex[:7], 16) % 10000000:07d}"


def test_provisioned_staff_login_rbac_and_revocation(client):
    c, session = client
    ah, _admin_id = _admin(c, session)

    # Create a normal user, promote to OPERATIONS_MANAGER with staff credentials
    ops_phone = _phone()
    ops_reg = register_phone(c, ops_phone)
    ops_uid = int(ops_reg["user_id"])
    ops_email = f"ops.{ops_uid}@restamp.in"
    ops_pw = "OpsManager!2026#Valid"

    r_grant = c.post(
        "/admin/staff",
        headers=ah,
        json={
            "user_id": ops_uid,
            "admin_role": "OPERATIONS_MANAGER",
            "username": ops_email,
            "password": ops_pw,
        },
    )
    assert r_grant.status_code == 201, r_grant.text

    # Staff member can sign in through /admin/auth/login
    r_login = c.post("/admin/auth/login", json={"email": ops_email, "password": ops_pw})
    assert r_login.status_code == 200, r_login.text
    ops_tok = r_login.json()["access_token"]
    ops_h = auth_header(ops_tok)
    assert r_login.json()["admin_role"] == "OPERATIONS_MANAGER"

    # OPERATIONS_MANAGER can view reports/audit logs/listings and send notifications
    assert c.get("/admin/me", headers=ops_h).status_code == 200
    assert c.get("/admin/listings", headers=ops_h).status_code == 200
    assert c.get("/admin/audit-logs", headers=ops_h).status_code == 200
    assert c.get("/admin/invoices", headers=ops_h).status_code == 200

    # OPERATIONS_MANAGER CANNOT change platform settings or manage team (strict RBAC)
    assert c.put("/admin/free-allowances", headers=ops_h, json={"owner_free_posts": 1}).status_code == 403
    assert c.put("/admin/invoice-template", headers=ops_h, json={"brand_name": "HACK"}).status_code == 403
    assert c.get("/admin/staff", headers=ops_h).status_code == 403

    # Revoke staff -> existing token & subsequent login immediately fail
    r_rev = c.delete(f"/admin/staff/{ops_uid}", headers=ah)
    assert r_rev.status_code == 204
    assert c.get("/admin/me", headers=ops_h).status_code == 403
    assert c.post("/admin/auth/login", json={"email": ops_email, "password": ops_pw}).status_code == 403


def test_audit_log_filters_and_super_admin_actions(client):
    c, session = client
    ah, _ = _admin(c, session)

    # Trigger distinct audited actions
    r_fa = c.put("/admin/free-allowances", headers=ah, json={"buyer_free_credits": 5, "reason": "audit check"})
    assert r_fa.status_code == 200
    r_tpl = c.put(
        "/admin/invoice-template",
        headers=ah,
        json={"title": "Invoice", "brand_name": "RESTAMP AUDIT", "legal_name": "Restamp Audit", "publish": True},
    )
    assert r_tpl.status_code == 200

    # Filter by action & search query q
    by_action = c.get("/admin/audit-logs?action=FREE_ALLOWANCE_UPDATED", headers=ah)
    assert by_action.status_code == 200 and by_action.json()["total"] >= 1
    assert any(row["entity"] == "free_allowance:BUYER" for row in by_action.json()["items"])

    by_prefix = c.get("/admin/audit-logs?entity_prefix=invoice_template", headers=ah)
    assert by_prefix.status_code == 200 and by_prefix.json()["total"] >= 1
    assert any(row["action"] == "INVOICE_TEMPLATE_PUBLISHED" for row in by_prefix.json()["items"])

    by_q = c.get("/admin/audit-logs?q=INVOICE_TEMPLATE", headers=ah)
    assert by_q.status_code == 200 and by_q.json()["total"] >= 1
