"""Phase 2 integration tests for CCAvenue checkout, S2S verification, and DEN webhooks.

All tests run against the local disposable ``restamp_test`` database inside
rolled-back transactions, with ``cca_avenue._client`` patched to an in-memory
fake ``DoWebTrans`` server. Nothing contacts the real CCAvenue gateway.
"""
from __future__ import annotations

import json
import logging
import uuid
from urllib.parse import parse_qsl, urlencode

import httpx
import pytest
from sqlalchemy import text

from app.config import settings
from app.models import Plan
from app.services import cca_avenue
from tests.conftest import auth_header, make_postcode, register_master_group, register_phone

MERCHANT_ID = "2954"
ACCESS_CODE = "AVTESTACCESS1234"
WORKING_KEY = "A1B2C3D4E5F6G7H8I9J0K1L2M3N4O5P6"
# Separate server-IP pair for the DoWebTrans Status API (must never be mixed
# with the website pair above).
STATUS_ACCESS_CODE = "AVSTATUSVPS98765"
STATUS_WORKING_KEY = "Q9W8E7R6T5Y4U3I2O1P0A9S8D7F6G5H4"
REDIRECT_URL = "https://api.restamp.in/payments/cca-avenue/callback"
CANCEL_URL = "https://api.restamp.in/payments/cca-avenue/cancel"


def _phone() -> str:
    _phone.n += 1
    return f"+916500{_phone.n:06d}"


_phone.n = 100000


def _user(c):
    tok = register_phone(c, _phone())
    return tok, auth_header(tok["access_token"])


class _FakeResp:
    def __init__(self, status_code: int, text_body: str):
        self.status_code = status_code
        self.text = text_body


class FakeCCAvenueStatusAPI:
    """In-memory stand-in for CCAvenue's DoWebTrans orderStatusTracker."""

    def __init__(self):
        self.orders: dict[str, dict] = {}
        self.calls: list[tuple[str, dict]] = []
        self.post_error: Exception | None = None
        self.http_status: int = 200
        self.envelope_status: str = "0"

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, data=None):
        self.calls.append((url, dict(data or {})))
        if self.post_error is not None:
            raise self.post_error
        if self.http_status != 200:
            return _FakeResp(self.http_status, "error")
        if self.envelope_status != "0":
            return _FakeResp(200, f"status={self.envelope_status}&error_code=51404")

        # Like the real gateway: only the Status API pair is accepted here.
        if data.get("access_code") != STATUS_ACCESS_CODE:
            return _FakeResp(200, "status=1&error_code=51407")
        inner = json.loads(cca_avenue.decrypt(data["enc_request"], STATUS_WORKING_KEY))
        order_no = inner["order_no"]
        record = self.orders.get(order_no, {"order_no": order_no, "order_status": "Awaited"})
        enc_response = cca_avenue.encrypt(json.dumps(record), STATUS_WORKING_KEY)
        return _FakeResp(200, f"status=0&enc_response={enc_response}")


@pytest.fixture
def ccavenue_cfg(monkeypatch):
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
    monkeypatch.setattr(settings, "CCAVENUE_RETURN_ALLOWLIST", "https://restamp.in,restamp://payments/cca-avenue/result")
    monkeypatch.setattr(settings, "CCAVENUE_DEFAULT_RETURN_URL", "")
    monkeypatch.setattr(settings, "CCAVENUE_WEBHOOK_RPM_PER_IP", 60)
    monkeypatch.setattr(settings, "DEMO_PAYMENT_ENABLED", "0")


@pytest.fixture
def fake_ccav(monkeypatch):
    fake = FakeCCAvenueStatusAPI()
    monkeypatch.setattr(cca_avenue, "_client", lambda: fake)
    return fake


def _enc_browser_resp(order_id: str, order_status: str = "Success", tracking_id: str = "1122334455") -> str:
    payload = urlencode({
        "order_id": order_id,
        "tracking_id": tracking_id,
        "order_status": order_status,
        "amount": "1499.00",
        "currency": "INR",
    })
    return cca_avenue.encrypt(payload, WORKING_KEY)


