"""Regression tests for CCAvenue cancellation verification & Status API granularity.

Covers:
- Valid decrypted Aborted / Cancelled callbacks paired with S2S 51313 / 51308 no-record responses
- Merchant ID, order ID, amount, currency, and user ownership checks on cancellation callbacks
- S2S SUCCESS / PENDING / AWAITED overriding browser cancellation hints
- Error 51313 / 51308 without valid cancellation evidence remaining INITIATED
- Duplicate cancellation idempotency & immunity of already-SUCCESS payments
- Zero subscription / role / PIN activation on cancellation
- GET /payments/cca-avenue/status distinguishing INITIATED, PENDING, AWAITED, SUCCESS, FAILED, CANCELLED, ABORTED

All tests run against the local disposable test DB in rolled-back transactions with mocked gateway HTTP.
"""
from __future__ import annotations

import uuid
from urllib.parse import urlencode

import pytest
from sqlalchemy import text

from app.config import settings
from app.models import Payment, Plan
from app.services import cca_avenue as cca
from tests.test_cca_avenue_payments import (  # noqa: F401
    MERCHANT_ID,
    WORKING_KEY,
    FakeCCAvenueStatusAPI,
    _FakeResp,
    _user,
    ccavenue_cfg,
)

RESULT_URL = "https://restamp.in/payments/cca-avenue/result"


def _enc_cancel_resp(
    order_id: str,
    *,
    order_status: str = "Aborted",
    amount: str = "1499.00",
    currency: str = "INR",
    merchant_id: str | None = MERCHANT_ID,
    tracking_id: str = "",
    key: str = WORKING_KEY,
) -> str:
    fields = {
        "order_id": order_id,
        "order_status": order_status,
        "amount": amount,
        "currency": currency,
    }
    if merchant_id is not None:
        fields["merchant_id"] = merchant_id
    if tracking_id:
        fields["tracking_id"] = tracking_id
    return cca.encrypt(urlencode(fields), key)


class _NoRecordGateway:
    def __init__(self, error_code: str = "51313"):
        self.error_code = error_code
        self.calls: list[dict] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, data=None):
        self.calls.append(dict(data or {}))
        return _FakeResp(
            200, f"status=1&enc_response=No+record+found&enc_error_code={self.error_code}"
        )


def _checkout(c, h, kind="buyer", code="RESTAMP_BUYER_PLUS") -> dict:
    r = c.post(
        "/payments/cca-avenue/checkout",
        json={"kind": kind, "code": code, "return_url": RESULT_URL},
        headers=h,
    )
    assert r.status_code == 200, r.text
    return r.json()


def _payment_status(session, order_id: str) -> str:
    return session.execute(
        text("SELECT status FROM payments WHERE provider_order_id=:o"), {"o": order_id}
    ).scalar()


@pytest.mark.parametrize("error_code", ["51313", "51308"])
@pytest.mark.parametrize(
    ("raw_cancel_status", "expected_gateway_status"),
    [("Aborted", "ABORTED"), ("Cancelled", "CANCELLED")],
)
def test_valid_cancel_callback_with_s2s_no_record_transitions_terminal(
    client, ccavenue_cfg, monkeypatch, error_code, raw_cancel_status, expected_gateway_status
):
    c, session = client
    owner_plan = Plan(
        code=f"TEST_CANCEL_OWNER_{uuid.uuid4().hex[:6]}",
        name="Owner Cancel Test",
        price_paise=99900,
        duration_days=30,
        status="ACTIVE",
        role="OWNER",
        listing_limit=3,
        visible=True,
    )
    session.add(owner_plan)
    session.flush()
    tok, h = _user(c)
    order_id = _checkout(c, h, kind="owner", code=owner_plan.code)["order_id"]
    row = session.query(Payment).filter(Payment.provider_order_id == order_id).one()
    amt_str = f"{row.amount_paise / 100:.2f}"

    gw = _NoRecordGateway(error_code=error_code)
    monkeypatch.setattr(cca, "_client", lambda: gw)

    enc = _enc_cancel_resp(order_id, order_status=raw_cancel_status, amount=amt_str)
    r = c.post("/payments/cca-avenue/cancel", data={"encResp": enc}, follow_redirects=False)
    assert r.status_code == 303
    assert "result=pending" not in r.headers["location"]
    assert _payment_status(session, order_id) == "FAILED"

    st = c.get("/payments/cca-avenue/status", params={"order_id": order_id}, headers=h)
    assert st.status_code == 200
    body = st.json()
    assert body["status"] == "FAILED"
    assert body["gateway_status"] == expected_gateway_status
    assert body["order_status"] == raw_cancel_status
    assert body["activated"] is False

    # No subscription or OWNER role granted on cancellation
    assert session.execute(
        text("SELECT COUNT(*) FROM subscriptions WHERE user_id=:u"), {"u": tok["user_id"]}
    ).scalar() == 0
    roles = {
        r[0]
        for r in session.execute(
            text("SELECT role FROM user_roles WHERE user_id=:u"),
            {"u": tok["user_id"]},
        ).fetchall()
    }
    assert "OWNER" not in roles
    me = c.get("/auth/me", headers=h).json()
    assert "OWNER" not in me.get("available_roles", [])


