"""CCAvenue credential separation: website pair vs. server-IP Status API pair.

CCAvenue's M.A.R.S. portal issues one Access Code / Working Key pair per
registered origin. The website pair drives browser checkout and the browser
callback; the DoWebTrans ``orderStatusTracker`` S2S call must use the pair
bound to the whitelisted server IP (the website pair is rejected there with
error 51407 "Access_code: Invalid Parameter").

These tests prove each operation uses the right pair, that the pairs never
leak into each other, and that a missing Status API pair fails closed (no
fallback to the website pair). All HTTP is mocked; nothing reaches CCAvenue.
"""
from __future__ import annotations

import asyncio
import json
import logging
from urllib.parse import parse_qsl

import pytest
from fastapi import HTTPException
from sqlalchemy import text

from app.config import settings
from app.services import cca_avenue
from tests.test_cca_avenue_payments import (  # noqa: F401  (pytest fixtures)
    ACCESS_CODE,
    STATUS_ACCESS_CODE,
    STATUS_WORKING_KEY,
    WORKING_KEY,
    _enc_browser_resp,
    _FakeResp,
    _user,
    ccavenue_cfg,
    fake_ccav,
)


class _RecordingStatusAPI:
    """Mock DoWebTrans that records the raw form and replies with a chosen key."""

    def __init__(self, reply_key: str, record: dict | None = None):
        self.reply_key = reply_key
        self.record = record
        self.calls: list[dict] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, data=None):
        self.calls.append(dict(data or {}))
        record = self.record or {"order_no": "ORDSEP1", "order_status": "Awaited"}
        enc = cca_avenue.encrypt(json.dumps(record), self.reply_key)
        return _FakeResp(200, f"status=0&enc_response={enc}")


def _fetch(order_id: str = "ORDSEP1") -> dict:
    return asyncio.run(cca_avenue.fetch_order_status(order_id))


# ---------------------------------------------------------------------------
# 1. Checkout keeps using the website pair
# ---------------------------------------------------------------------------