# ---------------------------------------------------------------------------
# Fail-closed gates
# ---------------------------------------------------------------------------


def test_ccavenue_endpoints_fail_closed_when_unconfigured(client):
    c, _ = client
    _, h = _user(c)
    assert c.post("/payments/cca-avenue/checkout", json={"kind": "buyer", "code": "RESTAMP_BUYER_PLUS"}, headers=h).status_code == 503
    assert c.post("/payments/cca-avenue/verify", json={"enc_resp": "abcd" * 8}, headers=h).status_code == 503
    assert c.post("/payments/cca-avenue/webhook", data={"encResp": "abcd" * 8}).status_code == 503


def test_ccavenue_not_blocked_even_if_demo_payment_env_set(client, ccavenue_cfg, monkeypatch):
    c, _ = client
    _, h = _user(c)
    monkeypatch.setattr(settings, "DEMO_PAYMENT_ENABLED", "1")
    assert c.post("/payments/cca-avenue/checkout", json={"kind": "buyer", "code": "RESTAMP_BUYER_PLUS"}, headers=h).status_code == 200


# ---------------------------------------------------------------------------
# Checkout
# ---------------------------------------------------------------------------


def test_checkout_creates_initiated_payment_and_encrypted_payload(client, ccavenue_cfg, caplog):
    c, session = client
    tok, h = _user(c)
    with caplog.at_level(logging.DEBUG, logger="restamp"):
        r = c.post(
            "/payments/cca-avenue/checkout",
            json={"kind": "buyer", "code": "RESTAMP_BUYER_PLUS"},
            headers=h,
        )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["provider"] == "cca_avenue"
    assert body["transaction_url"] == cca_avenue.SANDBOX_TRANSACTION_URL
    assert body["access_code"] == ACCESS_CODE
    assert body["amount_paise"] == 149900
    assert body["currency"] == "INR"
    assert len(body["order_id"]) <= 30
    assert WORKING_KEY not in r.text
    assert WORKING_KEY not in caplog.text

    params = dict(parse_qsl(cca_avenue.decrypt(body["enc_request"], WORKING_KEY)))
    assert params["merchant_id"] == MERCHANT_ID
    assert params["order_id"] == body["order_id"]
    assert params["amount"] == "1499.00"
    assert params["currency"] == "INR"
    assert params["redirect_url"] == REDIRECT_URL
    assert params["cancel_url"] == CANCEL_URL

    row = session.execute(
        text("SELECT provider, status, amount_paise, provider_order_id, checkout_metadata FROM payments WHERE id=:id"),
        {"id": body["payment_id"]},
    ).fetchone()
    assert row.provider == "CCAVENUE"
    assert row.status == "INITIATED"
    assert row.amount_paise == 149900
    assert row.provider_order_id == body["order_id"]
    meta = json.loads(row.checkout_metadata) if isinstance(row.checkout_metadata, str) else row.checkout_metadata
    assert meta["user_id"] == str(tok["user_id"])
    assert meta["plan_code"] == "RESTAMP_BUYER_PLUS"


def test_checkout_rejects_invalid_and_deprecated_area_requests(client, ccavenue_cfg):
    c, _ = client
    _, h = _user(c)
    assert c.post("/payments/cca-avenue/checkout", json={"kind": "buyer", "code": "RESTAMP_BUYER_FREE"}, headers=h).status_code == 404
    assert c.post("/payments/cca-avenue/checkout", json={"kind": "agent", "code": "RESTAMP_AGENT_PIN_30", "area_ids": [1]}, headers=h).status_code == 410


# ---------------------------------------------------------------------------
# Mandatory S2S verification & activation
# ---------------------------------------------------------------------------


