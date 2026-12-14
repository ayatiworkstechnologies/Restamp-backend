"""Refresh-token lifecycle coverage (rollback-isolated on local test DB).

Covers:
- Default configuration (30 min access JWT preserved, 30-day refresh default + validation)
- OTP issuance returns opaque refresh_token + persists SHA-256 hash & unique JTI only
- Valid refresh succeeds and rotates both access and refresh tokens (new JTI)
- Replay of previous refresh token rejected (401)
- Expired, revoked, unknown, and blank refresh tokens rejected (401)
- Raw refresh tokens cannot be used as Bearer access tokens
- Logout revokes all active refresh tokens (idempotent) and blocks subsequent refresh
- Disabled accounts (`suspended` / `closed`) cannot refresh (403, nothing rotated/issued)
- Buyer / Owner / Dealer (`BROKER`) role preserved and updated across refresh
- Concurrent refresh calls cannot reuse a single token (both atomic guard and
  real multi-connection Barrier test when disposable DB is active)
- Raw tokens are never written to application logs
"""
from datetime import timedelta
import logging
import os
import threading

from fastapi import HTTPException
import pytest
from sqlalchemy import text

from app import config as config_module
from app.db import SessionLocal, engine
from app.models import RefreshToken
from app.services import refresh_tokens as rt_svc
from tests.conftest import auth_header, register_phone

PHONE_BASE = "+9161110000"


def _row_by_hash(session, raw_token: str) -> RefreshToken | None:
    session.expire_all()
    h = rt_svc.hash_refresh_token(raw_token)
    return session.query(RefreshToken).filter(RefreshToken.token_hash == h).first()


def test_config_defaults_and_validation(monkeypatch):
    assert config_module.settings.JWT_EXPIRE_MINUTES == 30
    assert config_module.settings.REFRESH_TOKEN_EXPIRE_MINUTES == 43200

    monkeypatch.setattr(config_module.settings, "ENV", "local")
    monkeypatch.setattr(config_module.settings, "REFRESH_TOKEN_EXPIRE_MINUTES", 0)
    with pytest.raises(RuntimeError, match="RESTAMP_REFRESH_TOKEN_EXPIRE_MINUTES"):
        config_module.validate_security_config()


def test_otp_login_issues_refresh_token_and_never_stores_raw(client, caplog):
    c, session = client
    with caplog.at_level(logging.DEBUG):
        tok = register_phone(c, f"{PHONE_BASE}01")

    raw_rt = tok.get("refresh_token")
    assert isinstance(raw_rt, str) and len(raw_rt) >= 32
    assert raw_rt != tok["access_token"]
    assert tok["token_type"] == "bearer"
    assert tok["expires_in"] == 30 * 60
    assert tok["role"] is None
    assert tok["pending_role"] is None

    row = _row_by_hash(session, raw_rt)
    assert row is not None
    assert row.user_id == tok["user_id"]
    assert row.token_hash == rt_svc.hash_refresh_token(raw_rt)
    assert row.token_hash != raw_rt
    assert row.jti.startswith("rt-") and row.jti != raw_rt
    assert row.created_at is not None and row.expires_at is not None
    assert row.revoked_at is None
    delta_secs = (row.expires_at - row.created_at).total_seconds()
    assert abs(delta_secs - (43200 * 60)) <= 5

    # Opaque refresh token must never be accepted as a Bearer access JWT.
    assert c.get("/auth/me", headers=auth_header(raw_rt)).status_code == 401
    # Never logged.
    assert raw_rt not in caplog.text and tok["access_token"] not in caplog.text


