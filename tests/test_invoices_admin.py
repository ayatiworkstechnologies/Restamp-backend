"""Module 3 tests: Invoice templates, immutable invoices, GST-inclusive math,
search (user_id, customer_name, transaction_id), PDF download, and email delivery.
"""
from __future__ import annotations

import uuid

from sqlalchemy import text

from app.services import email as email_svc
from app.services import email_providers
from app.services.email_providers import MemoryProvider
from tests.conftest import auth_header, captured_otp_code, ccavenue_checkout_and_verify, register_phone
from tests.test_admin import _admin, _user


class _Shared:
    def __init__(self, session):
        self._s = session

    def __getattr__(self, name):
        return getattr(self._s, name)

    def close(self):
        pass


def _create_verified_paid_invoice(c, session, monkeypatch, *, display_name: str, price_paise: int = 99900, email_addr: str | None = None, ah: dict | None = None):
    if ah is None:
        ah, _ = _admin(c, session)
    code = f"INV_PLAN_{uuid.uuid4().hex[:6].upper()}"
    r_plan = c.post(
        "/admin/plans",
        headers=ah,
        json={
            "code": code,
            "role": "OWNER",
            "name": "Owner Saver",
            "price_paise": price_paise,
            "duration_days": 30,
            "listing_limit": 2,
        },
    )
    assert r_plan.status_code == 201, r_plan.text

    phone = f"+91677{int(uuid.uuid4().hex[:7], 16) % 10000000:07d}"
    assert c.post("/auth/otp/request", json={"phone": phone}).status_code == 200
    v = c.post(
        "/auth/otp/verify",
        json={"phone": phone, "code": captured_otp_code(phone), "account_type": "OWNER"},
    )
    assert v.status_code == 200, v.text
    uid = v.json()["user_id"]
    uh = auth_header(v.json()["access_token"])

    session.execute(text("UPDATE users SET display_name=:n WHERE id=:u"), {"n": display_name, "u": uid})
    if email_addr:
        session.execute(
            text(
                "INSERT INTO user_emails (user_id, email, verified_at, created_at, updated_at) "
                "VALUES (:u, :e, NOW(), NOW(), NOW()) "
                "ON DUPLICATE KEY UPDATE email=:e, verified_at=NOW()"
            ),
            {"u": uid, "e": email_addr},
        )
    session.flush()

    pay_id = f"CCA_INV_{uuid.uuid4().hex[:10]}"
    co_data, vr = ccavenue_checkout_and_verify(
        c,
        uh,
        {"kind": "owner", "code": code},
        monkeypatch,
        tracking_id=pay_id,
    )
    assert vr["activated"] is True, vr
    inv_row = session.execute(
        text("SELECT id, invoice_number FROM invoices WHERE payment_id=:p"),
        {"p": co_data["payment_id"]},
    ).fetchone()
    assert inv_row is not None
    return ah, uh, uid, co_data["payment_id"], pay_id, int(inv_row[0]), str(inv_row[1])


def test_invoice_template_draft_publish_validation_and_history(client):
    c, session = client
    ah, _ = _admin(c, session)
    non_admin_h, _non_admin_id = _user(c)

    # Unauthenticated & non-admin refused
    assert c.get("/admin/invoice-template").status_code == 401
    assert c.get("/admin/invoice-template", headers=non_admin_h).status_code == 403
    assert c.put("/admin/invoice-template", headers=non_admin_h, json={"brand_name": "X"}).status_code == 403

    # Validation rejections
    assert c.put("/admin/invoice-template", headers=ah, json={"gstin": "BAD"}).status_code == 422
    assert c.put("/admin/invoice-template", headers=ah, json={"accent_color": "red"}).status_code == 422
    assert c.put("/admin/invoice-template", headers=ah, json={"cgst_rate": 30, "sgst_rate": 30}).status_code == 422

    # Save draft without publishing: published stays v1
    r_draft = c.put(
        "/admin/invoice-template",
        headers=ah,
        json={
            "title": "Tax Invoice",
            "brand_name": "RESTAMP DRAFT",
            "legal_name": "Restamp Homes Pvt Ltd",
            "gstin": "33ABCDE1234F1Z5",
            "cgst_rate": 9,
            "sgst_rate": 9,
            "publish": False,
        },
    )
    assert r_draft.status_code == 200, r_draft.text
    state = r_draft.json()
    assert state["published"]["version"] == 1
    assert state["published"]["brand_name"] == "RESTAMP"
    assert state["draft"] is not None and state["draft"]["brand_name"] == "RESTAMP DRAFT"

    # Publish draft -> v2 becomes PUBLISHED, v1 ARCHIVED
    r_pub = c.post("/admin/invoice-template/publish", headers=ah)
    assert r_pub.status_code == 200, r_pub.text
    pub_state = r_pub.json()
    assert pub_state["published"]["version"] == 2
    assert pub_state["published"]["brand_name"] == "RESTAMP DRAFT"
    assert pub_state["draft"] is None
    assert len(pub_state["history"]) >= 2

    # Publishing again when no draft exists conflicts cleanly
    assert c.post("/admin/invoice-template/publish", headers=ah).status_code == 409