def test_invalid_encrypted_cancel_callback_does_not_fail_payment(client, ccavenue_cfg, monkeypatch):
    c, session = client
    _, h = _user(c)
    order_id = _checkout(c, h)["order_id"]
    monkeypatch.setattr(cca, "_client", lambda: _NoRecordGateway("51313"))

    bad_enc = _enc_cancel_resp(order_id, order_status="Aborted", key="WRONG_KEY_" + "0" * 22)
    r = c.post(
        "/payments/cca-avenue/cancel",
        data={"encResp": bad_enc, "orderNo": order_id},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert "result=pending" in r.headers["location"]
    assert _payment_status(session, order_id) == "INITIATED"


def test_wrong_merchant_or_amount_or_currency_or_order_does_not_cancel(client, ccavenue_cfg, monkeypatch):
    c, session = client
    _, h = _user(c)
    order_id = _checkout(c, h)["order_id"]
    monkeypatch.setattr(cca, "_client", lambda: _NoRecordGateway("51313"))

    # Wrong merchant_id
    enc_bad_mid = _enc_cancel_resp(order_id, order_status="Cancelled", merchant_id="9999")
    r_mid = c.post("/payments/cca-avenue/cancel", data={"encResp": enc_bad_mid}, follow_redirects=False)
    assert r_mid.status_code == 303
    assert "result=pending" in r_mid.headers["location"]
    assert _payment_status(session, order_id) == "INITIATED"

    # Wrong amount
    enc_bad_amt = _enc_cancel_resp(order_id, order_status="Cancelled", amount="1.00")
    r_amt = c.post("/payments/cca-avenue/cancel", data={"encResp": enc_bad_amt}, follow_redirects=False)
    assert r_amt.status_code == 303
    assert _payment_status(session, order_id) == "INITIATED"

    # Wrong currency
    enc_bad_cur = _enc_cancel_resp(order_id, order_status="Aborted", currency="USD")
    r_cur = c.post("/payments/cca-avenue/cancel", data={"encResp": enc_bad_cur}, follow_redirects=False)
    assert r_cur.status_code == 303
    assert _payment_status(session, order_id) == "INITIATED"

    # Wrong order_id inside validator unit check
    row = session.query(Payment).filter(Payment.provider_order_id == order_id).one()
    assert (
        cca._validate_cancellation_callback(
            row,
            {"order_id": "RST_OTHER_999", "order_status": "Aborted", "amount": "1499.00", "currency": "INR"},
        )
        is None
    )


def test_wrong_user_ownership_rejected_and_client_param_cannot_cancel(client, ccavenue_cfg, monkeypatch):
    c, session = client
    _, h_owner = _user(c)
    _, h_other = _user(c)
    order_id = _checkout(c, h_owner)["order_id"]
    monkeypatch.setattr(cca, "_client", lambda: _NoRecordGateway("51313"))

    # Another user cannot read status or verify with someone else's cancellation encResp
    enc_cancel = _enc_cancel_resp(order_id, order_status="Cancelled")
    assert c.post("/payments/cca-avenue/verify", json={"enc_resp": enc_cancel}, headers=h_other).status_code == 404
    assert c.get("/payments/cca-avenue/status", params={"order_id": order_id}, headers=h_other).status_code == 404
    assert _payment_status(session, order_id) == "INITIATED"

    # Client-supplied status/cancelled parameters alone have zero effect on status endpoint
    st = c.get(
        "/payments/cca-avenue/status",
        params={"order_id": order_id, "cancelled": "true", "status": "CANCELLED"},
        headers=h_owner,
    )
    assert st.status_code == 200
    assert st.json()["status"] == "INITIATED"
    assert _payment_status(session, order_id) == "INITIATED"


def test_s2s_success_overrides_browser_cancellation_callback(client, ccavenue_cfg, monkeypatch):
    c, session = client
    tok, h = _user(c)
    co = _checkout(c, h)
    order_id = co["order_id"]
    fake = FakeCCAvenueStatusAPI()
    fake.orders[order_id] = {
        "order_no": order_id,
        "reference_no": "REF_S2S_WIN_1",
        "order_status": "Successful",
        "order_amt": 1499.0,
        "order_currncy": "INR",
    }
    monkeypatch.setattr(cca, "_client", lambda: fake)

    enc = _enc_cancel_resp(order_id, order_status="Cancelled")
    r = c.post("/payments/cca-avenue/cancel", data={"encResp": enc}, follow_redirects=False)
    assert r.status_code == 303
    assert _payment_status(session, order_id) == "SUCCESS"
    st = c.get("/payments/cca-avenue/status", params={"order_id": order_id}, headers=h).json()
    assert st["status"] == "SUCCESS"
    assert st["gateway_status"] == "SUCCESS"
    assert st["activated"] is True
    assert session.execute(
        text("SELECT COUNT(*) FROM subscriptions WHERE user_id=:u"), {"u": tok["user_id"]}
    ).scalar() == 1


@pytest.mark.parametrize(
    ("s2s_order_status", "expected_gateway_status"),
    [("Pending", "PENDING"), ("Awaited", "AWAITED")],
)
def test_s2s_pending_or_awaited_preserved_despite_cancel_callback(
    client, ccavenue_cfg, monkeypatch, s2s_order_status, expected_gateway_status
):
    c, session = client
    _, h = _user(c)
    order_id = _checkout(c, h)["order_id"]
    fake = FakeCCAvenueStatusAPI()
    fake.orders[order_id] = {
        "order_no": order_id,
        "reference_no": "REF_PEND_1",
        "order_status": s2s_order_status,
        "order_amt": 1499.0,
        "order_currncy": "INR",
    }
    monkeypatch.setattr(cca, "_client", lambda: fake)

    enc = _enc_cancel_resp(order_id, order_status="Aborted")
    r = c.post("/payments/cca-avenue/cancel", data={"encResp": enc}, follow_redirects=False)
    assert r.status_code == 303
    assert "result=pending" in r.headers["location"]
    assert _payment_status(session, order_id) == "INITIATED"

    st = c.get("/payments/cca-avenue/status", params={"order_id": order_id}, headers=h).json()
    assert st["status"] == "INITIATED"
    assert st["gateway_status"] == expected_gateway_status
    assert st["order_status"] == s2s_order_status
    assert st["activated"] is False


@pytest.mark.parametrize("error_code", ["51313", "51308"])
def test_no_record_without_cancellation_evidence_remains_initiated(client, ccavenue_cfg, monkeypatch, error_code):
    c, session = client
    _, h = _user(c)
    order_id = _checkout(c, h)["order_id"]
    monkeypatch.setattr(cca, "_client", lambda: _NoRecordGateway(error_code))

    # Plain orderNo without decrypted encResp + /callback Success hint must NOT fail payment
    r1 = c.post("/payments/cca-avenue/cancel", data={"orderNo": order_id}, follow_redirects=False)
    assert r1.status_code == 303 and "result=pending" in r1.headers["location"]
    assert _payment_status(session, order_id) == "INITIATED"

    st = c.get("/payments/cca-avenue/status", params={"order_id": order_id}, headers=h).json()
    assert st["status"] == "INITIATED"
    assert st["gateway_status"] == "INITIATED"
    assert st["activated"] is False


def test_duplicate_cancellation_idempotent_and_cannot_downgrade_success(client, ccavenue_cfg, monkeypatch):
    c, session = client
    tok, h = _user(c)
    order_1 = _checkout(c, h)["order_id"]
    monkeypatch.setattr(cca, "_client", lambda: _NoRecordGateway("51313"))

    enc_1 = _enc_cancel_resp(order_1, order_status="Cancelled")
    assert c.post("/payments/cca-avenue/cancel", data={"encResp": enc_1}, follow_redirects=False).status_code == 303
    assert c.post("/payments/cca-avenue/cancel", data={"encResp": enc_1}, follow_redirects=False).status_code == 303
    st_1 = c.get("/payments/cca-avenue/status", params={"order_id": order_1}, headers=h).json()
    assert st_1["status"] == "FAILED"
    assert st_1["gateway_status"] == "CANCELLED"
    assert st_1["activated"] is False

    # Already-SUCCESS payment must never downgrade on subsequent cancellation callback
    order_2 = _checkout(c, h)["order_id"]
    fake = FakeCCAvenueStatusAPI()
    fake.orders[order_2] = {
        "order_no": order_2,
        "reference_no": "REF_OK_2",
        "order_status": "Successful",
        "order_amt": 1499.0,
        "order_currncy": "INR",
    }
    monkeypatch.setattr(cca, "_client", lambda: fake)
    assert (
        c.post(
            "/payments/cca-avenue/callback",
            data={"encResp": _enc_cancel_resp(order_2, order_status="Success", tracking_id="REF_OK_2")},
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert _payment_status(session, order_2) == "SUCCESS"

    monkeypatch.setattr(cca, "_client", lambda: _NoRecordGateway("51313"))
    assert (
        c.post(
            "/payments/cca-avenue/cancel",
            data={"encResp": _enc_cancel_resp(order_2, order_status="Aborted")},
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert _payment_status(session, order_2) == "SUCCESS"
    st_2 = c.get("/payments/cca-avenue/status", params={"order_id": order_2}, headers=h).json()
    assert st_2["status"] == "SUCCESS"
    assert st_2["gateway_status"] == "SUCCESS"
    assert st_2["activated"] is True
    assert session.execute(
        text("SELECT COUNT(*) FROM subscriptions WHERE user_id=:u"), {"u": tok["user_id"]}
    ).scalar() == 1