def test_browser_enc_resp_cannot_activate_without_s2s_success(client, ccavenue_cfg, fake_ccav):
    c, session = client
    tok, h = _user(c)
    co = c.post("/payments/cca-avenue/checkout", json={"kind": "buyer", "code": "RESTAMP_BUYER_PLUS"}, headers=h).json()
    order_id = co["order_id"]

    # Browser claims Success, but S2S says Awaited -> must NOT activate.
    fake_ccav.orders[order_id] = {
        "order_no": order_id,
        "reference_no": "CCAV_REF_1",
        "order_status": "Awaited",
        "order_amt": "1499.00",
        "order_currncy": "INR",
    }
    r = c.post("/payments/cca-avenue/verify", json={"enc_resp": _enc_browser_resp(order_id, "Success")}, headers=h)
    assert r.status_code == 200
    assert r.json()["activated"] is False
    assert r.json()["status"] == "INITIATED"

    subs = session.execute(text("SELECT COUNT(*) FROM subscriptions WHERE user_id=:u"), {"u": tok["user_id"]}).scalar()
    assert subs == 0

    # S2S unreachable -> 502, nothing activated.
    fake_ccav.post_error = httpx.ConnectError("down")
    assert c.post("/payments/cca-avenue/verify", json={"enc_resp": _enc_browser_resp(order_id)}, headers=h).status_code == 502
    fake_ccav.post_error = None


def test_s2s_verified_success_activates_buyer_owner_and_dealer_pin(client, ccavenue_cfg, fake_ccav):
    c, session = client
    # 1. Buyer
    btok, bh = _user(c)
    bco = c.post("/payments/cca-avenue/checkout", json={"kind": "buyer", "code": "RESTAMP_BUYER_PLUS"}, headers=bh).json()
    fake_ccav.orders[bco["order_id"]] = {
        "order_no": bco["order_id"],
        "reference_no": "CCAV_BUYER_1",
        "order_status": "Success",
        "order_amt": "1499.00",
        "order_currncy": "INR",
    }
    bv = c.post("/payments/cca-avenue/verify", json={"enc_resp": _enc_browser_resp(bco["order_id"])}, headers=bh)
    assert bv.status_code == 200, bv.text
    assert bv.json()["status"] == "SUCCESS" and bv.json()["activated"] is True
    assert bv.json()["transaction_id"] == "CCAV_BUYER_1"

    # Idempotent retry
    bv2 = c.post("/payments/cca-avenue/verify", json={"enc_resp": _enc_browser_resp(bco["order_id"])}, headers=bh)
    assert bv2.status_code == 200 and bv2.json()["activated"] is False

    # Invoice available for SUCCESS CCAvenue payment
    inv = c.get(f"/payments/{bco['payment_id']}/invoice", headers=bh)
    assert inv.status_code == 200 and inv.json()["payment"]["provider"] == "CCAVENUE"

    # 2. Owner
    otok, oh = _user(c)
    owner_plan = Plan(
        code=f"TEST_CCAV_OWNER_{uuid.uuid4().hex[:6]}",
        name="Owner CCAv",
        price_paise=99900,
        duration_days=30,
        status="ACTIVE",
        role="OWNER",
        listing_limit=3,
        visible=True,
    )
    session.add(owner_plan)
    session.flush()
    oco = c.post("/payments/cca-avenue/checkout", json={"kind": "owner", "code": owner_plan.code}, headers=oh).json()
    fake_ccav.orders[oco["order_id"]] = {
        "order_no": oco["order_id"],
        "reference_no": "CCAV_OWNER_1",
        "order_status": "Success",
        "order_amt": "999.00",
        "order_currncy": "INR",
    }
    ov = c.post("/payments/cca-avenue/verify", json={"enc_resp": _enc_browser_resp(oco["order_id"])}, headers=oh)
    assert ov.status_code == 200 and ov.json()["activated"] is True

    # 3. Dealer PIN (uses checkout_metadata snapshot)
    dtok, dh = _user(c)
    pid = make_postcode(session, tag=f"-ccav{uuid.uuid4().hex[:6]}")
    gid = register_master_group(session, pid)
    dco = c.post(
        "/payments/cca-avenue/checkout",
        json={"kind": "agent", "code": "RESTAMP_AGENT_PIN", "duration_days": 30, "group_ids": [gid]},
        headers=dh,
    ).json()
    fake_ccav.orders[dco["order_id"]] = {
        "order_no": dco["order_id"],
        "reference_no": "CCAV_DEALER_1",
        "order_status": "Success",
        "order_amt": f"{dco['amount_paise'] / 100:.2f}",
        "order_currncy": "INR",
    }
    dv = c.post("/payments/cca-avenue/verify", json={"enc_resp": _enc_browser_resp(dco["order_id"])}, headers=dh)
    assert dv.status_code == 200 and dv.json()["activated"] is True
    pins = session.execute(
        text("SELECT COUNT(*) FROM dealer_pin_subscriptions WHERE user_id=:u"),
        {"u": dtok["user_id"]},
    ).scalar()
    assert pins == 1