def test_gst_inclusive_math_and_historical_invoice_immutability(client, monkeypatch):
    c, session = client
    ah, uh1, uid1, pid1, pay1, inv_id1, inv_no1 = _create_verified_paid_invoice(
        c, session, monkeypatch, display_name="Arjun Verma", price_paise=99900
    )

    # Initial template has blank GSTIN and 9%+9% GST-inclusive split on 99900 paise
    inv1 = c.get(f"/admin/invoices/{inv_id1}", headers=ah).json()
    assert inv1["total_paise"] == 99900
    assert inv1["taxable_paise"] + inv1["cgst_paise"] + inv1["sgst_paise"] == 99900
    assert inv1["is_gst_invoice"] is False
    assert "tax invoice" not in inv1["document_title"].lower()
    assert inv1["template_version"] == 1
    assert inv1["template_snapshot"]["brand_name"] == "RESTAMP"

    # Now Admin updates & publishes v2 template with Tax Invoice title + GSTIN + 6%+6% rates
    r_upd = c.put(
        "/admin/invoice-template",
        headers=ah,
        json={
            "title": "Tax Invoice",
            "brand_name": "RESTAMP PRO",
            "legal_name": "Restamp Pro India Pvt Ltd",
            "gstin": "33ABCDE1234F1Z5",
            "cgst_rate": 6,
            "sgst_rate": 6,
            "publish": True,
        },
    )
    assert r_upd.status_code == 200 and r_upd.json()["published"]["version"] == 2

    # Historical invoice 1 MUST remain completely unchanged!
    inv1_after = c.get(f"/admin/invoices/{inv_id1}", headers=ah).json()
    assert inv1_after["template_version"] == 1
    assert inv1_after["is_gst_invoice"] is False
    assert inv1_after["cgst_rate"] == 9.0 and inv1_after["sgst_rate"] == 9.0
    assert inv1_after["template_snapshot"]["brand_name"] == "RESTAMP"
    pdf1 = c.get(f"/admin/invoices/{inv_id1}/download", headers=ah)
    assert pdf1.status_code == 200 and pdf1.headers["content-type"].startswith("application/pdf")
    assert pdf1.content.startswith(b"%PDF-1.4")
    assert inv_no1.encode("ascii") in pdf1.content
    assert b"RESTAMP PRO" not in pdf1.content

    # New invoice 2 uses v2 published template and computes 6%+6% GST-inclusive
    _, uh2, uid2, pid2, pay2, inv_id2, _inv_no2 = _create_verified_paid_invoice(
        c, session, monkeypatch, display_name="Meera Nair", price_paise=112000, ah=ah
    )
    inv2 = c.get(f"/admin/invoices/{inv_id2}", headers=ah).json()
    assert inv2["template_version"] == 2
    assert inv2["is_gst_invoice"] is True
    assert inv2["document_title"] == "Tax Invoice"
    assert inv2["taxable_paise"] == 100000 and inv2["cgst_paise"] == 6000 and inv2["sgst_paise"] == 6000
    assert inv2["total_paise"] == 112000
    assert inv2["template_snapshot"]["gstin"] == "33ABCDE1234F1Z5"


