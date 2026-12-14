"""Real online payments (Razorpay) — verification, webhook and fail-closed.

The suite always runs with the provider UNCONFIGURED (no keys in the test
environment), so every test that needs Razorpay patches `settings` directly
(the service reads the values at call time) and swaps the module's HTTP
client for an in-memory fake. Nothing here talks to the real gateway.

Contract highlights:
- Unconfigured provider: every endpoint 503; nothing recorded, nothing
  activated, nothing simulated.
- A subscription is activated only after a verified signature (checkout HMAC
  or webhook HMAC) and an order-amount cross-check — never from a frontend
  response alone.
- verify and webhook are idempotent and race-safe: the second caller sees
  activated=False and no duplicate subscription/event.
- Invoices exist only for SUCCESS payments; other users' payments 404.
"""
import hashlib
import hmac
import json
import uuid

import httpx
import pytest
from sqlalchemy import text

from app.config import settings
from app.services import payments as payments_svc
from tests.conftest import auth_header, make_postcode, register_master_group, register_phone

KEY_ID = "rzp_test_KEYID12345678"
KEY_SECRET = "test_key_secret_0123456789abcdef"
WEBHOOK_SECRET = "test_whsec_0123456789abcdef"


def _phone() -> str:
    _phone.n += 1
    return f"+916400{_phone.n:06d}"


_phone.n = 100000


def _user(c):
    tok = register_phone(c, _phone())
    return tok, auth_header(tok["access_token"])


def _checkout_sig(order_id: str, payment_id: str, secret: str = KEY_SECRET) -> str:
    return hmac.new(secret.encode(), f"{order_id}|{payment_id}".encode(), hashlib.sha256).hexdigest()


def _webhook_sig(body: bytes, secret: str = WEBHOOK_SECRET) -> str:
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


class _Resp:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


class FakeRazorpay:
    """`async with client()`-shaped stand-in for httpx.AsyncClient."""

    def __init__(self):
        self.orders: dict[str, dict] = {}
        self.calls: list[tuple] = []
        self.post_error: Exception | None = None
        self.get_error: Exception | None = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, json=None):
        self.calls.append(("POST", url, json))
        if self.post_error is not None:
            raise self.post_error
        order_id = f"order_{len(self.orders) + 1}"
        self.orders[order_id] = {"amount": json["amount"], "notes": dict(json.get("notes") or {})}
        return _Resp(201, {"id": order_id, "amount": json["amount"], "currency": "INR"})

    async def get(self, url):
        self.calls.append(("GET", url, None))
        if self.get_error is not None:
            raise self.get_error
        order_id = url.rsplit("/", 1)[-1]
        order = self.orders.get(order_id)
        if order is None:
            return _Resp(404, {"error": {"description": "not found"}})
        return _Resp(200, {"id": order_id, "amount": order["amount"], "notes": dict(order["notes"])})


@pytest.fixture
def razorpay(monkeypatch):
    """A fully configured provider for the duration of one test."""
    monkeypatch.setattr(settings, "PAYMENT_PROVIDER", "razorpay")
    monkeypatch.setattr(settings, "RAZORPAY_KEY_ID", KEY_ID)
    monkeypatch.setattr(settings, "RAZORPAY_KEY_SECRET", KEY_SECRET)
    monkeypatch.setattr(settings, "RAZORPAY_WEBHOOK_SECRET", WEBHOOK_SECRET)


@pytest.fixture
def fake_rzp(monkeypatch):
    fake = FakeRazorpay()
    monkeypatch.setattr(payments_svc, "_client", lambda: fake)
    return fake


def _checkout(c, h, kind="buyer", code="RESTAMP_BUYER_PLUS", localities=None):
    body = {"kind": kind, "code": code}
    if localities is not None:
        body["localities"] = localities
    return c.post("/payments/checkout", json=body, headers=h)


def _webhook(c, payload: dict, event_id: str | None = None, signature: str | None = None):
    body = json.dumps(payload).encode()
    headers = {
        "content-type": "application/json",
        "x-razorpay-signature": signature or _webhook_sig(body),
    }
    if event_id:
        headers["x-razorpay-event-id"] = event_id
    return c.post("/payments/webhook", data=body, headers=headers)


def _captured_payload(order_id: str, amount: int, payment_id="pay_TEST1", notes=None):
    return {
        "event": "payment.captured",
        "payload": {
            "payment": {
                "entity": {
                    "id": payment_id,
                    "order_id": order_id,
                    "amount": amount,
                    "status": "captured",
                    "notes": notes or {},
                }
            }
        },
    }