def test_verify_rejects_tampered_amount_currency_cross_user_and_bad_hex(client, ccavenue_cfg, fake_ccav):
    c, _ = client
    _, h1 = _user(c)
    _, h2 = _user(c)
    co = c.post("/payments/cca-avenue/checkout", json={"kind": "buyer", "code": "RESTAMP_BUYER_PLUS"}, headers=h1).json()
    order_id = co["order_id"]

    # Cross-user encResp -> 404
    assert c.post("/payments/cca-avenue/verify", json={"enc_resp": _enc_browser_resp(order_id)}, headers=h2).status_code == 404

    # Malformed ciphertext -> 400
    assert c.post("/payments/cca-avenue/verify", json={"enc_resp": "not-valid-hex"}, headers=h1).status_code == 400

    # Amount mismatch in S2S -> 409
    fake_ccav.orders[order_id] = {
        "order_no": order_id,
        "reference_no": "CCAV_AMT_BAD",
        "order_status": "Success",
        "order_amt": "1.00",
        "order_currncy": "INR",
    }
    assert c.post("/payments/cca-avenue/verify", json={"enc_resp": _enc_browser_resp(order_id)}, headers=h1).status_code == 409

    # Currency mismatch in S2S -> 409
    fake_ccav.orders[order_id] = {
        "order_no": order_id,
        "reference_no": "CCAV_CUR_BAD",
        "order_status": "Success",
        "order_amt": "1499.00",
        "order_currncy": "USD",
    }
    assert c.post("/payments/cca-avenue/verify", json={"enc_resp": _enc_browser_resp(order_id)}, headers=h1).status_code == 409


def test_verify_marks_failed_on_s2s_failure(client, ccavenue_cfg, fake_ccav):
    c, session = client
    _, h = _user(c)
    co = c.post("/payments/cca-avenue/checkout", json={"kind": "buyer", "code": "RESTAMP_BUYER_PLUS"}, headers=h).json()
    order_id = co["order_id"]

    fake_ccav.orders[order_id] = {
        "order_no": order_id,
        "reference_no": "CCAV_FAIL_1",
        "order_status": "Failure",
        "order_amt": "1499.00",
        "order_currncy": "INR",
    }
    r = c.post("/payments/cca-avenue/verify", json={"enc_resp": _enc_browser_resp(order_id)}, headers=h)
    assert r.status_code == 200
    assert r.json()["status"] == "FAILED" and r.json()["activated"] is False
    status_db = session.execute(text("SELECT status FROM payments WHERE id=:id"), {"id": co["payment_id"]}).scalar()
    assert status_db == "FAILED"


# ---------------------------------------------------------------------------
# DEN Webhook (form + JSON, deduplication, S2S mandatory)
# ---------------------------------------------------------------------------