def test_invoice_search_and_cross_user_isolation(client, monkeypatch):
    c, session = client
    ah, uh1, uid1, pid1, txn1, inv_id1, inv_no1 = _create_verified_paid_invoice(
        c, session, monkeypatch, display_name="Vikram Rao Unique"
    )
    _, uh2, uid2, pid2, txn2, inv_id2, _ = _create_verified_paid_invoice(
        c, session, monkeypatch, display_name="Kavya Sharma Unique", ah=ah
    )

    # Search by User ID
    r_uid = c.get(f"/admin/invoices?user_id={uid1}", headers=ah)
    assert r_uid.status_code == 200, r_uid.text
    s_uid = r_uid.json()
    assert s_uid["total"] == 1 and s_uid["items"][0]["id"] == inv_id1

    # Search by Customer Name
    r_name = c.get("/admin/invoices?customer_name=Kavya+Sharma+Unique", headers=ah)
    assert r_name.status_code == 200, r_name.text
    s_name = r_name.json()
    assert s_name["total"] == 1 and s_name["items"][0]["id"] == inv_id2

    # Search by Transaction ID
    r_txn = c.get(f"/admin/invoices?transaction_id={txn1}", headers=ah)
    assert r_txn.status_code == 200, r_txn.text
    s_txn = r_txn.json()
    assert s_txn["total"] == 1 and s_txn["items"][0]["id"] == inv_id1

    # User PDF download works for own payment and 404s for another user's payment
    assert c.get(f"/payments/{pid1}/invoice/download", headers=uh1).status_code == 200
    assert c.get(f"/payments/{pid2}/invoice/download", headers=uh1).status_code == 404
    assert c.get(f"/payments/{pid2}/invoice", headers=uh1).status_code == 404


def test_invoice_email_delivery_attaches_pdf_and_audits(client, monkeypatch):
    c, session = client
    mem = MemoryProvider()
    email_providers.set_provider_for_tests(mem)
    try:
        ah, _uh, uid, _pid, _txn, inv_id, inv_no = _create_verified_paid_invoice(
            c, session, monkeypatch, display_name="Priya Iyer", email_addr="priya@example.com"
        )
        # Clear any welcome/payment emails first so we inspect the invoice email cleanly
        email_svc.process_outbox(session_factory=lambda: _Shared(session))
        mem.sent.clear()

        r_deliv = c.post(f"/admin/invoices/{inv_id}/deliver", headers=ah)
        assert r_deliv.status_code == 200, r_deliv.text
        d_data = r_deliv.json()
        assert d_data["status"] == "QUEUED" and d_data["recipient_email"] == "priya@example.com"

        res = email_svc.process_outbox(session_factory=lambda: _Shared(session))
        assert res["sent"] == 1
        assert len(mem.sent) == 1
        msg, _key = mem.sent[0]
        assert msg.to == "priya@example.com"
        assert len(msg.attachments) == 1
        att = msg.attachments[0]
        assert att.filename == f"{inv_no}.pdf"
        assert att.content_type == "application/pdf"
        assert att.data.startswith(b"%PDF-1.4")

        detail = c.get(f"/admin/invoices/{inv_id}", headers=ah).json()
        assert detail["deliveries"][0]["status"] == "SENT"
        assert detail["deliveries"][0]["provider_message_id"] is not None

        audit_count = session.execute(
            text("SELECT COUNT(*) FROM audit_logs WHERE action='INVOICE_DELIVERY_QUEUED' AND entity=:e"),
            {"e": f"invoice:{inv_id}"},
        ).scalar()
        assert audit_count >= 1
    finally:
        email_providers.set_provider_for_tests(None)


