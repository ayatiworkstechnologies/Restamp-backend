"""OTP-only sign-in: both Google routes are refused by default.

Owner decision (2026-11-25): phone number + OTP is the only sign-in method.
/auth/google and /auth/google/link answer 501 (static detail) unless
RESTAMP_GOOGLE_ENABLED=1 — refused before authentication, Google token
verification or any database access. Existing google identity rows are kept.
Rollback-isolated (conftest client fixture).
"""
from sqlalchemy import text

from app.config import settings
from app.routers.auth import GOOGLE_SIGNIN_DISABLED
from tests.conftest import auth_header, register_phone

_n = {"i": 0}


def _phone():
    _n["i"] += 1
    return f"+916885{_n['i']:06d}"


def _google_rows(session, user_id):
    return session.execute(
        text("SELECT COUNT(*) FROM auth_identities WHERE user_id=:u AND provider='google'"), {"u": user_id}
    ).scalar()


def test_google_signin_refused_by_default(client):
    c, _s = client
    assert settings.GOOGLE_ENABLED is False  # default
    for body in ({"id_token": "dev:someone"}, {"id_token": "x" * 50}):
        r = c.post("/auth/google", json=body)
        assert r.status_code == 501, r.text
        assert r.json() == {"detail": GOOGLE_SIGNIN_DISABLED}


def test_google_link_refused_by_default_even_when_authenticated(client):
    c, session = client
    tok = register_phone(c, _phone())
    r = c.post("/auth/google/link", json={"id_token": "dev:link-me"}, headers=auth_header(tok["access_token"]))
    assert r.status_code == 501 and r.json() == {"detail": GOOGLE_SIGNIN_DISABLED}
    assert _google_rows(session, tok["user_id"]) == 0  # nothing linked
    # Refused before authentication too (same answer, nothing revealed).
    r = c.post("/auth/google/link", json={"id_token": "dev:link-me"})
    assert r.status_code == 501 and r.json() == {"detail": GOOGLE_SIGNIN_DISABLED}


def test_existing_google_identity_cannot_sign_in_and_is_preserved(client):
    c, session = client
    tok = register_phone(c, _phone())
    session.execute(
        text("INSERT INTO auth_identities (user_id, provider, provider_identifier, verified_by) "
             "VALUES (:u, 'google', 'legacy-google-sub-p25', 'google')"),
        {"u": tok["user_id"]},
    )
    session.flush()
    r = c.post("/auth/google", json={"id_token": "dev:legacy-google-sub-p25"})
    assert r.status_code == 501
    assert _google_rows(session, tok["user_id"]) == 1  # record kept, not deleted
    # The same account still signs in with phone + OTP.
    again = register_phone(c, session.execute(
        text("SELECT provider_identifier FROM auth_identities WHERE user_id=:u AND provider='phone'"),
        {"u": tok["user_id"]},
    ).scalar())
    assert again["user_id"] == tok["user_id"]


def test_otp_login_unchanged(client):
    c, _s = client
    tok = register_phone(c, _phone())
    me = c.get("/auth/me", headers=auth_header(tok["access_token"]))
    assert me.status_code == 200 and me.json()["id"] == tok["user_id"]
    assert "google" not in me.json()["providers"]


def test_explicit_opt_in_restores_the_previous_path(client, monkeypatch):
    """Only with RESTAMP_GOOGLE_ENABLED=1 do the routes run again (startup
    separately requires a real client id in production)."""
    c, session = client
    monkeypatch.setattr(settings, "GOOGLE_ENABLED", True)
    r = c.post("/auth/google", json={"id_token": "dev:nobody-linked-p25"})
    assert r.status_code != 501  # reaches the verifier / identity lookup again