def test_webhook_verifies_via_s2s_deduplicates_and_interoperates_with_verify(client, ccavenue_cfg, fake_ccav):
    c, session = client
    tok, h = _user(c)
    co = c.post("/payments/cca-avenue/checkout", json={"kind": "buyer", "code": "RESTAMP_BUYER_PLUS"}, headers=h).json()
    order_id = co["order_id"]

    # Unknown order ignored
    unknown_enc = _enc_browser_resp("RS999999_unknown")
    unk = c.post("/payments/cca-avenue/webhook", data={"encResp": unknown_enc})
    assert unk.status_code == 200 and unk.json() == {"status": "ok", "ignored": True}

    fake_ccav.orders[order_id] = {
        "order_no": order_id,
        "reference_no": "CCAV_WH_1",
        "order_status": "Success",
        "order_amt": "1499.00",
        "order_currncy": "INR",
    }

    # Form-encoded DEN webhook activates via S2S
    wh1 = c.post("/payments/cca-avenue/webhook", data={"encResp": _enc_browser_resp(order_id)})
    assert wh1.status_code == 200 and wh1.json() == {"status": "ok"}
    assert session.execute(text("SELECT COUNT(*) FROM subscriptions WHERE user_id=:u"), {"u": tok["user_id"]}).scalar() == 1

    # Duplicate JSON DEN webhook is deduplicated
    wh2 = c.post(
        "/payments/cca-avenue/webhook",
        json={"enc_response": cca_avenue.encrypt(json.dumps({"order_no": order_id}), WORKING_KEY)},
    )
    assert wh2.status_code == 200 and wh2.json() == {"status": "ok", "duplicate": True}

    # Subsequent browser verify is idempotent
    bv = c.post("/payments/cca-avenue/verify", json={"enc_resp": _enc_browser_resp(order_id)}, headers=h)
    assert bv.status_code == 200 and bv.json()["activated"] is False
    assert session.execute(text("SELECT COUNT(*) FROM subscriptions WHERE user_id=:u"), {"u": tok["user_id"]}).scalar() == 1


# ---------------------------------------------------------------------------
# Security Hardening Tests (browser callback, open redirects, replay,
# duplicate tracking_id, 413 body cap, 429 rate limit, duplicate S2S skip)
# ---------------------------------------------------------------------------


def test_failed_callback_after_success_does_not_downgrade_success(client, ccavenue_cfg, fake_ccav):
    c, session = client
    _, h = _user(c)
    co = c.post("/payments/cca-avenue/checkout", json={"kind": "buyer", "code": "RESTAMP_BUYER_PLUS"}, headers=h).json()
    order_id = co["order_id"]

    fake_ccav.orders[order_id] = {
        "order_no": order_id,
        "reference_no": "CCAV_NO_DOWNGRADE",
        "order_status": "Success",
        "order_amt": "1499.00",
        "order_currncy": "INR",
    }
    assert c.post("/payments/cca-avenue/verify", json={"enc_resp": _enc_browser_resp(order_id)}, headers=h).json()["status"] == "SUCCESS"

    # Subsequent Failure from gateway/callback must NOT downgrade SUCCESS.
    fake_ccav.orders[order_id]["order_status"] = "Failure"
    r2 = c.post("/payments/cca-avenue/verify", json={"enc_resp": _enc_browser_resp(order_id, "Failure")}, headers=h)
    assert r2.status_code == 200
    assert r2.json()["status"] == "SUCCESS"
    assert r2.json()["activated"] is False
    db_status = session.execute(text("SELECT status FROM payments WHERE id=:id"), {"id": co["payment_id"]}).scalar()
    assert db_status == "SUCCESS"


def test_duplicate_tracking_id_cannot_confirm_two_payments(client, ccavenue_cfg, fake_ccav):
    c, _ = client
    _, h1 = _user(c)
    _, h2 = _user(c)
    co1 = c.post("/payments/cca-avenue/checkout", json={"kind": "buyer", "code": "RESTAMP_BUYER_PLUS"}, headers=h1).json()
    co2 = c.post("/payments/cca-avenue/checkout", json={"kind": "buyer", "code": "RESTAMP_BUYER_PLUS"}, headers=h2).json()

    shared_ref = "CCAV_SHARED_TRACKING_999"
    fake_ccav.orders[co1["order_id"]] = {
        "order_no": co1["order_id"],
        "reference_no": shared_ref,
        "order_status": "Success",
        "order_amt": "1499.00",
        "order_currncy": "INR",
    }
    fake_ccav.orders[co2["order_id"]] = {
        "order_no": co2["order_id"],
        "reference_no": shared_ref,
        "order_status": "Success",
        "order_amt": "1499.00",
        "order_currncy": "INR",
    }

    assert c.post("/payments/cca-avenue/verify", json={"enc_resp": _enc_browser_resp(co1["order_id"])}, headers=h1).status_code == 200
    r2 = c.post("/payments/cca-avenue/verify", json={"enc_resp": _enc_browser_resp(co2["order_id"])}, headers=h2)
    assert r2.status_code == 409


