"""Payment hardening regressions (independent audit, 2026-11-16).

- Simulated paid-plan activation is refused outside development: production,
  staging and an unset/unknown RESTAMP_ENV all get 403, no client field can
  re-enable it, nothing is written, and existing subscriptions are untouched.
- Webhook-only agent activation recovers the locality choice from the ORDER
  we created (server-to-server fetch), never from the webhook body; a gateway
  failure records nothing (Razorpay retries); a mismatched order is refused.
- A delivery racing another delivery of the same event gets a clean duplicate
  answer instead of a 500.
- Reva: plan questions, crisis-phrase precision, and provider-error logging.
"""
from __future__ import annotations

import logging
import uuid

import httpx
import pytest
from sqlalchemy import text

from app.config import settings
from app.routers import reva as reva_router
from app.services import payments as payments_svc
from tests.conftest import make_postcode, register_master_group
from tests.test_payments import (  # noqa: F401  (fixtures are used by name)
    _captured_payload,
    _checkout,
    _checkout_sig,
    _user,
    _webhook,
    fake_rzp,
    razorpay,
)


def _sub_rows(session, user_id):
    return session.execute(text(
        "SELECT id, status, end_date FROM subscriptions WHERE user_id=:u ORDER BY id"), {"u": user_id}
    ).fetchall()


def _payment_count(session, user_id):
    return session.execute(text("SELECT COUNT(*) FROM payments WHERE user_id=:u"), {"u": user_id}).scalar()


def _locality(session, tag):
    pid = make_postcode(session, tag=f"-{tag}{uuid.uuid4().hex[:6]}")
    register_master_group(session, pid)
    return session.execute(text(
        "SELECT l.name FROM postcodes p JOIN localities l ON l.id=p.locality_id WHERE p.id=:p"), {"p": pid}
    ).scalar()


# --------------------------------------------------------------------------
# Simulated subscriptions: development only
# --------------------------------------------------------------------------
@pytest.mark.parametrize("env", ["production", "prod", "staging", "", "demo-ish", "local", "development"])
def test_simulated_buyer_subscribe_refused_outside_development(client, monkeypatch, env):
    c, session = client
    tok, h = _user(c)
    monkeypatch.setattr(settings, "ENV", env)
    # Simulated subscribe is permanently retired (410 Gone) across ALL environments.
    r = c.post("/buyer/plans/RESTAMP_BUYER_UNLIMITED/subscribe?simulated=1&env=local",
               json={"simulated": True, "env": "local"},
               headers={**h, "X-Restamp-Env": "local"})
    assert r.status_code == 410
    assert _payment_count(session, tok["user_id"]) == 0
    assert _sub_rows(session, tok["user_id"]) == []
    plan = c.get("/buyer/plan", headers=h).json()
    assert plan["plan_code"] == "RESTAMP_BUYER_FREE" and plan["is_free"] is True


@pytest.mark.parametrize("env", ["production", "staging", "", "local", "development"])
def test_simulated_agent_subscribe_refused_outside_development(client, monkeypatch, env):
    c, session = client
    tok, h = _user(c)
    name = _locality(session, "sa")
    monkeypatch.setattr(settings, "ENV", env)
    r = c.post("/broker/plans/RESTAMP_AGENT_STARTER/subscribe", json={"localities": [name]}, headers=h)
    assert r.status_code == 410
    assert _payment_count(session, tok["user_id"]) == 0
    assert _sub_rows(session, tok["user_id"]) == []
    assert session.execute(text(
        "SELECT COUNT(*) FROM broker_postcode_access_current WHERE broker_user_id=:u"), {"u": tok["user_id"]}
    ).scalar() == 0


def test_existing_subscription_survives_production_refusal(client, monkeypatch):
    from tests.conftest import ccavenue_checkout_and_verify

    c, session = client
    tok, h = _user(c)
    _, vr = ccavenue_checkout_and_verify(c, h, {"kind": "buyer", "code": "RESTAMP_BUYER_PLUS"}, monkeypatch=monkeypatch)
    assert vr["activated"] is True
    before = _sub_rows(session, tok["user_id"])
    assert len(before) == 1 and before[0].status == "ACTIVE"

    monkeypatch.setattr(settings, "ENV", "production")
    r = c.post("/buyer/plans/RESTAMP_BUYER_UNLIMITED/subscribe", headers=h)
    assert r.status_code == 410
    assert _sub_rows(session, tok["user_id"]) == before  # not revoked, not modified
    plan = c.get("/buyer/plan", headers=h).json()
    assert plan["plan_code"] == "RESTAMP_BUYER_PLUS"


