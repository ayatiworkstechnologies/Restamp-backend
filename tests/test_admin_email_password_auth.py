"""Security regression tests for Admin email + password login (s.roshan0202@gmail.com only)."""
from __future__ import annotations

from app.config import settings
from app.models import AdminAccount, User
from app.services import admin_auth as admin_auth_svc
from app.services import users_roles
from tests.conftest import auth_header, register_phone

ADMIN_EMAIL = "s.roshan0202@gmail.com"
ADMIN_PASS = "RoshanAdmin!2026#Secure"


def _seed_authorized_admin(db, email: str = ADMIN_EMAIL, password: str = ADMIN_PASS) -> int:
    from app.models import AdminCredential

    db.query(AdminCredential).filter(AdminCredential.username == email.strip().lower()).delete(
        synchronize_session=False
    )
    user = users_roles.create_user(db, display_name="Roshan Admin")
    user.email = email
    db.flush()
    db.add(AdminAccount(user_id=user.id, admin_role="SUPER_ADMIN"))
    db.flush()
    admin_auth_svc.set_admin_credentials(
        db,
        actor_admin_id=None,
        target_user_id=user.id,
        username=email,
        password=password,
    )
    db.commit()
    return int(user.id)


def test_admin_login_succeeds_for_authorized_email_with_normalization(client):
    c, db = client
    _seed_authorized_admin(db)
    r = c.post(
        "/admin/auth/login",
        json={"email": "  S.Roshan0202@GMAIL.COM  ", "password": ADMIN_PASS},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["access_token"]
    assert body["admin_role"] == "SUPER_ADMIN"

    me = c.get("/admin/me", headers=auth_header(body["access_token"]))
    assert me.status_code == 200
    assert me.json()["admin_role"] == "SUPER_ADMIN"


def test_admin_login_rejects_wrong_password_and_locks_out(client, monkeypatch):
    c, db = client
    _seed_authorized_admin(db)
    monkeypatch.setattr(settings, "ADMIN_LOGIN_MAX_ATTEMPTS", 2)

    r1 = c.post("/admin/auth/login", json={"email": ADMIN_EMAIL, "password": "WrongPassword!1"})
    assert r1.status_code == 401

    r2 = c.post("/admin/auth/login", json={"email": ADMIN_EMAIL, "password": "WrongPassword!1"})
    assert r2.status_code == 429
    assert "Retry-After" in r2.headers


def test_admin_login_rejects_any_other_email_even_with_valid_password(client):
    c, db = client
    _seed_authorized_admin(db)
    r = c.post(
        "/admin/auth/login",
        json={"email": "other.admin@gmail.com", "password": ADMIN_PASS},
    )
    assert r.status_code == 403


def test_normal_buyer_owner_dealer_and_missing_tokens_rejected_on_admin_apis(client):
    c, _ = client
    for endpoint in ("/admin/me", "/admin/listings"):
        assert c.get(endpoint).status_code == 401

    for idx, role in enumerate(("BUYER", "OWNER", "BROKER"), start=1):
        tok = register_phone(c, f"+91957000000{idx}")["access_token"]
        c.post("/users/me/role", json={"role": role}, headers=auth_header(tok))
        for endpoint in ("/admin/me", "/admin/listings"):
            r = c.get(endpoint, headers=auth_header(tok))
            assert r.status_code == 403, f"Expected 403 for {role} on {endpoint}, got {r.status_code}"


def test_public_registration_and_role_switch_cannot_grant_admin(client):
    c, db = client
    tok = register_phone(c, "+919570000099")["access_token"]
    r_role = c.post("/users/me/role", json={"role": "ADMIN"}, headers=auth_header(tok))
    assert r_role.status_code == 422

    r_reg = c.post(
        "/auth/complete-registration",
        json={"display_name": "Self Admin", "role": "ADMIN", "email": "attacker@example.com"},
        headers=auth_header(tok),
    )
    assert r_reg.status_code == 422

    # Even if an unauthorized user existed in users, set_admin_credentials refuses non-allowlisted email
    u = users_roles.create_user(db, display_name="Other")
    u.email = "other@example.com"
    db.flush()
    db.add(AdminAccount(user_id=u.id, admin_role="MODERATOR"))
    db.flush()
    try:
        admin_auth_svc.set_admin_credentials(
            db, actor_admin_id=None, target_user_id=u.id, username="other@example.com", password=ADMIN_PASS
        )
        raise AssertionError("Expected unauthorized email to be rejected")
    except Exception as exc:
        assert getattr(exc, "status_code", None) == 403


def test_admin_password_rotation_invalidates_prior_token(client):
    c, db = client
    _seed_authorized_admin(db)
    login = c.post("/admin/auth/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PASS})
    assert login.status_code == 200
    old_tok = login.json()["access_token"]

    rot = c.post(
        "/admin/auth/change-password",
        json={"current_password": ADMIN_PASS, "new_password": "RoshanAdmin!2027#Rotated"},
        headers=auth_header(old_tok),
    )
    assert rot.status_code == 204
    assert c.get("/admin/me", headers=auth_header(old_tok)).status_code == 401