def test_ccavenue_success_creates_invoice_while_failed_and_initiated_create_none(client, monkeypatch):
    from app.config import settings
    from app.services import cca_avenue as cca_svc
    from tests.test_cca_avenue_payments import (
        ACCESS_CODE,
        CANCEL_URL,
        MERCHANT_ID,
        REDIRECT_URL,
        STATUS_ACCESS_CODE,
        STATUS_WORKING_KEY,
        WORKING_KEY,
        FakeCCAvenueStatusAPI,
        _enc_browser_resp,
    )

    c, session = client
    ah, _ = _admin(c, session)
    code = f"INV_CCA_{uuid.uuid4().hex[:6].upper()}"
    assert c.post(
        "/admin/plans",
        headers=ah,
        json={"code": code, "role": "OWNER", "name": "CCA Owner", "price_paise": 79900, "duration_days": 30, "listing_limit": 2},
    ).status_code == 201

    phone = f"+91679{int(uuid.uuid4().hex[:7], 16) % 10000000:07d}"
    assert c.post("/auth/otp/request", json={"phone": phone}).status_code == 200
    v = c.post("/auth/otp/verify", json={"phone": phone, "code": captured_otp_code(phone), "account_type": "OWNER"})
    uh = auth_header(v.json()["access_token"])

    monkeypatch.setattr(settings, "CCAVENUE_ENABLED", True)
    monkeypatch.setattr(settings, "CCAVENUE_SANDBOX", True)
    monkeypatch.setattr(settings, "CCAVENUE_MERCHANT_ID", MERCHANT_ID)
    monkeypatch.setattr(settings, "CCAVENUE_ACCESS_CODE", ACCESS_CODE)
    monkeypatch.setattr(settings, "CCAVENUE_WORKING_KEY", WORKING_KEY)
    monkeypatch.setattr(settings, "CCAVENUE_STATUS_API_ACCESS_CODE", STATUS_ACCESS_CODE)
    monkeypatch.setattr(settings, "CCAVENUE_STATUS_API_WORKING_KEY", STATUS_WORKING_KEY)
    monkeypatch.setattr(settings, "CCAVENUE_REDIRECT_URL", REDIRECT_URL)
    monkeypatch.setattr(settings, "CCAVENUE_CANCEL_URL", CANCEL_URL)
    monkeypatch.setattr(settings, "CCAVENUE_TRANSACTION_URL", "")
    monkeypatch.setattr(settings, "CCAVENUE_STATUS_API_URL", "")
    monkeypatch.setattr(settings, "CCAVENUE_API_VERSION", "1.2")
    monkeypatch.setattr(settings, "CCAVENUE_RETURN_ALLOWLIST", "https://restamp.in")
    monkeypatch.setattr(settings, "CCAVENUE_DEFAULT_RETURN_URL", "")
    monkeypatch.setattr(settings, "CCAVENUE_WEBHOOK_RPM_PER_IP", 60)
    monkeypatch.setattr(settings, "DEMO_PAYMENT_ENABLED", "0")

    fake_ccav = FakeCCAvenueStatusAPI()
    monkeypatch.setattr(cca_svc, "_client", lambda: fake_ccav)

    co = c.post("/payments/cca-avenue/checkout", headers=uh, json={"kind": "owner", "code": code})
    assert co.status_code == 200, co.text
    pay_id = int(co.json()["payment_id"])
    order_id = str(co.json()["order_id"])

    # Pending (INITIATED) payment MUST NOT have an invoice
    assert session.execute(text("SELECT COUNT(*) FROM invoices WHERE payment_id=:p"), {"p": pay_id}).scalar() == 0
    assert c.get(f"/payments/{pay_id}/invoice", headers=uh).status_code == 409

    # Failed payment MUST NOT generate an invoice
    co2 = c.post("/payments/cca-avenue/checkout", headers=uh, json={"kind": "owner", "code": code})
    fail_pay_id = int(co2.json()["payment_id"])
    fail_order_id = str(co2.json()["order_id"])
    fake_ccav.orders[fail_order_id] = {
        "order_no": fail_order_id,
        "order_status": "Failure",
        "order_amt": "799.00",
        "order_currncy": "INR",
    }
    cb_fail = c.post(
        "/payments/cca-avenue/verify",
        headers=uh,
        json={"enc_resp": _enc_browser_resp(fail_order_id, "Failure")},
    )
    assert cb_fail.status_code == 200 and cb_fail.json()["status"] == "FAILED", cb_fail.text
    assert session.execute(text("SELECT COUNT(*) FROM invoices WHERE payment_id=:p"), {"p": fail_pay_id}).scalar() == 0
    assert c.get(f"/payments/{fail_pay_id}/invoice", headers=uh).status_code == 409

    # Verified CCAvenue SUCCESS payment generates exactly ONE immutable invoice
    fake_ccav.orders[order_id] = {
        "order_no": order_id,
        "order_status": "Success",
        "reference_no": "315099887766",
        "order_amt": "799.00",
        "order_currncy": "INR",
    }
    cb_ok = c.post(
        "/payments/cca-avenue/verify",
        headers=uh,
        json={"enc_resp": _enc_browser_resp(order_id, "Success", "315099887766")},
    )
    assert cb_ok.status_code == 200 and cb_ok.json()["activated"] is True, cb_ok.text
    assert session.execute(text("SELECT COUNT(*) FROM invoices WHERE payment_id=:p"), {"p": pay_id}).scalar() == 1
    inv_row = session.execute(
        text("SELECT total_paise, taxable_paise, cgst_paise, sgst_paise, transaction_id FROM invoices WHERE payment_id=:p"),
        {"p": pay_id},
    ).fetchone()
    assert int(inv_row[0]) == 79900
    assert int(inv_row[1]) + int(inv_row[2]) + int(inv_row[3]) == 79900
    assert str(inv_row[4]) == "315099887766"