def test_refresh_rotates_tokens_and_rejects_replay(client, caplog):
    c, session = client
    tok1 = register_phone(c, f"{PHONE_BASE}02")
    rt1 = tok1["refresh_token"]
    row1 = _row_by_hash(session, rt1)
    assert row1 is not None

    with caplog.at_level(logging.DEBUG):
        r = c.post("/auth/refresh", json={"refresh_token": rt1})
    assert r.status_code == 200, r.text
    tok2 = r.json()
    rt2 = tok2["refresh_token"]

    assert rt2 and rt2 != rt1
    assert tok2["access_token"]
    assert tok2["token_type"] == "bearer"
    assert tok2["expires_in"] == 30 * 60
    assert tok2["user_id"] == tok1["user_id"]
    assert tok2["role"] is None
    assert tok2["pending_role"] is None

    session.expire_all()
    row1_after = session.get(RefreshToken, row1.id)
    row2 = _row_by_hash(session, rt2)
    assert row1_after.revoked_at is not None
    assert row2 is not None and row2.revoked_at is None
    assert row2.jti != row1.jti
    assert row2.token_hash != row1.token_hash

    # Rotated access token works on protected endpoints.
    assert c.get("/auth/me", headers=auth_header(tok2["access_token"])).status_code == 200

    # Replay of previous refresh token fails cleanly with 401.
    replay = c.post("/auth/refresh", json={"refresh_token": rt1})
    assert replay.status_code == 401
    assert rt1 not in caplog.text and rt2 not in caplog.text


def test_expired_revoked_and_unknown_refresh_tokens_rejected(client):
    c, session = client

    # Unknown / malformed tokens -> 401 (empty -> 422 validation)
    assert c.post("/auth/refresh", json={"refresh_token": "not-a-valid-token"}).status_code == 401
    assert c.post("/auth/refresh", json={"refresh_token": ""}).status_code == 422

    # Expired token -> 401
    tok_exp = register_phone(c, f"{PHONE_BASE}03")
    row_exp = _row_by_hash(session, tok_exp["refresh_token"])
    row_exp.expires_at = rt_svc._utcnow() - timedelta(seconds=1)
    session.commit()
    assert (
        c.post("/auth/refresh", json={"refresh_token": tok_exp["refresh_token"]}).status_code == 401
    )

    # Manually revoked token -> 401
    tok_rev = register_phone(c, f"{PHONE_BASE}04")
    row_rev = _row_by_hash(session, tok_rev["refresh_token"])
    row_rev.revoked_at = rt_svc._utcnow()
    session.commit()
    assert (
        c.post("/auth/refresh", json={"refresh_token": tok_rev["refresh_token"]}).status_code == 401
    )


def test_logout_revokes_session_idempotently(client):
    c, session = client
    tok = register_phone(c, f"{PHONE_BASE}05")
    rt = tok["refresh_token"]
    h = auth_header(tok["access_token"])

    r1 = c.post("/auth/logout", headers=h)
    assert r1.status_code == 204
    # Idempotent if called again cleanly
    assert c.post("/auth/logout", headers=h).status_code == 204

    row = _row_by_hash(session, rt)
    assert row is not None and row.revoked_at is not None
    assert c.post("/auth/refresh", json={"refresh_token": rt}).status_code == 401


@pytest.mark.parametrize("status_val", ["suspended", "closed"])
def test_disabled_user_cannot_refresh(client, status_val):
    c, session = client
    tok = register_phone(c, f"{PHONE_BASE}06")
    rt = tok["refresh_token"]

    session.execute(
        text("UPDATE users SET status=:s WHERE id=:u"),
        {"s": status_val, "u": tok["user_id"]},
    )
    session.commit()
    session.expire_all()

    r = c.post("/auth/refresh", json={"refresh_token": rt})
    assert r.status_code == 403
    assert "access_token" not in r.text and "refresh_token" not in r.text

    # Existing row must remain untouched (no new replacement row minted)
    count = session.execute(
        text("SELECT COUNT(*) FROM refresh_tokens WHERE user_id=:u AND revoked_at IS NULL"),
        {"u": tok["user_id"]},
    ).scalar()
    assert count == 1


