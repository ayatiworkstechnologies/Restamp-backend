"""CCAvenue orderStatusTracker response mapping.

The S2S Status API reports paid orders as "Successful"/"Shipped" (not the
browser callback's "Success"), spells currency as "order_currncy" (samples) or
"order_curr" (docs), may carry an inner {"status":1,"error_code":...} inside the
decrypted JSON, and reports outer errors as enc_error_code. "No record yet"
codes (51313, 51308) must read as pending, never as failure or 502.

All HTTP is mocked; nothing reaches CCAvenue.
"""
from __future__ import annotations

import asyncio
import json
import logging

import pytest
from fastapi import HTTPException
from sqlalchemy import text

from app.services import cca_avenue as cca
from tests.test_cca_avenue_payments import (  # noqa: F401  (pytest fixtures)
    STATUS_WORKING_KEY,
    _enc_browser_resp,
    _FakeResp,
    _user,
    ccavenue_cfg,
    fake_ccav,
)

BASE = {"order_no": "ORD1", "reference_no": "113", "order_amt": 1499.0}


def _bucket(raw: str) -> str | None:
    n = cca._norm_status(raw)
    for name, group in (("S", cca._SUCCESS_STATUSES), ("F", cca._FAILURE_STATUSES), ("P", cca._PENDING_STATUSES)):
        if n in group:
            return name
    return None


# ---------------------------------------------------------------------------
# Status classification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "bucket"),
    [
        ("Successful", "S"), ("Shipped", "S"), ("Success", "S"), (" SUCCESSFUL ", "S"),
        ("Aborted", "F"), ("Unsuccessful", "F"), ("Cancelled", "F"), ("Invalid", "F"),
        ("Fraud", "F"), ("Auto-Cancelled", "F"), ("Auto-Reversed", "F"), ("Refunded", "F"),
        ("System refund", "F"), ("System  Refund", "F"), ("Chargeback", "F"), ("Failure", "F"),
        ("Awaited", "P"), ("Initiated", "P"), ("Pending", "P"),
        ("SomethingNew", None), ("", None),
    ],
)
def test_order_status_classification(raw, bucket):
    assert _bucket(raw) == bucket


def test_extract_keeps_raw_status_for_event_ids():
    st, *_ = cca._extract_s2s_fields({**BASE, "order_status": "Successful"})
    assert st == "Successful"


@pytest.mark.parametrize("key", ["order_currncy", "order_curr", "order_currency", "currency"])
def test_currency_key_variants(key):
    *_, amt, cur = cca._extract_s2s_fields({**BASE, "order_status": "Successful", key: "inr"})
    assert cur == "INR"
    assert amt == 149900


@pytest.mark.parametrize(("raw", "paise"), [(1.0, 100), (1499.0, 149900), (1499.99, 149999), ("1499.00", 149900)])
def test_amount_json_number_and_string(raw, paise):
    assert cca._parse_amount_paise(json.loads(json.dumps({"a": raw}))["a"]) == paise


def test_safe_error_desc_redacts_and_truncates():
    out = cca._safe_error_desc("bad for a@b.com phone 9876543210 " + "x" * 300)
    assert "a@b.com" not in out and "9876543210" not in out
    assert len(out) == 120


# ---------------------------------------------------------------------------
# fetch_order_status: inner and outer error handling
# ---------------------------------------------------------------------------


class _Api:
    def __init__(self, body: str):
        self.body = body
        self.calls = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, data=None):
        self.calls += 1
        return _FakeResp(200, self.body)


def _enc(obj) -> str:
    return cca.encrypt(json.dumps(obj), STATUS_WORKING_KEY)


def _fetch(monkeypatch, body: str, order_id: str = "ORD1") -> dict:
    monkeypatch.setattr(cca, "_client", lambda: _Api(body))
    return asyncio.run(cca.fetch_order_status(order_id))


@pytest.mark.parametrize("code", ["51313", "51308"])
@pytest.mark.parametrize("nested", [False, True])
def test_inner_no_record_is_pending(ccavenue_cfg, monkeypatch, code, nested):
    inner = {"status": 1, "error_code": code, "error_desc": "No record found"}
    body = {"Order_Status_Result": inner} if nested else inner
    res = _fetch(monkeypatch, f"status=0&enc_response={_enc(body)}")
    assert res["order_no"] == "ORD1"
    assert _bucket(res["order_status"]) == "P"


@pytest.mark.parametrize("code", ["51313", "51308"])
def test_outer_enc_error_code_no_record_is_pending(ccavenue_cfg, monkeypatch, code):
    res = _fetch(monkeypatch, f"status=1&enc_response=No+record&enc_error_code={code}")
    assert _bucket(res["order_status"]) == "P"


def test_outer_error_reads_enc_error_code(ccavenue_cfg, monkeypatch, caplog):
    with caplog.at_level(logging.WARNING, logger="restamp"):
        with pytest.raises(HTTPException) as exc:
            _fetch(monkeypatch, "status=1&enc_response=Access_code%3A+Invalid+Parameter&enc_error_code=51407")
    assert exc.value.status_code == 502
    assert "error_code=51407" in caplog.text