def test_checkout_uses_website_access_code_and_working_key(client, ccavenue_cfg):
    c, _ = client
    _, h = _user(c)
    r = c.post("/payments/cca-avenue/checkout", json={"kind": "buyer", "code": "RESTAMP_BUYER_PLUS"}, headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["access_code"] == ACCESS_CODE
    params = dict(parse_qsl(cca_avenue.decrypt(body["enc_request"], WORKING_KEY)))
    assert params["order_id"] == body["order_id"]
    # Not encrypted with the Status API key, and no Status API value leaks.
    with pytest.raises(cca_avenue.CCAvenueError):
        cca_avenue.decrypt(body["enc_request"], STATUS_WORKING_KEY)
    assert STATUS_ACCESS_CODE not in r.text
    assert STATUS_WORKING_KEY not in r.text


# ---------------------------------------------------------------------------
# 2. Browser callback / verify keep decrypting with the website key
# ---------------------------------------------------------------------------


def test_browser_callback_decrypts_with_website_key_only(client, ccavenue_cfg, fake_ccav):
    c, _ = client
    _, h = _user(c)
    order_id = c.post(
        "/payments/cca-avenue/checkout", json={"kind": "buyer", "code": "RESTAMP_BUYER_PLUS"}, headers=h
    ).json()["order_id"]
    fake_ccav.orders[order_id] = {"order_no": order_id, "order_status": "Awaited"}

    # Website-key encResp is accepted (and triggers the S2S check).
    ok = c.post("/payments/cca-avenue/verify", json={"enc_resp": _enc_browser_resp(order_id)}, headers=h)
    assert ok.status_code == 200, ok.text
    cb = c.post(
        "/payments/cca-avenue/callback",
        data={"encResp": _enc_browser_resp(order_id)},
        follow_redirects=False,
    )
    assert cb.status_code in (200, 303)
    assert len(fake_ccav.calls) == 2

    # An encResp encrypted with the Status API key is NOT a valid browser payload.
    wrong = cca_avenue.encrypt(f"order_id={order_id}&order_status=Success", STATUS_WORKING_KEY)
    bad = c.post("/payments/cca-avenue/verify", json={"enc_resp": wrong}, headers=h)
    assert bad.status_code >= 400
    assert len(fake_ccav.calls) == 2  # rejected before any S2S call


# ---------------------------------------------------------------------------
# 3, 4, 8. DoWebTrans uses the Status API pair; website pair never leaks in
# ---------------------------------------------------------------------------


def test_dowebtrans_uses_status_access_code_and_encrypts_with_status_key(ccavenue_cfg, monkeypatch):
    api = _RecordingStatusAPI(STATUS_WORKING_KEY)
    monkeypatch.setattr(cca_avenue, "_client", lambda: api)
    payload = _fetch("ORDSEP1")
    assert payload["order_no"] == "ORDSEP1"

    (form,) = api.calls
    assert form["command"] == "orderStatusTracker"
    assert form["access_code"] == STATUS_ACCESS_CODE
    inner = json.loads(cca_avenue.decrypt(form["enc_request"], STATUS_WORKING_KEY))
    assert inner["order_no"] == "ORDSEP1"

    # No website credential anywhere in the S2S request.
    with pytest.raises(cca_avenue.CCAvenueError):
        cca_avenue.decrypt(form["enc_request"], WORKING_KEY)
    raw = json.dumps(form)
    assert ACCESS_CODE not in raw
    assert WORKING_KEY not in raw
    assert STATUS_WORKING_KEY not in raw  # the key itself is never transmitted


# ---------------------------------------------------------------------------
# 5. Status API response is decrypted with the Status API key
# ---------------------------------------------------------------------------


def test_status_response_decrypted_with_status_key(ccavenue_cfg, monkeypatch):
    monkeypatch.setattr(cca_avenue, "_client", lambda: _RecordingStatusAPI(STATUS_WORKING_KEY))
    assert _fetch()["order_status"] == "Awaited"


def test_status_response_encrypted_with_website_key_is_rejected(ccavenue_cfg, monkeypatch):
    monkeypatch.setattr(cca_avenue, "_client", lambda: _RecordingStatusAPI(WORKING_KEY))
    with pytest.raises(HTTPException) as exc:
        _fetch()
    assert exc.value.status_code == 502


def test_website_access_code_is_refused_by_gateway_mock(client, ccavenue_cfg, fake_ccav, monkeypatch):
    """Regression for 51407: if the website code were sent, verification fails."""
    monkeypatch.setattr(settings, "CCAVENUE_STATUS_API_ACCESS_CODE", ACCESS_CODE)
    with pytest.raises(HTTPException) as exc:
        _fetch()
    assert exc.value.status_code == 502


# ---------------------------------------------------------------------------
# 6. Missing Status API credentials fail closed (no fallback)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("setting", "expected_missing"),
    [
        ("CCAVENUE_STATUS_API_ACCESS_CODE", ("CCAVENUE_STATUS_API_ACCESS_CODE",)),
        ("CCAVENUE_STATUS_API_WORKING_KEY", ("CCAVENUE_STATUS_API_WORKING_KEY",)),
    ],
)
def test_missing_status_credentials_fail_closed(
    client, ccavenue_cfg, monkeypatch, caplog, setting, expected_missing
):
    monkeypatch.setattr(settings, setting, "  ")
    state = cca_avenue.availability()
    assert state.status == cca_avenue.CCAvenueConfigStatus.MISSING_CREDENTIALS
    assert state.missing_fields == expected_missing
    assert cca_avenue.configured() is False

    # Checkout is refused before a payment row exists or money moves.
    c, session = client
    tok, h = _user(c)
    r = c.post("/payments/cca-avenue/checkout", json={"kind": "buyer", "code": "RESTAMP_BUYER_PLUS"}, headers=h)
    assert r.status_code == 503
    assert session.execute(
        text("SELECT COUNT(*) FROM payments WHERE user_id=:u"), {"u": tok["user_id"]}
    ).scalar() == 0

    # Direct S2S call refuses without contacting the gateway or falling back.
    api = _RecordingStatusAPI(WORKING_KEY)
    monkeypatch.setattr(cca_avenue, "_client", lambda: api)
    with caplog.at_level(logging.DEBUG, logger="restamp"):
        with pytest.raises(HTTPException) as exc:
            _fetch()
    assert exc.value.status_code == 503
    assert api.calls == []
    assert expected_missing[0] in caplog.text
    for secret in (ACCESS_CODE, WORKING_KEY, STATUS_ACCESS_CODE, STATUS_WORKING_KEY):
        assert secret not in caplog.text
        assert secret not in str(exc.value.detail)