def test_roles_preserved_across_refresh_for_buyer_owner_dealer(client):
    from tests.conftest import grant_test_role

    c, session = client
    tok = register_phone(c, f"{PHONE_BASE}07")
    rt = tok["refresh_token"]
    h = auth_header(tok["access_token"])
    for r_name in ("BUYER", "OWNER", "BROKER"):
        grant_test_role(c, tok["user_id"], r_name)

    # Switch to OWNER, then refresh -> response & new JWT carry OWNER
    assert c.post("/users/me/role", json={"role": "OWNER"}, headers=h).status_code == 200
    ref_owner = c.post("/auth/refresh", json={"refresh_token": rt})
    assert ref_owner.status_code == 200
    owner_body = ref_owner.json()
    assert owner_body["role"] == "OWNER"
    h_owner = auth_header(owner_body["access_token"])
    assert c.get("/owner/vault", headers=h_owner).status_code == 200
    assert c.get("/auth/me", headers=h_owner).json()["role"] == "OWNER"

    # Switch to BROKER (Dealer), then refresh -> response & new JWT carry BROKER
    assert c.post("/users/me/role", json={"role": "BROKER"}, headers=h_owner).status_code == 200
    ref_broker = c.post("/auth/refresh", json={"refresh_token": owner_body["refresh_token"]})
    assert ref_broker.status_code == 200
    broker_body = ref_broker.json()
    assert broker_body["role"] == "BROKER"
    h_broker = auth_header(broker_body["access_token"])
    assert c.get("/broker/scope", headers=h_broker).status_code == 200

    # Switch back to BUYER -> refresh preserves BUYER
    assert c.post("/users/me/role", json={"role": "BUYER"}, headers=h_broker).status_code == 200
    ref_buyer = c.post("/auth/refresh", json={"refresh_token": broker_body["refresh_token"]})
    assert ref_buyer.status_code == 200
    assert ref_buyer.json()["role"] == "BUYER"
    assert c.get("/buyer/welcome", headers=auth_header(ref_buyer.json()["access_token"])).status_code == 200


def test_atomic_single_use_guard_prevents_double_rotation(client):
    """Simulate a concurrent second caller hitting an already-consumed token."""
    c, session = client
    tok = register_phone(c, f"{PHONE_BASE}08")
    rt = tok["refresh_token"]

    uid, new_rt, _ = rt_svc.rotate_refresh_token(session, rt)
    session.commit()
    assert uid == tok["user_id"] and new_rt != rt

    with pytest.raises(HTTPException) as exc:
        rt_svc.rotate_refresh_token(session, rt)
    assert exc.value.status_code == 401


@pytest.mark.skipif(
    os.environ.get("RESTAMP_TEST_REQUIRE_DISPOSABLE") != "1",
    reason="commits real rows across threads: runs only against disposable test database",
)
def test_real_concurrent_refresh_exactly_one_wins():
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO users (display_name) VALUES ('RT concurrency')"))
        uid = conn.execute(text("SELECT LAST_INSERT_ID()")).scalar()
        conn.execute(
            text("INSERT INTO user_current_role (user_id, role) VALUES (:u, 'BUYER')"),
            {"u": uid},
        )

    db_seed = SessionLocal()
    try:
        raw_rt, _ = rt_svc.create_refresh_token(db_seed, uid)
        db_seed.commit()
    finally:
        db_seed.close()

    barrier = threading.Barrier(2, timeout=20)
    outcomes: list[object] = []
    lock = threading.Lock()

    def worker():
        db = SessionLocal()
        try:
            barrier.wait()
            try:
                _, new_rt, _ = rt_svc.rotate_refresh_token(db, raw_rt)
                db.commit()
                res = ("ok", new_rt)
            except HTTPException as exc:
                db.rollback()
                res = ("err", exc.status_code)
            with lock:
                outcomes.append(res)
        finally:
            db.close()

    try:
        threads = [threading.Thread(target=worker), threading.Thread(target=worker)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)

        winners = [o for o in outcomes if o[0] == "ok"]
        losers = [o for o in outcomes if o[0] == "err"]
        assert len(winners) == 1 and len(losers) == 1, outcomes
        assert losers[0][1] == 401
        # Winner's rotated token remains usable afterwards
        db_verify = SessionLocal()
        try:
            _, rotated_again, _ = rt_svc.rotate_refresh_token(db_verify, winners[0][1])
            db_verify.commit()
            assert rotated_again != winners[0][1]
        finally:
            db_verify.close()
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM users WHERE id=:u"), {"u": uid})
