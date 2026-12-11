"""CCAvenue non-seamless hardening: browser return, cancel, reconciliation,
confirmOrder and logging.

Every browser return (redirect_url and cancel_url) must end in a 303 to an
allowlisted URL; state changes only through the S2S orderStatusTracker check;
an incomplete check leaves the payment INITIATED with ``result=pending``.
All gateway HTTP is mocked; nothing reaches CCAvenue.
"""
from __future__ import annotations

import asyncio
import json
import logging
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest
from sqlalchemy import text

from app.config import settings
from app.services import cca_avenue as cca
from tests.test_cca_avenue_payments import (  # noqa: F401  (pytest fixtures)
    STATUS_ACCESS_CODE,
    STATUS_WORKING_KEY,
    WORKING_KEY,
    FakeCCAvenueStatusAPI,
    _enc_browser_resp,
    _FakeResp,
    _user,
    ccavenue_cfg,
)

RESULT_URL = "https://restamp.in/payments/cca-avenue/result"


class FakeGateway(FakeCCAvenueStatusAPI):
    """orderStatusTracker (from the shared fake) plus confirmOrder."""

    def __init__(self):
        super().__init__()
        self.confirm_calls: list[dict] = []
        self.confirm_reply: dict = {"Order_Result": {"success_count": 1, "failed_List": []}}

    async def post(self, url, data=None):
        data = dict(data or {})
        if data.get("command") == "confirmOrder":
            self.calls.append((url, data))
            assert data.get("access_code") == STATUS_ACCESS_CODE
            self.confirm_calls.append(json.loads(cca.decrypt(data["enc_request"], STATUS_WORKING_KEY)))
            enc = cca.encrypt(json.dumps(self.confirm_reply), STATUS_WORKING_KEY)
            return _FakeResp(200, f"status=0&enc_response={enc}")
        return await super().post(url, data)

    def status_calls(self) -> list[dict]:
        return [d for _, d in self.calls if d.get("command") == "orderStatusTracker"]


@pytest.fixture
def gw(monkeypatch):
    fake = FakeGateway()
    monkeypatch.setattr(cca, "_client", lambda: fake)
    return fake


def _checkout(c, h, return_url: str = RESULT_URL) -> dict:
    r = c.post(
        "/payments/cca-avenue/checkout",
        json={"kind": "buyer", "code": "RESTAMP_BUYER_PLUS", "return_url": return_url},
        headers=h,
    )
    assert r.status_code == 200, r.text
    return r.json()


def _record(order_id: str, order_status: str, amount: float = 1499.0) -> dict:
    return {
        "order_no": order_id,
        "reference_no": f"REF{order_id[-10:]}",
        "order_status": order_status,
        "order_amt": amount,
        "order_currncy": "INR",
    }


def _pay_status(session, order_id: str) -> str:
    return session.execute(
        text("SELECT status FROM payments WHERE provider_order_id=:o"), {"o": order_id}
    ).scalar()


def _post_return(c, path: str, form: dict):
    return c.post(f"/payments/cca-avenue/{path}", data=form, follow_redirects=False)


def _query(location: str) -> dict:
    return {k: v[0] for k, v in parse_qs(urlsplit(location).query).items()}


# ---------------------------------------------------------------------------
# Browser return: redirect_url and cancel_url
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["callback", "cancel"])
def test_return_success_activates_and_redirects(client, ccavenue_cfg, gw, path):
    c, session = client
    tok, h = _user(c)
    order_id = _checkout(c, h)["order_id"]
    gw.orders[order_id] = _record(order_id, "Successful")

    r = _post_return(c, path, {"encResp": _enc_browser_resp(order_id, "Aborted"), "orderNo": order_id})
    assert r.status_code == 303
    loc = r.headers["location"]
    assert loc.startswith(RESULT_URL)
    q = _query(loc)
    assert q.get("ref") and "result" not in q
    assert _pay_status(session, order_id) == "SUCCESS"  # browser said Aborted; S2S wins
    assert session.execute(
        text("SELECT COUNT(*) FROM subscriptions WHERE user_id=:u"), {"u": tok["user_id"]}
    ).scalar() >= 1