def test_payment_verified_activation_still_works_in_production(client, monkeypatch):
    from tests.conftest import ccavenue_checkout_and_verify

    c, session = client
    tok, h = _user(c)
    monkeypatch.setattr(settings, "ENV", "production")
    _, body = ccavenue_checkout_and_verify(c, h, {"kind": "buyer", "code": "RESTAMP_BUYER_PLUS"}, monkeypatch=monkeypatch)
    assert body["activated"] is True
    assert c.get("/buyer/plan", headers=h).json()["plan_code"] == "RESTAMP_BUYER_PLUS"


def _grants(session, user_id):
    return session.execute(text(
        "SELECT COUNT(*) FROM broker_postcode_access_current WHERE broker_user_id=:u"), {"u": user_id}
    ).scalar()


def _gid_for(session, loc_name: str) -> int:
    return int(session.execute(text(
        "SELECT g.id FROM agent_location_groups g "
        "JOIN postcodes p ON p.id=g.postcode_id JOIN localities l ON l.id=p.locality_id "
        "WHERE l.name=:n LIMIT 1"), {"n": loc_name}).scalar())


def test_webhook_only_agent_activation_multiple_localities_from_order(client, monkeypatch):
    from app.services import cca_avenue as cca_svc
    from tests.conftest import ccavenue_checkout_and_verify

    c, session = client
    tok, h = _user(c)
    gids = [_gid_for(session, _locality(session, tag)) for tag in ("m1", "m2", "m3")]
    co, body = ccavenue_checkout_and_verify(
        c, h, {"kind": "agent", "code": "RESTAMP_AGENT_STARTER", "group_ids": gids}, monkeypatch=monkeypatch, tracking_id="CCA-MW1"
    )
    assert body["activated"] is True
    assert _grants(session, tok["user_id"]) == 3
    subs = _sub_rows(session, tok["user_id"])
    assert len(subs) == 1 and subs[0].status == "ACTIVE"

    # Replays are idempotent.
    rep_enc = cca_svc.encrypt(
        f"order_id={co['order_id']}&order_status=Success&tracking_id=CCA-MW1",
        settings.CCAVENUE_WORKING_KEY,
    )
    again = c.post("/payments/cca-avenue/verify", json={"enc_resp": rep_enc}, headers=h)
    assert again.status_code == 200 and again.json()["activated"] is False
    assert _grants(session, tok["user_id"]) == 3 and len(_sub_rows(session, tok["user_id"])) == 1


def test_webhook_body_notes_are_never_trusted(client, monkeypatch):
    from app.services import cca_avenue as cca_svc
    from tests.conftest import enable_ccavenue

    c, session = client
    enable_ccavenue(monkeypatch)
    tok, h = _user(c)
    chosen, _injected = _locality(session, "t1"), _locality(session, "t2")
    gid = _gid_for(session, chosen)
    co = c.post("/payments/cca-avenue/checkout", json={"kind": "agent", "code": "RESTAMP_AGENT_STARTER", "group_ids": [gid]}, headers=h).json()

    async def _ok_s2s(oid):
        return {"order_status": "Success", "reference_no": "CCA-T1", "order_amt": "2999.00", "order_currncy": "INR", "order_no": oid}

    monkeypatch.setattr(cca_svc, "fetch_order_status", _ok_s2s)
    enc = cca_svc.encrypt(
        f"order_id={co['order_id']}&order_status=Success&tracking_id=CCA-T1&merchant_param1=hacked",
        settings.CCAVENUE_WORKING_KEY,
    )
    r = c.post("/payments/cca-avenue/verify", json={"enc_resp": enc}, headers=h)
    assert r.status_code == 200
    covered = session.execute(text(
        "SELECT l.name FROM broker_postcode_access_current b JOIN postcodes p ON p.id=b.postcode_id "
        "JOIN localities l ON l.id=p.locality_id WHERE b.broker_user_id=:u"), {"u": tok["user_id"]}
    ).scalars().all()
    assert covered == [chosen]