def test_role_specific_payment_history_and_cross_role_invoice_isolation(client, monkeypatch):
    c, session = client
    ah, _ = _admin(c, session)

    buyer_code = f"BUY_INV_{uuid.uuid4().hex[:6].upper()}"
    owner_code = f"OWN_INV_{uuid.uuid4().hex[:6].upper()}"
    assert c.post(
        "/admin/plans",
        headers=ah,
        json={"code": buyer_code, "role": "BUYER", "name": "Buyer Plus Test", "price_paise": 149900, "duration_days": 30, "lead_limit": 10},
    ).status_code == 201
    assert c.post(
        "/admin/plans",
        headers=ah,
        json={"code": owner_code, "role": "OWNER", "name": "Owner Plus Test", "price_paise": 99900, "duration_days": 30, "listing_limit": 3},
    ).status_code == 201

    phone = f"+91680{int(uuid.uuid4().hex[:7], 16) % 10000000:07d}"
    assert c.post("/auth/otp/request", json={"phone": phone}).status_code == 200
    v = c.post("/auth/otp/verify", json={"phone": phone, "code": captured_otp_code(phone), "account_type": "OWNER"})
    assert v.status_code == 200, v.text
    uid = v.json()["user_id"]
    uh = auth_header(v.json()["access_token"])

    # Purchase one OWNER plan and one BUYER plan for the same dual-role user
    owner_co, owner_vr = ccavenue_checkout_and_verify(
        c, uh, {"kind": "owner", "code": owner_code}, monkeypatch, tracking_id=f"CCA_O_{uuid.uuid4().hex[:8]}"
    )
    assert owner_vr["activated"] is True
    owner_pid = int(owner_co["payment_id"])

    buyer_co, buyer_vr = ccavenue_checkout_and_verify(
        c, uh, {"kind": "buyer", "code": buyer_code}, monkeypatch, tracking_id=f"CCA_B_{uuid.uuid4().hex[:8]}"
    )
    assert buyer_vr["activated"] is True
    buyer_pid = int(buyer_co["payment_id"])

    # Insert one legacy payment with unknown role (no plan_id, no checkout_metadata.kind)
    session.execute(
        text(
            "INSERT INTO payments (user_id, provider, amount_paise, currency, status, idempotency_key, created_at) "
            "VALUES (:u, 'cca_avenue', 50000, 'INR', 'FAILED', :k, NOW())"
        ),
        {"u": uid, "k": f"legacy-{uuid.uuid4().hex[:8]}"},
    )
    session.flush()

    # Role-filtered histories are strictly isolated and exclude unknown-role rows
    r_buyer_hist = c.get("/payments/history?role=BUYER", headers=uh)
    assert r_buyer_hist.status_code == 200, r_buyer_hist.text
    b_items = r_buyer_hist.json()["items"]
    assert [i["payment_id"] for i in b_items] == [buyer_pid]
    assert b_items[0]["plan_role"] == "BUYER"
    assert b_items[0]["invoice_id"] is not None
    assert b_items[0]["invoice_number"] is not None

    r_owner_hist = c.get("/payments/history?role=OWNER", headers=uh)
    assert r_owner_hist.status_code == 200, r_owner_hist.text
    o_items = r_owner_hist.json()["items"]
    assert [i["payment_id"] for i in o_items] == [owner_pid]
    assert o_items[0]["plan_role"] == "OWNER"
    assert o_items[0]["invoice_id"] is not None

    # Unfiltered history still includes the unknown-role row with plan_role=None (never guessed)
    all_items = c.get("/payments/history", headers=uh).json()["items"]
    legacy = [i for i in all_items if i["payment_id"] not in (buyer_pid, owner_pid)]
    assert len(legacy) == 1 and legacy[0]["plan_role"] is None

    # Cross-role invoice & PDF access is rejected with 404
    assert c.get(f"/payments/{owner_pid}/invoice?role=BUYER", headers=uh).status_code == 404
    assert c.get(f"/payments/{owner_pid}/invoice/download?role=BUYER", headers=uh).status_code == 404
    assert c.get(f"/payments/{buyer_pid}/invoice?role=OWNER", headers=uh).status_code == 404
    assert c.get(f"/payments/{buyer_pid}/invoice/download?role=OWNER", headers=uh).status_code == 404

    # Matching role succeeds and includes Admin template snapshot + plan_role
    inv_b = c.get(f"/payments/{buyer_pid}/invoice?role=BUYER", headers=uh)
    assert inv_b.status_code == 200, inv_b.text
    b_data = inv_b.json()
    assert b_data["plan_role"] == "BUYER"
    assert isinstance(b_data["template_snapshot"], dict)
    assert b_data["amount_paise"] == 149900
    pdf_b = c.get(f"/payments/{buyer_pid}/invoice/download?role=BUYER", headers=uh)
    assert pdf_b.status_code == 200 and b"Account Role: Buyer" in pdf_b.content