@pytest.mark.parametrize("path", ["callback", "cancel"])
@pytest.mark.parametrize("s2s_status", ["Aborted", "Unsuccessful"])
def test_return_failure_marks_failed(client, ccavenue_cfg, gw, path, s2s_status):
    c, session = client
    _, h = _user(c)
    order_id = _checkout(c, h)["order_id"]
    gw.orders[order_id] = _record(order_id, s2s_status)
    r = _post_return(c, path, {"encResp": _enc_browser_resp(order_id, "Success")})
    assert r.status_code == 303
    assert "result" not in _query(r.headers["location"])
    assert _pay_status(session, order_id) == "FAILED"


def test_cancel_with_awaited_s2s_stays_initiated_pending(client, ccavenue_cfg, gw):
    c, session = client
    _, h = _user(c)
    order_id = _checkout(c, h)["order_id"]
    gw.orders[order_id] = _record(order_id, "Awaited")
    r = _post_return(c, "cancel", {"encResp": _enc_browser_resp(order_id, "Aborted")})
    assert r.status_code == 303
    assert _query(r.headers["location"]).get("result") == "pending"
    assert _pay_status(session, order_id) == "INITIATED"


def test_return_no_record_is_pending(client, ccavenue_cfg, monkeypatch):
    c, session = client
    _, h = _user(c)
    order_id = _checkout(c, h)["order_id"]

    class _NoRecord:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *e):
            return False

        async def post(self, url, data=None):
            return _FakeResp(200, "status=1&enc_response=No+record&enc_error_code=51313")

    monkeypatch.setattr(cca, "_client", lambda: _NoRecord())
    r = _post_return(c, "callback", {"encResp": _enc_browser_resp(order_id)})
    assert r.status_code == 303
    assert _query(r.headers["location"]).get("result") == "pending"
    assert _pay_status(session, order_id) == "INITIATED"


def test_return_s2s_error_redirects_pending_not_502(client, ccavenue_cfg, gw):
    c, session = client
    _, h = _user(c)
    order_id = _checkout(c, h)["order_id"]
    gw.post_error = httpx.ConnectError("down")
    r = _post_return(c, "callback", {"encResp": _enc_browser_resp(order_id, "Success")})
    assert r.status_code == 303
    q = _query(r.headers["location"])
    assert q.get("result") == "pending" and q.get("ref")
    assert _pay_status(session, order_id) == "INITIATED"


def test_return_amount_mismatch_rolls_back_and_stays_pending(client, ccavenue_cfg, gw):
    c, session = client
    tok, h = _user(c)
    order_id = _checkout(c, h)["order_id"]
    gw.orders[order_id] = _record(order_id, "Successful", amount=1.0)
    r = _post_return(c, "callback", {"encResp": _enc_browser_resp(order_id)})
    assert r.status_code == 303
    assert _query(r.headers["location"]).get("result") == "pending"
    assert _pay_status(session, order_id) == "INITIATED"
    assert session.execute(
        text("SELECT COUNT(*) FROM subscriptions WHERE user_id=:u"), {"u": tok["user_id"]}
    ).scalar() == 0


def test_return_identified_by_order_no_when_enc_resp_unusable(client, ccavenue_cfg, gw):
    c, session = client
    _, h = _user(c)
    order_id = _checkout(c, h)["order_id"]
    gw.orders[order_id] = _record(order_id, "Successful")
    bad_enc = cca.encrypt("order_id=x", "WRONG_KEY_WRONG_KEY")
    r = _post_return(c, "cancel", {"encResp": bad_enc, "orderNo": order_id})
    assert r.status_code == 303
    assert r.headers["location"].startswith(RESULT_URL)
    assert _pay_status(session, order_id) == "SUCCESS"  # only because S2S said so


@pytest.mark.parametrize(
    "form",
    [{"encResp": "zz-not-hex"}, {"orderNo": "RS_UNKNOWN_ORDER"}, {}],
)
def test_unidentifiable_return_redirects_to_default_with_error(client, ccavenue_cfg, gw, monkeypatch, form):
    monkeypatch.setattr(settings, "CCAVENUE_DEFAULT_RETURN_URL", RESULT_URL)
    c, _ = client
    r = _post_return(c, "callback", form)
    assert r.status_code == 303
    assert r.headers["location"] == f"{RESULT_URL}?result=error"
    assert gw.status_calls() == []


def test_unidentifiable_return_without_default_keeps_plain_error(client, ccavenue_cfg, gw):
    c, _ = client
    r = _post_return(c, "callback", {"encResp": "zz"})
    assert r.status_code == 400