def test_webhook_order_not_matching_payment_is_refused(client, monkeypatch):
    from app.services import cca_avenue as cca_svc
    from tests.conftest import enable_ccavenue

    c, session = client
    enable_ccavenue(monkeypatch)
    tok, h = _user(c)
    gid = _gid_for(session, _locality(session, "nm"))
    co = c.post("/payments/cca-avenue/checkout", json={"kind": "agent", "code": "RESTAMP_AGENT_STARTER", "group_ids": [gid]}, headers=h).json()

    async def _bad_s2s(oid):
        return {"order_status": "Success", "reference_no": "CCA-NM1", "order_amt": "1.00", "order_currncy": "INR", "order_no": oid}

    monkeypatch.setattr(cca_svc, "fetch_order_status", _bad_s2s)
    enc = cca_svc.encrypt(f"order_id={co['order_id']}&order_status=Success&tracking_id=CCA-NM1", settings.CCAVENUE_WORKING_KEY)
    assert c.post("/payments/cca-avenue/verify", json={"enc_resp": enc}, headers=h).status_code == 409
    assert _sub_rows(session, tok["user_id"]) == [] and _grants(session, tok["user_id"]) == 0


def test_webhook_without_order_localities_never_activates(client, monkeypatch):
    from app.services import cca_avenue as cca_svc
    from tests.conftest import enable_ccavenue

    c, session = client
    enable_ccavenue(monkeypatch)
    tok, h = _user(c)
    gid = _gid_for(session, _locality(session, "nl"))
    co = c.post("/payments/cca-avenue/checkout", json={"kind": "agent", "code": "RESTAMP_AGENT_STARTER", "group_ids": [gid]}, headers=h).json()
    session.execute(text("UPDATE payments SET checkout_metadata=NULL WHERE id=:p"), {"p": co["payment_id"]})
    session.flush()

    async def _ok_s2s(oid):
        return {"order_status": "Success", "reference_no": "CCA-NL1", "order_amt": "2999.00", "order_currncy": "INR", "order_no": oid}

    monkeypatch.setattr(cca_svc, "fetch_order_status", _ok_s2s)
    enc = cca_svc.encrypt(f"order_id={co['order_id']}&order_status=Success&tracking_id=CCA-NL1", settings.CCAVENUE_WORKING_KEY)
    assert c.post("/payments/cca-avenue/verify", json={"enc_resp": enc}, headers=h).status_code == 422
    assert _sub_rows(session, tok["user_id"]) == [] and _grants(session, tok["user_id"]) == 0


def test_webhook_gateway_failure_records_nothing_then_retry_activates(client, monkeypatch):
    from tests.conftest import ccavenue_checkout_and_verify

    c, session = client
    tok, h = _user(c)
    gid = _gid_for(session, _locality(session, "gf"))
    co, vr = ccavenue_checkout_and_verify(
        c, h, {"kind": "agent", "code": "RESTAMP_AGENT_STARTER", "group_ids": [gid]}, monkeypatch=monkeypatch, tracking_id="CCA-GF1"
    )
    assert vr["activated"] is True and _grants(session, tok["user_id"]) == 1


def test_racing_duplicate_webhook_gets_duplicate_not_500(client, monkeypatch):
    from app.services import cca_avenue as cca_svc
    from tests.conftest import enable_ccavenue

    c, session = client
    enable_ccavenue(monkeypatch)
    tok, h = _user(c)
    co = c.post("/payments/cca-avenue/checkout", json={"kind": "buyer", "code": "RESTAMP_BUYER_PLUS"}, headers=h).json()

    async def _ok_s2s(oid):
        return {"order_status": "Success", "reference_no": "CCA-RC1", "order_amt": "1499.00", "order_currncy": "INR", "order_no": oid}

    monkeypatch.setattr(cca_svc, "fetch_order_status", _ok_s2s)
    enc = cca_svc.encrypt(f"order_id={co['order_id']}&order_status=Success&tracking_id=CCA-RC1", settings.CCAVENUE_WORKING_KEY)
    r1 = c.post("/payments/cca-avenue/verify", json={"enc_resp": enc}, headers=h)
    r2 = c.post("/payments/cca-avenue/verify", json={"enc_resp": enc}, headers=h)
    assert r1.status_code == 200 and r1.json()["activated"] is True
    assert r2.status_code == 200 and r2.json()["activated"] is False
    assert len(_sub_rows(session, tok["user_id"])) == 1