def test_automatic_invoice_email_on_verified_payment_and_idempotency(client, monkeypatch):
    from app.config import settings
    from app.services import cca_avenue as cca_svc
    from tests.test_cca_avenue_payments import (
        ACCESS_CODE,
        CANCEL_URL,
        MERCHANT_ID,
        REDIRECT_URL,
        STATUS_ACCESS_CODE,
        STATUS_WORKING_KEY,
        WORKING_KEY,
        FakeCCAvenueStatusAPI,
        _enc_browser_resp,
    )

    c, session = client
    mem = MemoryProvider()
    email_providers.set_provider_for_tests(mem)
    try:
        ah, _ = _admin(c, session)
        code = f"AUTO_INV_{uuid.uuid4().hex[:6].upper()}"
        assert c.post(
            "/admin/plans",
            headers=ah,
            json={"code": code, "role": "BUYER", "name": "Buyer Pro Auto", "price_paise": 249900, "duration_days": 30, "lead_limit": 25},
        ).status_code == 201

        phone = f"+91681{int(uuid.uuid4().hex[:7], 16) % 10000000:07d}"
        assert c.post("/auth/otp/request", json={"phone": phone}).status_code == 200
        v = c.post("/auth/otp/verify", json={"phone": phone, "code": captured_otp_code(phone), "account_type": "BUYER"})
        uid = v.json()["user_id"]
        uh = auth_header(v.json()["access_token"])
        session.execute(
            text(
                "INSERT INTO user_emails (user_id, email, verified_at, created_at, updated_at) "
                "VALUES (:u, 'buyer.auto@example.com', NOW(), NOW(), NOW()) "
                "ON DUPLICATE KEY UPDATE email='buyer.auto@example.com', verified_at=NOW()"
            ),
            {"u": uid},
        )
        session.flush()

        monkeypatch.setattr(settings, "CCAVENUE_ENABLED", True)
        monkeypatch.setattr(settings, "CCAVENUE_SANDBOX", True)
        monkeypatch.setattr(settings, "CCAVENUE_MERCHANT_ID", MERCHANT_ID)
        monkeypatch.setattr(settings, "CCAVENUE_ACCESS_CODE", ACCESS_CODE)
        monkeypatch.setattr(settings, "CCAVENUE_WORKING_KEY", WORKING_KEY)
        monkeypatch.setattr(settings, "CCAVENUE_STATUS_API_ACCESS_CODE", STATUS_ACCESS_CODE)
        monkeypatch.setattr(settings, "CCAVENUE_STATUS_API_WORKING_KEY", STATUS_WORKING_KEY)
        monkeypatch.setattr(settings, "CCAVENUE_REDIRECT_URL", REDIRECT_URL)
        monkeypatch.setattr(settings, "CCAVENUE_CANCEL_URL", CANCEL_URL)
        monkeypatch.setattr(settings, "CCAVENUE_TRANSACTION_URL", "")
        monkeypatch.setattr(settings, "CCAVENUE_STATUS_API_URL", "")
        monkeypatch.setattr(settings, "CCAVENUE_API_VERSION", "1.2")
        monkeypatch.setattr(settings, "CCAVENUE_RETURN_ALLOWLIST", "https://restamp.in")
        monkeypatch.setattr(settings, "CCAVENUE_DEFAULT_RETURN_URL", "")
        monkeypatch.setattr(settings, "CCAVENUE_WEBHOOK_RPM_PER_IP", 60)
        monkeypatch.setattr(settings, "DEMO_PAYMENT_ENABLED", "0")

        fake_ccav = FakeCCAvenueStatusAPI()
        monkeypatch.setattr(cca_svc, "_client", lambda: fake_ccav)

        co = c.post("/payments/cca-avenue/checkout", headers=uh, json={"kind": "buyer", "code": code})
        assert co.status_code == 200, co.text
        pay_id = int(co.json()["payment_id"])
        order_id = str(co.json()["order_id"])
        fake_ccav.orders[order_id] = {
            "order_no": order_id,
            "order_status": "Success",
            "reference_no": "AUTO_REF_998877",
            "order_amt": "2499.00",
            "order_currncy": "INR",
        }
        enc = _enc_browser_resp(order_id, "Success", "AUTO_REF_998877")

        # First verify creates invoice & queues 1 automatic INVOICE_DELIVERY email
        r1 = c.post("/payments/cca-avenue/verify", headers=uh, json={"enc_resp": enc})
        assert r1.status_code == 200 and r1.json()["activated"] is True, r1.text

        # Duplicate verify must NOT create duplicate invoice or duplicate email
        r2 = c.post("/payments/cca-avenue/verify", headers=uh, json={"enc_resp": enc})
        assert r2.status_code == 200, r2.text

        assert session.execute(text("SELECT COUNT(*) FROM invoices WHERE payment_id=:p"), {"p": pay_id}).scalar() == 1
        inv_id, inv_no = session.execute(
            text("SELECT id, invoice_number FROM invoices WHERE payment_id=:p"), {"p": pay_id}
        ).fetchone()
        outbox_cnt = session.execute(
            text("SELECT COUNT(*) FROM email_outbox WHERE user_id=:u AND template='INVOICE_DELIVERY'"),
            {"u": uid},
        ).scalar()
        assert outbox_cnt == 1

        res = email_svc.process_outbox(session_factory=lambda: _Shared(session))
        assert res["sent"] >= 1
        invoice_msgs = [m for m, _k in mem.sent if len(m.attachments) == 1]
        assert len(invoice_msgs) == 1
        msg = invoice_msgs[0]
        assert msg.to == "buyer.auto@example.com"
        assert "Buyer" in msg.text
        assert "Buyer Pro Auto" in msg.text
        assert inv_no in msg.text
        assert "AUTO_REF_998877" in msg.text
        assert msg.attachments[0].filename == f"{inv_no}.pdf"
        assert msg.attachments[0].data.startswith(b"%PDF-1.4")

        detail = c.get(f"/admin/invoices/{inv_id}", headers=ah).json()
        assert any(d["status"] == "SENT" for d in detail["deliveries"])
    finally:
        email_providers.set_provider_for_tests(None)