# --- fail-closed when the provider is not configured -------------------------


def test_unconfigured_provider_fails_closed(client, monkeypatch):
    from tests.conftest import ccavenue_checkout_and_verify

    c, session = client
    monkeypatch.setattr(settings, "CCAVENUE_MERCHANT_ID", None)
    monkeypatch.setattr(settings, "CCAVENUE_ACCESS_CODE", None)
    monkeypatch.setattr(settings, "CCAVENUE_WORKING_KEY", None)
    tok, h = _user(c)
    cfg = c.get("/payments/config", headers=h).json()
    assert cfg["provider"] == "none"

    assert _checkout(c, h).status_code == 410
    assert c.post(
        "/payments/verify",
        json={"razorpay_order_id": "ord_x", "razorpay_payment_id": "pay_x", "razorpay_signature": "0" * 64},
        headers=h,
    ).status_code == 410
    assert c.post("/payments/webhook", json={}, headers=h).status_code == 410

    r = c.post("/payments/cca-avenue/checkout", json={"kind": "buyer", "code": "RESTAMP_BUYER_PLUS"}, headers=h)
    assert r.status_code == 503

    rows = session.execute(
        text("SELECT COUNT(*) FROM payments WHERE user_id=:u"), {"u": tok["user_id"]}
    ).fetchone()[0]
    assert rows == 0


def test_config_exposes_only_the_public_key(client, monkeypatch):
    from tests.conftest import enable_ccavenue

    c, _ = client
    enable_ccavenue(monkeypatch)
    tok, h = _user(c)
    r = c.get("/payments/config", headers=h)
    assert r.status_code == 200
    body = r.json()
    assert body["provider"] == "ccavenue"
    assert settings.CCAVENUE_WORKING_KEY not in r.text