def test_oversized_webhook_and_malformed_content_type_rejected(client, ccavenue_cfg):
    c, _ = client
    oversized = "a" * 70_000
    r_big = c.post(
        "/payments/cca-avenue/webhook",
        content=oversized,
        headers={"content-type": "application/x-www-form-urlencoded"},
    )
    assert r_big.status_code == 413

    r_bad_ct = c.post(
        "/payments/cca-avenue/webhook",
        content="<xml>bad</xml>",
        headers={"content-type": "application/xml"},
    )
    assert r_bad_ct.status_code == 415


def test_webhook_rate_limiting(client, ccavenue_cfg, fake_ccav, monkeypatch):
    c, session = client
    session.execute(text("DELETE FROM rate_limit_windows WHERE bucket_key LIKE 'webhook:%'"))
    session.commit()
    monkeypatch.setattr(settings, "COMM_RATE_LIMITS_DISABLED", False)
    monkeypatch.setattr(settings, "CCAVENUE_WEBHOOK_RPM_PER_IP", 2)

    unknown_enc = _enc_browser_resp("RS999999_rl")
    assert c.post("/payments/cca-avenue/webhook", data={"encResp": unknown_enc}).status_code == 200
    assert c.post("/payments/cca-avenue/webhook", data={"encResp": unknown_enc}).status_code == 200
    r3 = c.post("/payments/cca-avenue/webhook", data={"encResp": unknown_enc})
    assert r3.status_code == 429
    assert int(r3.headers["Retry-After"]) >= 1


def test_duplicate_webhook_skips_redundant_s2s_and_retries_after_s2s_failure(client, ccavenue_cfg, fake_ccav):
    c, session = client
    tok, h = _user(c)
    co = c.post("/payments/cca-avenue/checkout", json={"kind": "buyer", "code": "RESTAMP_BUYER_PLUS"}, headers=h).json()
    order_id = co["order_id"]

    # 1. Transient S2S outage -> 502, nothing marked COMPLETED, retry succeeds later.
    fake_ccav.post_error = httpx.ConnectTimeout("timeout")
    assert c.post("/payments/cca-avenue/webhook", data={"encResp": _enc_browser_resp(order_id)}).status_code == 502
    assert session.execute(text("SELECT COUNT(*) FROM payment_webhook_events WHERE payment_id=:p"), {"p": co["payment_id"]}).scalar() == 0

    # 2. Retry after recovery -> calls S2S once and activates.
    fake_ccav.post_error = None
    fake_ccav.orders[order_id] = {
        "order_no": order_id,
        "reference_no": "CCAV_OPT_1",
        "order_status": "Success",
        "order_amt": "1499.00",
        "order_currncy": "INR",
    }
    calls_before = len(fake_ccav.calls)
    r_ok = c.post("/payments/cca-avenue/webhook", data={"encResp": _enc_browser_resp(order_id)})
    assert r_ok.status_code == 200 and r_ok.json() == {"status": "ok"}
    assert len(fake_ccav.calls) == calls_before + 1

    # 3. Duplicate webhook after COMPLETED -> short-circuits WITHOUT calling S2S again.
    r_dup = c.post("/payments/cca-avenue/webhook", data={"encResp": _enc_browser_resp(order_id)})
    assert r_dup.status_code == 200 and r_dup.json() == {"status": "ok", "duplicate": True}
    assert len(fake_ccav.calls) == calls_before + 1
    assert session.execute(text("SELECT COUNT(*) FROM subscriptions WHERE user_id=:u"), {"u": tok["user_id"]}).scalar() == 1