def test_rate_limited_return_still_redirects_without_s2s(client, ccavenue_cfg, gw, monkeypatch):
    c, session = client
    _, h = _user(c)
    order_id = _checkout(c, h)["order_id"]
    gw.orders[order_id] = _record(order_id, "Successful")
    session.execute(text("DELETE FROM rate_limit_windows WHERE bucket_key LIKE 'webhook:cca_avenue_callback:%'"))
    session.commit()
    monkeypatch.setattr(settings, "COMM_RATE_LIMITS_DISABLED", False)
    monkeypatch.setattr(settings, "CCAVENUE_CALLBACK_RPM_PER_IP", 1)
    monkeypatch.setattr(settings, "CCAVENUE_WEBHOOK_RPM_PER_IP", 1000)

    first = _post_return(c, "callback", {"encResp": _enc_browser_resp(order_id)})
    assert first.status_code == 303
    calls_after_first = len(gw.status_calls())
    second = _post_return(c, "callback", {"encResp": _enc_browser_resp(order_id)})
    assert second.status_code == 303  # never a raw 429 for a returning customer
    assert len(gw.status_calls()) == calls_after_first  # S2S deferred


def test_callback_logs_ids_but_never_enc_resp(client, ccavenue_cfg, gw, caplog):
    c, _ = client
    _, h = _user(c)
    co = _checkout(c, h)
    gw.orders[co["order_id"]] = _record(co["order_id"], "Successful")
    enc = _enc_browser_resp(co["order_id"])
    with caplog.at_level(logging.DEBUG, logger="restamp"):
        _post_return(c, "callback", {"encResp": enc})
    assert co["order_id"] in caplog.text
    assert f"payment_id={co['payment_id']}" in caplog.text
    assert enc not in caplog.text and enc[:40] not in caplog.text
    for secret in (WORKING_KEY, STATUS_WORKING_KEY, STATUS_ACCESS_CODE):
        assert secret not in caplog.text


# ---------------------------------------------------------------------------
# Reconciliation
# ---------------------------------------------------------------------------


def _age(session, order_id: str, interval_sql: str) -> None:
    session.execute(
        text(f"UPDATE payments SET created_at = NOW() - INTERVAL {interval_sql} WHERE provider_order_id=:o"),
        {"o": order_id},
    )
    session.commit()


def _isolate_reconcile_window(session) -> None:
    # Push any stray INITIATED rows already in the test DB out of the 5-day
    # window (rolled back with the test), so only this test's rows are seen.
    session.execute(text(
        "UPDATE payments SET created_at = NOW() - INTERVAL 30 DAY "
        "WHERE provider='cca_avenue' AND status='INITIATED'"
    ))
    session.commit()


def test_reconcile_settles_only_rows_inside_window(client, ccavenue_cfg, gw):
    c, session = client
    _isolate_reconcile_window(session)
    _, h = _user(c)
    ok = _checkout(c, h)["order_id"]
    failed = _checkout(c, h)["order_id"]
    waiting = _checkout(c, h)["order_id"]
    too_young = _checkout(c, h)["order_id"]
    too_old = _checkout(c, h)["order_id"]
    gw.orders[ok] = _record(ok, "Shipped")
    gw.orders[failed] = _record(failed, "Auto-Cancelled")
    gw.orders[waiting] = _record(waiting, "Awaited")
    gw.orders[too_young] = _record(too_young, "Successful")
    gw.orders[too_old] = _record(too_old, "Successful")
    for oid in (ok, failed, waiting):
        _age(session, oid, "20 MINUTE")
    _age(session, too_young, "5 MINUTE")
    _age(session, too_old, "6 DAY")

    counts = asyncio.run(cca.reconcile_initiated_payments(session))
    assert counts == {"checked": 3, "success": 1, "failed": 1, "pending": 1, "errors": 0}
    assert _pay_status(session, ok) == "SUCCESS"
    assert _pay_status(session, failed) == "FAILED"
    assert _pay_status(session, waiting) == "INITIATED"
    assert _pay_status(session, too_young) == "INITIATED"
    assert _pay_status(session, too_old) == "INITIATED"
    checked = {json.loads(cca.decrypt(d["enc_request"], STATUS_WORKING_KEY))["order_no"] for d in gw.status_calls()}
    assert checked == {ok, failed, waiting}

    # Idempotent: a second pass only re-checks the still-pending row.
    again = asyncio.run(cca.reconcile_initiated_payments(session))
    assert again == {"checked": 1, "success": 0, "failed": 0, "pending": 1, "errors": 0}