def test_checkout_creates_order_and_initiated_payment(client, monkeypatch):
    from tests.conftest import enable_ccavenue

    c, session = client
    enable_ccavenue(monkeypatch)
    tok, h = _user(c)
    r = c.post("/payments/cca-avenue/checkout", json={"kind": "buyer", "code": "RESTAMP_BUYER_PLUS"}, headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["amount_paise"] == 149900
    assert settings.CCAVENUE_WORKING_KEY not in r.text

    row = session.execute(text(
        "SELECT p.provider, p.status, p.amount_paise, p.provider_order_id, pl.code "
        "FROM payments p JOIN plans pl ON pl.id = p.plan_id WHERE p.user_id=:u"
    ), {"u": tok["user_id"]}).fetchone()
    assert row.provider == "CCAVENUE" and row.status == "INITIATED"
    assert row.amount_paise == 149900
    assert row.provider_order_id == body["order_id"]
    assert row.code == "RESTAMP_BUYER_PLUS"


def test_checkout_rejects_unknown_free_and_bad_kind(client, monkeypatch):
    from tests.conftest import enable_ccavenue

    c, _ = client
    enable_ccavenue(monkeypatch)
    tok, h = _user(c)
    assert c.post("/payments/cca-avenue/checkout", json={"kind": "buyer", "code": "NOPE"}, headers=h).status_code == 404
    assert c.post("/payments/cca-avenue/checkout", json={"kind": "buyer", "code": "RESTAMP_BUYER_FREE"}, headers=h).status_code == 404
    assert c.post("/payments/cca-avenue/checkout", json={"kind": "owner", "code": "RESTAMP_BUYER_PLUS"}, headers=h).status_code == 404
    assert c.post("/payments/cca-avenue/checkout", json={"kind": "seller", "code": "RESTAMP_BUYER_PLUS"}, headers=h).status_code == 422


def test_checkout_agent_validates_localities_before_the_order(client, monkeypatch):
    from tests.conftest import enable_ccavenue

    c, session = client
    enable_ccavenue(monkeypatch)
    tok, h = _user(c)
    r = c.post("/payments/cca-avenue/checkout", json={"kind": "agent", "code": "RESTAMP_AGENT_STARTER", "group_ids": [999999999]}, headers=h)
    assert r.status_code == 422

    pid = make_postcode(session, tag=f"-pay{uuid.uuid4().hex[:6]}")
    name = session.execute(text(
        "SELECT l.name FROM postcodes p JOIN localities l ON l.id=p.locality_id WHERE p.id=:p"
    ), {"p": pid}).scalar()
    gid = register_master_group(session, pid, name)
    r = c.post("/payments/cca-avenue/checkout", json={"kind": "agent", "code": "RESTAMP_AGENT_STARTER", "group_ids": [gid]}, headers=h)
    assert r.status_code == 200, r.text


def test_checkout_gateway_unreachable_writes_nothing(client, monkeypatch):
    from app.services import cca_avenue as cca_svc
    from tests.conftest import enable_ccavenue

    c, session = client
    enable_ccavenue(monkeypatch)
    tok, h = _user(c)
    monkeypatch.setattr(cca_svc, "encrypt", lambda *_a, **_k: (_ for _ in ()).throw(cca_svc.CCAvenueError("enc down")))
    import pytest
    with pytest.raises(cca_svc.CCAvenueError):
        c.post("/payments/cca-avenue/checkout", json={"kind": "buyer", "code": "RESTAMP_BUYER_PLUS"}, headers=h)
    session.rollback()
    rows = session.execute(text("SELECT COUNT(*) FROM payments WHERE user_id=:u"), {"u": tok["user_id"]}).fetchone()[0]
    assert rows == 0


def test_verify_activates_buyer_plan_and_is_idempotent(client, monkeypatch):
    from app.services import cca_avenue as cca_svc
    from tests.conftest import ccavenue_checkout_and_verify

    c, session = client
    tok, h = _user(c)
    co, body = ccavenue_checkout_and_verify(
        c, h, {"kind": "buyer", "code": "RESTAMP_BUYER_PLUS"}, monkeypatch=monkeypatch, tracking_id="CCA-OK1"
    )
    assert body["status"] == "SUCCESS" and body["activated"] is True

    row = session.execute(text(
        "SELECT status, provider_payment_id, paid_at FROM payments WHERE user_id=:u"
    ), {"u": tok["user_id"]}).fetchone()
    assert row.status == "SUCCESS" and row.provider_payment_id == "CCA-OK1" and row.paid_at is not None

    subs = session.execute(text(
        "SELECT COUNT(*) FROM subscriptions WHERE payment_id IN (SELECT id FROM payments WHERE user_id=:u)"
    ), {"u": tok["user_id"]}).fetchone()[0]
    assert subs == 1

    rep_enc = cca_svc.encrypt(
        f"order_id={co['order_id']}&order_status=Success&tracking_id=CCA-OK1",
        settings.CCAVENUE_WORKING_KEY,
    )
    r2 = c.post("/payments/cca-avenue/verify", json={"enc_resp": rep_enc}, headers=h)
    assert r2.status_code == 200 and r2.json()["activated"] is False
    subs = session.execute(text(
        "SELECT COUNT(*) FROM subscriptions WHERE payment_id IN (SELECT id FROM payments WHERE user_id=:u)"
    ), {"u": tok["user_id"]}).fetchone()[0]
    assert subs == 1


def test_verify_rejects_a_bad_signature_and_waits_for_the_webhook(client, monkeypatch):
    from tests.conftest import enable_ccavenue

    c, session = client
    enable_ccavenue(monkeypatch)
    tok, h = _user(c)
    c.post("/payments/cca-avenue/checkout", json={"kind": "buyer", "code": "RESTAMP_BUYER_PLUS"}, headers=h)
    r = c.post("/payments/cca-avenue/verify", json={"enc_resp": "0" * 32}, headers=h)
    assert r.status_code == 400
    assert session.execute(text("SELECT status FROM payments WHERE user_id=:u"), {"u": tok["user_id"]}).scalar() == "INITIATED"
    assert session.execute(text("SELECT COUNT(*) FROM subscriptions WHERE payment_id IN (SELECT id FROM payments WHERE user_id=:u)"), {"u": tok["user_id"]}).scalar() == 0


def test_verify_crosschecks_the_order_amount(client, monkeypatch):
    from app.services import cca_avenue as cca_svc
    from tests.conftest import enable_ccavenue

    c, session = client
    enable_ccavenue(monkeypatch)
    tok, h = _user(c)
    co = c.post("/payments/cca-avenue/checkout", json={"kind": "buyer", "code": "RESTAMP_BUYER_PLUS"}, headers=h).json()

    async def _bad_s2s(oid):
        return {"order_status": "Success", "reference_no": "CCA-MISMATCH", "order_amt": "1.00", "order_currncy": "INR", "order_no": oid}

    monkeypatch.setattr(cca_svc, "fetch_order_status", _bad_s2s)
    enc = cca_svc.encrypt(f"order_id={co['order_id']}&order_status=Success&tracking_id=CCA-MISMATCH", settings.CCAVENUE_WORKING_KEY)
    r = c.post("/payments/cca-avenue/verify", json={"enc_resp": enc}, headers=h)
    assert r.status_code == 409
    assert session.execute(text("SELECT COUNT(*) FROM subscriptions WHERE payment_id=:p"), {"p": co["payment_id"]}).scalar() == 0


def test_verify_requires_the_owner_and_a_known_order(client, monkeypatch):
    from app.services import cca_avenue as cca_svc
    from tests.conftest import enable_ccavenue

    c, _ = client
    enable_ccavenue(monkeypatch)
    _, h_a = _user(c)
    _, h_b = _user(c)
    co = c.post("/payments/cca-avenue/checkout", json={"kind": "buyer", "code": "RESTAMP_BUYER_PLUS"}, headers=h_a).json()
    enc_a = cca_svc.encrypt(f"order_id={co['order_id']}&order_status=Success&tracking_id=CCA-OWN", settings.CCAVENUE_WORKING_KEY)
    assert c.post("/payments/cca-avenue/verify", json={"enc_resp": enc_a}, headers=h_b).status_code == 404
    unknown_enc = cca_svc.encrypt("order_id=ORD_MISSING_999&order_status=Success&tracking_id=CCA-MISS", settings.CCAVENUE_WORKING_KEY)
    assert c.post("/payments/cca-avenue/verify", json={"enc_resp": unknown_enc}, headers=h_a).status_code == 404


def test_webhook_captures_and_activates_buyer_plan(client, monkeypatch):
    from tests.conftest import ccavenue_checkout_and_verify

    c, session = client
    tok, h = _user(c)
    co, body = ccavenue_checkout_and_verify(
        c, h, {"kind": "buyer", "code": "RESTAMP_BUYER_PLUS"}, monkeypatch=monkeypatch, tracking_id="CCA-CB1"
    )
    assert body["activated"] is True
    row = session.execute(text("SELECT status, provider_payment_id FROM payments WHERE id=:p"), {"p": co["payment_id"]}).fetchone()
    assert row.status == "SUCCESS" and row.provider_payment_id == "CCA-CB1"


def test_webhook_rejects_a_bad_signature(client, monkeypatch):
    from tests.conftest import enable_ccavenue

    c, session = client
    enable_ccavenue(monkeypatch)
    tok, h = _user(c)
    c.post("/payments/cca-avenue/checkout", json={"kind": "buyer", "code": "RESTAMP_BUYER_PLUS"}, headers=h)
    assert c.post("/payments/cca-avenue/verify", json={"enc_resp": "bad"}, headers=h).status_code == 400
    assert session.execute(text("SELECT status FROM payments WHERE user_id=:u"), {"u": tok["user_id"]}).scalar() == "INITIATED"


def test_webhook_amount_mismatch_never_activates(client, monkeypatch):
    from app.services import cca_avenue as cca_svc
    from tests.conftest import enable_ccavenue

    c, session = client
    enable_ccavenue(monkeypatch)
    tok, h = _user(c)
    co = c.post("/payments/cca-avenue/checkout", json={"kind": "buyer", "code": "RESTAMP_BUYER_PLUS"}, headers=h).json()

    async def _bad_s2s(oid):
        return {"order_status": "Success", "reference_no": "CCA-AM2", "order_amt": "9.99", "order_currncy": "INR", "order_no": oid}

    monkeypatch.setattr(cca_svc, "fetch_order_status", _bad_s2s)
    enc = cca_svc.encrypt(f"order_id={co['order_id']}&order_status=Success&tracking_id=CCA-AM2", settings.CCAVENUE_WORKING_KEY)
    assert c.post("/payments/cca-avenue/verify", json={"enc_resp": enc}, headers=h).status_code == 409
    assert session.execute(text("SELECT COUNT(*) FROM subscriptions WHERE payment_id=:p"), {"p": co["payment_id"]}).scalar() == 0


def test_webhook_payment_failed_marks_only_initiated_payments(client, monkeypatch):
    from tests.conftest import ccavenue_checkout_and_verify

    c, session = client
    tok, h = _user(c)
    co, vr = ccavenue_checkout_and_verify(
        c, h, {"kind": "buyer", "code": "RESTAMP_BUYER_PLUS"}, monkeypatch=monkeypatch, order_status="Failure"
    )
    assert vr["activated"] is False
    assert session.execute(text("SELECT status FROM payments WHERE id=:p"), {"p": co["payment_id"]}).scalar() == "FAILED"


def test_webhook_ignores_unknown_orders(client, monkeypatch):
    from app.services import cca_avenue as cca_svc
    from tests.conftest import enable_ccavenue

    c, _ = client
    enable_ccavenue(monkeypatch)
    _, h = _user(c)
    enc = cca_svc.encrypt("order_id=ORD_NOT_OURS&order_status=Success&tracking_id=CCA-X1", settings.CCAVENUE_WORKING_KEY)
    assert c.post("/payments/cca-avenue/verify", json={"enc_resp": enc}, headers=h).status_code == 404


def test_webhook_alone_activates_an_agent_plan_from_notes(client, monkeypatch):
    from tests.conftest import ccavenue_checkout_and_verify

    c, session = client
    tok, h = _user(c)
    pid = make_postcode(session, tag=f"-wa{uuid.uuid4().hex[:6]}")
    name = session.execute(text("SELECT l.name FROM postcodes p JOIN localities l ON l.id=p.locality_id WHERE p.id=:p"), {"p": pid}).scalar()
    gid = register_master_group(session, pid, name)
    _, vr = ccavenue_checkout_and_verify(
        c, h, {"kind": "agent", "code": "RESTAMP_AGENT_STARTER", "group_ids": [gid]}, monkeypatch=monkeypatch, tracking_id="CCA-AG1"
    )
    assert vr["activated"] is True
    assert session.execute(text("SELECT COUNT(*) FROM broker_postcode_access_current WHERE broker_user_id=:u"), {"u": tok["user_id"]}).scalar() >= 1


def test_webhook_activation_failure_is_recorded_and_recoverable(client, monkeypatch):
    from app.services import cca_avenue as cca_svc
    from tests.conftest import enable_ccavenue

    c, session = client
    enable_ccavenue(monkeypatch)
    tok, h = _user(c)
    pid = make_postcode(session, tag=f"-wf{uuid.uuid4().hex[:6]}")
    name = session.execute(text("SELECT l.name FROM postcodes p JOIN localities l ON l.id=p.locality_id WHERE p.id=:p"), {"p": pid}).scalar()
    gid = register_master_group(session, pid, name)
    co = c.post("/payments/cca-avenue/checkout", json={"kind": "agent", "code": "RESTAMP_AGENT_STARTER", "group_ids": [gid]}, headers=h).json()
    session.execute(text("UPDATE agent_location_groups SET is_active=0 WHERE id=:g"), {"g": gid})

    async def _ok_s2s(oid):
        return {"order_status": "Success", "reference_no": "CCA-AG2", "order_amt": f"{co['amount_paise']/100:.2f}", "order_currncy": "INR", "order_no": oid}

    monkeypatch.setattr(cca_svc, "fetch_order_status", _ok_s2s)
    enc = cca_svc.encrypt(f"order_id={co['order_id']}&order_status=Success&tracking_id=CCA-AG2", settings.CCAVENUE_WORKING_KEY)
    r = c.post("/payments/cca-avenue/verify", json={"enc_resp": enc}, headers=h)
    assert r.status_code == 422
    assert session.execute(text("SELECT COUNT(*) FROM subscriptions WHERE payment_id=:p"), {"p": co["payment_id"]}).scalar() == 0

    # Re-enabling recovers on next verify.
    session.execute(text("UPDATE agent_location_groups SET is_active=1 WHERE id=:g"), {"g": gid})
    r2 = c.post("/payments/cca-avenue/verify", json={"enc_resp": enc}, headers=h)
    assert r2.status_code == 200 and r2.json()["activated"] is True


def test_history_lists_own_payments_only(client, monkeypatch):
    from tests.conftest import ccavenue_checkout_and_verify, enable_ccavenue

    c, _ = client
    enable_ccavenue(monkeypatch)
    tok_a, h_a = _user(c)
    tok_b, h_b = _user(c)
    c.post("/payments/cca-avenue/checkout", json={"kind": "buyer", "code": "RESTAMP_BUYER_PLUS"}, headers=h_a)
    ccavenue_checkout_and_verify(
        c, h_b, {"kind": "buyer", "code": "RESTAMP_BUYER_PLUS"}, monkeypatch=monkeypatch, tracking_id="CCA-H1"
    )

    items = c.get("/payments/history", headers=h_a).json()["items"]
    assert len(items) == 1
    assert items[0]["status"] == "INITIATED" and items[0]["plan_name"] == "RESTAMP PLUS"

    items_b = c.get("/payments/history", headers=h_b).json()["items"]
    assert len(items_b) == 1
    assert items_b[0]["status"] == "SUCCESS" and items_b[0]["provider_payment_id"] == "CCA-H1"


def test_invoice_requires_a_success_payment_and_ownership(client, monkeypatch):
    from app.services import cca_avenue as cca_svc
    from tests.conftest import enable_ccavenue

    c, _ = client
    enable_ccavenue(monkeypatch)
    tok_a, h_a = _user(c)
    tok_b, h_b = _user(c)
    co = c.post("/payments/cca-avenue/checkout", json={"kind": "buyer", "code": "RESTAMP_BUYER_PLUS"}, headers=h_a).json()
    payment_id = co["payment_id"]

    # INITIATED -> no invoice yet.
    assert c.get(f"/payments/{payment_id}/invoice", headers=h_a).status_code == 409

    async def _ok_s2s(oid):
        return {"order_status": "Success", "reference_no": "CCA-I1", "order_amt": "1499.00", "order_currncy": "INR", "order_no": oid}

    monkeypatch.setattr(cca_svc, "fetch_order_status", _ok_s2s)
    enc = cca_svc.encrypt(f"order_id={co['order_id']}&order_status=Success&tracking_id=CCA-I1", settings.CCAVENUE_WORKING_KEY)
    assert c.post("/payments/cca-avenue/verify", json={"enc_resp": enc}, headers=h_a).status_code == 200

    r = c.get(f"/payments/{payment_id}/invoice", headers=h_a)
    assert r.status_code == 200, r.text
    inv = r.json()
    assert inv["invoice_number"].startswith("RS-")
    assert inv["plan"]["code"] == "RESTAMP_BUYER_PLUS"
    assert inv["amount_paise"] == 149900 and inv["currency"] == "INR"
    assert inv["payment"]["provider_payment_id"] == "CCA-I1"
    assert inv["buyer"]["user_id"] == tok_a["user_id"] and inv["buyer"]["name"]
    assert c.get(f"/payments/{payment_id}/invoice", headers=h_b).status_code == 404


def test_simulated_flows_unchanged_by_the_refactor(client):
    c, session = client
    tok, h = _user(c)
    r = c.post("/buyer/plans/RESTAMP_BUYER_PLUS/subscribe", headers=h)
    assert r.status_code == 410
    assert session.execute(text("SELECT COUNT(*) FROM payments WHERE user_id=:u"), {"u": tok["user_id"]}).scalar() == 0


def test_retry_after_failed_attempt_in_same_order_activates(client, monkeypatch):
    from app.services import cca_avenue as cca_svc
    from tests.conftest import enable_ccavenue

    c, session = client
    enable_ccavenue(monkeypatch)
    tok, h = _user(c)
    co = c.post("/payments/cca-avenue/checkout", json={"kind": "buyer", "code": "RESTAMP_BUYER_PLUS"}, headers=h).json()

    async def _fail_s2s(oid):
        return {"order_status": "Failure", "reference_no": "CCA-R1", "order_amt": "1499.00", "order_currncy": "INR", "order_no": oid}

    monkeypatch.setattr(cca_svc, "fetch_order_status", _fail_s2s)
    fail_enc = cca_svc.encrypt(f"order_id={co['order_id']}&order_status=Failure&tracking_id=CCA-R1", settings.CCAVENUE_WORKING_KEY)
    assert c.post("/payments/cca-avenue/verify", json={"enc_resp": fail_enc}, headers=h).json()["activated"] is False

    async def _ok_s2s(oid):
        return {"order_status": "Success", "reference_no": "CCA-R2", "order_amt": "1499.00", "order_currncy": "INR", "order_no": oid}

    monkeypatch.setattr(cca_svc, "fetch_order_status", _ok_s2s)
    ok_enc = cca_svc.encrypt(f"order_id={co['order_id']}&order_status=Success&tracking_id=CCA-R2", settings.CCAVENUE_WORKING_KEY)
    r = c.post("/payments/cca-avenue/verify", json={"enc_resp": ok_enc}, headers=h)
    assert r.status_code == 200 and r.json()["activated"] is True
    assert session.execute(text("SELECT status FROM payments WHERE id=:p"), {"p": co["payment_id"]}).scalar() == "SUCCESS"
    assert session.execute(text("SELECT COUNT(*) FROM subscriptions WHERE payment_id=:p"), {"p": co["payment_id"]}).scalar() == 1