def test_disabled_email_does_not_break_payment_or_invoice(client, monkeypatch):
    class _Disabled:
        enabled = False
        name = "disabled"

    c, session = client
    email_providers.set_provider_for_tests(_Disabled())
    try:
        _ah, uh, _uid, pid, _txn, inv_id, _inv_no = _create_verified_paid_invoice(
            c, session, monkeypatch, display_name="No SMTP User", email_addr="nosmtp@example.com"
        )
        assert inv_id > 0
        assert c.get(f"/payments/{pid}/invoice?role=OWNER", headers=uh).status_code == 200
        assert c.get(f"/payments/{pid}/invoice/download?role=OWNER", headers=uh).status_code == 200
    finally:
        email_providers.set_provider_for_tests(None)


def test_email_outbox_payload_wipe_and_invoice_recovery(client, monkeypatch):
    from datetime import datetime, timezone
    import json as _json
    from app.models import EmailOutbox
    from app.services.email_providers import EmailSendError

    class _FailOnceRecipient:
        enabled = True
        name = "fail_recipient"

        def send(self, message, key):
            raise EmailSendError("recipient")

    c, session = client
    mem = MemoryProvider()
    email_providers.set_provider_for_tests(mem)
    try:
        ah, _uh, uid, pid, _txn, inv_id, inv_no = _create_verified_paid_invoice(
            c, session, monkeypatch, display_name="Payload Check", email_addr="payload.check@example.com"
        )

        # 1. VERIFICATION payload MUST be wiped to SQL NULL once SENT (privacy policy)
        v_key = f"verify-test-{uuid.uuid4().hex[:8]}"
        v_row = EmailOutbox(
            user_id=uid,
            notification_id=None,
            category="VERIFICATION",
            template="VERIFY_EMAIL",
            to_email="payload.check@example.com",
            payload={"code_enc": "secret-ciphertext"},
            dedupe_key=v_key,
            status="PENDING",
            attempts=0,
            next_attempt_at=datetime.now(timezone.utc).replace(tzinfo=None),
            created_at=datetime.now(timezone.utc).replace(tzinfo=None),
        )
        session.add(v_row)
        session.flush()
        v_id = int(v_row.id)

        email_svc.process_outbox(session_factory=lambda: _Shared(session))

        v_payload = session.execute(
            text("SELECT payload FROM email_outbox WHERE id=:i"), {"i": v_id}
        ).scalar()
        assert v_payload is None, "VERIFICATION payload must be wiped to NULL once final"

        # 2. Successful INVOICE_DELIVERY MUST retain payload metadata
        inv_outbox = session.execute(
            text(
                "SELECT id, status, payload FROM email_outbox "
                "WHERE user_id=:u AND template='INVOICE_DELIVERY' ORDER BY id DESC LIMIT 1"
            ),
            {"u": uid},
        ).fetchone()
        assert inv_outbox is not None and inv_outbox[1] == "SENT"
        retained = _json.loads(inv_outbox[2]) if isinstance(inv_outbox[2], str) else inv_outbox[2]
        assert isinstance(retained, dict)
        assert int(retained["invoice_id"]) == inv_id
        assert retained.get("delivery_id") is not None
        assert inv_no in str(retained.get("message") or "")
        assert retained.get("target") in ("OWNER_PAYMENTS", "BUYER_PLANS", "ACCOUNT")

        # 3. Failed INVOICE_DELIVERY retains payload metadata & recovery succeeds without duplicate invoice
        email_providers.set_provider_for_tests(_FailOnceRecipient())
        r_fail = c.post(f"/admin/invoices/{inv_id}/deliver", headers=ah)
        assert r_fail.status_code == 200, r_fail.text
        fail_outbox_id = int(r_fail.json()["email_outbox_id"])
        email_svc.process_outbox(session_factory=lambda: _Shared(session))

        fail_row = session.execute(
            text("SELECT status, payload FROM email_outbox WHERE id=:i"), {"i": fail_outbox_id}
        ).fetchone()
        assert fail_row[0] == "FAILED"
        fail_payload = _json.loads(fail_row[1]) if isinstance(fail_row[1], str) else fail_row[1]
        assert isinstance(fail_payload, dict) and int(fail_payload["invoice_id"]) == inv_id

        # Recover via admin redelivery using healthy provider -> still exactly ONE invoice
        email_providers.set_provider_for_tests(mem)
        mem.sent.clear()
        r_retry = c.post(f"/admin/invoices/{inv_id}/deliver", headers=ah)
        assert r_retry.status_code == 200, r_retry.text
        email_svc.process_outbox(session_factory=lambda: _Shared(session))
        assert len([m for m, _k in mem.sent if len(m.attachments) == 1]) == 1
        assert session.execute(text("SELECT COUNT(*) FROM invoices WHERE payment_id=:p"), {"p": pid}).scalar() == 1
    finally:
        email_providers.set_provider_for_tests(None)