def test_reconcile_gateway_error_leaves_initiated(client, ccavenue_cfg, gw):
    c, session = client
    _isolate_reconcile_window(session)
    _, h = _user(c)
    oid = _checkout(c, h)["order_id"]
    _age(session, oid, "30 MINUTE")
    gw.post_error = httpx.ConnectError("down")
    counts = asyncio.run(cca.reconcile_initiated_payments(session))
    assert counts["errors"] == 1 and counts["checked"] == 1
    assert _pay_status(session, oid) == "INITIATED"


def test_reconcile_skips_when_unconfigured(client, monkeypatch):
    _, session = client
    monkeypatch.setattr(settings, "CCAVENUE_ENABLED", False)
    assert asyncio.run(cca.reconcile_initiated_payments(session))["checked"] == 0


# ---------------------------------------------------------------------------
# confirmOrder (CCAVENUE_AUTO_CONFIRM)
# ---------------------------------------------------------------------------


def test_auto_confirm_off_by_default(client, ccavenue_cfg, gw):
    assert settings.CCAVENUE_AUTO_CONFIRM is False
    c, session = client
    _, h = _user(c)
    oid = _checkout(c, h)["order_id"]
    gw.orders[oid] = _record(oid, "Successful")
    assert _post_return(c, "callback", {"encResp": _enc_browser_resp(oid)}).status_code == 303
    assert _pay_status(session, oid) == "SUCCESS"
    assert gw.confirm_calls == []


def test_auto_confirm_on_confirms_exactly_once(client, ccavenue_cfg, gw, monkeypatch):
    monkeypatch.setattr(settings, "CCAVENUE_AUTO_CONFIRM", True)
    c, session = client
    _, h = _user(c)
    oid = _checkout(c, h)["order_id"]
    gw.orders[oid] = _record(oid, "Successful")
    _post_return(c, "callback", {"encResp": _enc_browser_resp(oid)})
    # Replays (second return, verify, status poll) must not confirm again.
    _post_return(c, "callback", {"encResp": _enc_browser_resp(oid)})
    c.post("/payments/cca-avenue/verify", json={"enc_resp": _enc_browser_resp(oid)}, headers=h)
    assert gw.confirm_calls == [{"order_List": [{"reference_no": f"REF{oid[-10:]}", "amount": "1499.00"}]}]
    assert _pay_status(session, oid) == "SUCCESS"


def test_confirm_order_helper_never_raises(ccavenue_cfg, monkeypatch):
    class _Down:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *e):
            return False

        async def post(self, url, data=None):
            raise httpx.ConnectError("down")

    monkeypatch.setattr(cca, "_client", lambda: _Down())
    assert asyncio.run(cca.confirm_order("ORD1", "REF1", 100)) is False


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ({"Order_Result": {"success_count": 1}}, True),
        ({"success_count": "0", "failed_List": [{"reference_no": "REF1"}]}, False),
    ],
)
def test_confirm_order_parses_result(ccavenue_cfg, monkeypatch, reply, expected):
    fake = FakeGateway()
    fake.confirm_reply = reply
    monkeypatch.setattr(cca, "_client", lambda: fake)
    assert asyncio.run(cca.confirm_order("ORD1", "REF1", 100)) is expected
    assert fake.confirm_calls == [{"order_List": [{"reference_no": "REF1", "amount": "1.00"}]}]


# ---------------------------------------------------------------------------
# Status API: version error message
# ---------------------------------------------------------------------------


def test_51421_logs_clear_version_message(ccavenue_cfg, monkeypatch, caplog):
    class _VersionErr:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *e):
            return False

        async def post(self, url, data=None):
            assert data["version"] == "1.2"
            return _FakeResp(200, urlencode({"status": "1", "enc_response": "Invalid version", "enc_error_code": "51421"}))

    monkeypatch.setattr(cca, "_client", lambda: _VersionErr())
    with caplog.at_level(logging.WARNING, logger="restamp"):
        with pytest.raises(Exception):
            asyncio.run(cca.fetch_order_status("ORD1"))
    assert "CCAVENUE_API_VERSION=1.2" in caplog.text and "order_id=ORD1" in caplog.text