@pytest.mark.parametrize(
    "return_url",
    [
        "https://restamp.in/payments/cca-avenue/result",
        "restamp://payments/cca-avenue/result",
    ],
)
def test_browser_callback_without_auth_verifies_s2s_redirects_and_replays_safely(
    client, ccavenue_cfg, fake_ccav, return_url
):
    c, session = client
    tok, h = _user(c)
    co = c.post(
        "/payments/cca-avenue/checkout",
        json={"kind": "buyer", "code": "RESTAMP_BUYER_PLUS", "return_url": return_url},
        headers=h,
    ).json()
    order_id = co["order_id"]

    # Browser encResp alone claims Success while S2S says Awaited -> must NOT activate.
    fake_ccav.orders[order_id] = {
        "order_no": order_id,
        "reference_no": "CCAV_CB_PEND",
        "order_status": "Awaited",
        "order_amt": "1499.00",
        "order_currncy": "INR",
    }
    cb_pending = c.post(
        "/payments/cca-avenue/callback",
        data={"encResp": _enc_browser_resp(order_id, "Success")},
        follow_redirects=False,
    )
    assert cb_pending.status_code == 303
    assert session.execute(text("SELECT COUNT(*) FROM subscriptions WHERE user_id=:u"), {"u": tok["user_id"]}).scalar() == 0

    # Now S2S confirms Success -> callback activates and redirects with opaque ref (no secrets).
    fake_ccav.orders[order_id] = {
        "order_no": order_id,
        "reference_no": "CCAV_CB_OK",
        "order_status": "Success",
        "order_amt": "1499.00",
        "order_currncy": "INR",
    }
    cb1 = c.post(
        "/payments/cca-avenue/callback",
        data={"encResp": _enc_browser_resp(order_id, "Success")},
        follow_redirects=False,
    )
    assert cb1.status_code == 303
    loc = cb1.headers["location"]
    assert loc.startswith(return_url)
    assert "ref=" in loc
    assert "encResp" not in loc and WORKING_KEY not in loc and ACCESS_CODE not in loc

    # Callback replay does not duplicate activation.
    cb2 = c.post(
        "/payments/cca-avenue/callback",
        data={"encResp": _enc_browser_resp(order_id, "Success")},
        follow_redirects=False,
    )
    assert cb2.status_code == 303
    assert session.execute(text("SELECT COUNT(*) FROM subscriptions WHERE user_id=:u"), {"u": tok["user_id"]}).scalar() == 1

    # Authenticated status API works with opaque ref AND order_id (refresh / app reopen).
    ref_val = dict(parse_qsl(loc.split("?", 1)[1]))["ref"]
    st_ref = c.get("/payments/cca-avenue/status", params={"ref": ref_val}, headers=h)
    assert st_ref.status_code == 200
    assert st_ref.json()["status"] == "SUCCESS" and st_ref.json()["activated"] is True

    st_oid = c.get("/payments/cca-avenue/status", params={"order_id": order_id}, headers=h)
    assert st_oid.status_code == 200 and st_oid.json()["status"] == "SUCCESS"

    # Another user cannot read status with this ref or order_id.
    _, h_other = _user(c)
    assert c.get("/payments/cca-avenue/status", params={"ref": ref_val}, headers=h_other).status_code == 404
    assert c.get("/payments/cca-avenue/status", params={"order_id": order_id}, headers=h_other).status_code == 404


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://evil.example/steal",
        "https://restamp.in.evil.example/cb",
        "http://restamp.in/payments/cca-avenue/result",
        "javascript:alert(1)",
        "https://user@restamp.in/payments/cca-avenue/result",
        "restamp://other/path",
    ],
)
def test_unsafe_return_urls_rejected(client, ccavenue_cfg, bad_url):
    c, _ = client
    _, h = _user(c)
    r = c.post(
        "/payments/cca-avenue/checkout",
        json={"kind": "buyer", "code": "RESTAMP_BUYER_PLUS", "return_url": bad_url},
        headers=h,
    )
    assert r.status_code == 422