def test_inner_other_error_is_502_and_logs_safe_desc(ccavenue_cfg, monkeypatch, caplog):
    inner = {"status": 1, "error_code": "51999", "error_desc": "Oops for user@x.in 9876543210 " + "y" * 300}
    with caplog.at_level(logging.WARNING, logger="restamp"):
        with pytest.raises(HTTPException) as exc:
            _fetch(monkeypatch, f"status=0&enc_response={_enc(inner)}")
    assert exc.value.status_code == 502
    assert "error_code=51999" in caplog.text
    assert "user@x.in" not in caplog.text and "9876543210" not in caplog.text
    assert "y" * 121 not in caplog.text


@pytest.mark.parametrize("wrapper", ["flat", "nested", "nested_with_outer_status0"])
def test_successful_payload_passes_through(ccavenue_cfg, monkeypatch, wrapper):
    rec = {**BASE, "order_status": "Successful", "order_currncy": "INR"}
    body = {
        "flat": {**rec, "status": 0},
        "nested": {"Order_Status_Result": rec},
        "nested_with_outer_status0": {"status": 0, "Order_Status_Result": {**rec, "status": 0}},
    }[wrapper]
    res = _fetch(monkeypatch, f"status=0&enc_response={_enc(body)}")
    assert res["order_status"] == "Successful"


# ---------------------------------------------------------------------------
# End to end through /verify (mock gateway)
# ---------------------------------------------------------------------------


def _checkout(c, h) -> str:
    r = c.post("/payments/cca-avenue/checkout", json={"kind": "buyer", "code": "RESTAMP_BUYER_PLUS"}, headers=h)
    assert r.status_code == 200, r.text
    return r.json()["order_id"]


def _record(order_id: str, order_status: str, currency_key: str = "order_currncy", **extra) -> dict:
    return {
        "order_no": order_id,
        "reference_no": f"REF_{order_id[-8:]}",
        "order_status": order_status,
        "order_amt": 1499.0,
        currency_key: "INR",
        **extra,
    }


@pytest.mark.parametrize(
    ("s2s_status", "currency_key"),
    [("Successful", "order_currncy"), ("Shipped", "order_curr")],
)
def test_verify_activates_on_real_s2s_success_values(client, ccavenue_cfg, fake_ccav, s2s_status, currency_key):
    c, session = client
    tok, h = _user(c)
    order_id = _checkout(c, h)
    fake_ccav.orders[order_id] = _record(order_id, s2s_status, currency_key)
    r = c.post("/payments/cca-avenue/verify", json={"enc_resp": _enc_browser_resp(order_id)}, headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "SUCCESS"
    assert r.json()["activated"] is True
    assert session.execute(
        text("SELECT COUNT(*) FROM subscriptions WHERE user_id=:u"), {"u": tok["user_id"]}
    ).scalar() >= 1


@pytest.mark.parametrize("s2s_status", ["Aborted", "Unsuccessful"])
def test_verify_marks_failed_on_s2s_failure_values(client, ccavenue_cfg, fake_ccav, s2s_status):
    c, _ = client
    _, h = _user(c)
    order_id = _checkout(c, h)
    fake_ccav.orders[order_id] = _record(order_id, s2s_status)
    r = c.post("/payments/cca-avenue/verify", json={"enc_resp": _enc_browser_resp(order_id, "Success")}, headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "FAILED"
    assert r.json()["activated"] is False


def test_verify_no_record_keeps_payment_initiated(client, ccavenue_cfg, monkeypatch):
    c, _ = client
    _, h = _user(c)
    order_id = _checkout(c, h)
    body = f"status=0&enc_response={_enc({'status': 1, 'error_code': '51313'})}"
    monkeypatch.setattr(cca, "_client", lambda: _Api(body))
    r = c.post("/payments/cca-avenue/verify", json={"enc_resp": _enc_browser_resp(order_id)}, headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "INITIATED"
    assert r.json()["activated"] is False


@pytest.mark.parametrize("reversal", ["Refunded", "Chargeback", "Auto-Reversed", "System refund"])
def test_reversal_after_success_warns_without_state_change(
    client, ccavenue_cfg, fake_ccav, caplog, reversal
):
    c, session = client
    _, h = _user(c)
    order_id = _checkout(c, h)
    fake_ccav.orders[order_id] = _record(order_id, "Successful")
    assert c.post(
        "/payments/cca-avenue/verify", json={"enc_resp": _enc_browser_resp(order_id)}, headers=h
    ).json()["status"] == "SUCCESS"

    fake_ccav.orders[order_id] = _record(order_id, reversal)
    with caplog.at_level(logging.WARNING, logger="restamp"):
        r = c.post("/payments/cca-avenue/verify", json={"enc_resp": _enc_browser_resp(order_id)}, headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "SUCCESS"
    assert "reversal for a SUCCESS payment" in caplog.text
    assert session.execute(
        text("SELECT status FROM payments WHERE provider_order_id=:o"), {"o": order_id}
    ).scalar() == "SUCCESS"