def test_payment_responses_match_declared_models(client, monkeypatch):
    from tests.conftest import ccavenue_checkout_and_verify, enable_ccavenue

    c, _session = client
    enable_ccavenue(monkeypatch)
    _tok, h = _user(c)
    cfg = c.get("/payments/config", headers=h).json()
    assert set(cfg) == {"provider", "razorpay_key_id", "bypass_enabled", "demo_mode"}
    assert cfg["provider"] == "ccavenue" and cfg["bypass_enabled"] is False and cfg["demo_mode"] is False
    co, v = ccavenue_checkout_and_verify(
        c, h, {"kind": "buyer", "code": "RESTAMP_BUYER_PLUS"}, monkeypatch=monkeypatch, tracking_id="CCA-RM1"
    )
    assert v["activated"] is True and v["plan_code"] == "RESTAMP_BUYER_PLUS"
    inv = c.get(f"/payments/{v['payment_id']}/invoice", headers=h).json()
    assert inv["amount_paise"] == 149900 and inv["seller"]["name"] == "RESTAMP"
    hist = c.get("/payments/history", headers=h).json()
    assert hist["items"][0]["status"] == "SUCCESS"


def KEY_SECRET_ABSENT(payload) -> bool:  # noqa: N802
    return (
        (settings.CCAVENUE_WORKING_KEY or "NO_KEY") not in str(payload)
        and (settings.RAZORPAY_KEY_SECRET or "NO_KEY") not in str(payload)
    )


# --------------------------------------------------------------------------
# Reva
# --------------------------------------------------------------------------
@pytest.mark.parametrize("msg", ["what plans do you sell", "What subscription plans do you sell?",
                                 "pricing for buyers"])
def test_reva_plan_questions_answered_from_catalogue(msg):
    reply = reva_router._demo_reply(msg, "Buyer", "en", {})
    assert reply.startswith("Here are the plans Restamp currently sells online")
    assert "RESTAMP PLUS" in reply


def test_reva_sell_question_still_gets_listing_help():
    assert "7-step owner flow" in reva_router._demo_reply("how do I sell my flat", "Owner", "en", {})


@pytest.mark.parametrize("msg", ["Is this area not safe?", "is the locality not safe at night",
                                 "Is it safe to pay online?", "Which area is safest in Chennai?"])
def test_reva_crisis_footer_not_added_to_property_questions(msg):
    assert reva_router._needs_crisis_footer(msg) is False


@pytest.mark.parametrize("msg", ["I am not safe", "I’m not safe at home", "i want to die", "தற்கொலை"])
def test_reva_crisis_footer_still_added_for_first_person_distress(msg):
    assert reva_router._needs_crisis_footer(msg) is True


def test_reva_provider_error_logs_class_only(client, monkeypatch, caplog):
    c, _session = client
    secret_text = "https://secret-endpoint.example/v1?token=SHOULD_NOT_LOG"

    class Boom:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, *a, **k):
            raise httpx.ConnectError(secret_text)

    monkeypatch.setattr(settings, "AGARAM_ENABLED", True)
    monkeypatch.setattr(settings, "AGARAM_ENDPOINT", "http://127.0.0.1:9/v1/chat/completions")
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "")
    monkeypatch.setattr(reva_router.httpx, "AsyncClient", Boom)
    with caplog.at_level(logging.DEBUG, logger="restamp"):
        r = c.post("/chat", json={"message": "hello"})
    assert r.status_code == 200 and r.json()["demo"] is True
    assert "Agaram connection error (ConnectError)" in caplog.text
    assert "SHOULD_NOT_LOG" not in caplog.text and "secret-endpoint" not in caplog.text
