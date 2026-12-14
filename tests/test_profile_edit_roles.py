"""Regression tests for consistent profile editing across Buyer, Owner, and Dealer roles."""
from sqlalchemy import text

from tests.conftest import auth_header, grant_test_role, register_phone


def test_edit_profile_works_across_buyer_owner_and_dealer_roles(client):
    c, _session = client
    phone = "+916000009101"
    tok = register_phone(c, phone)
    h = auth_header(tok["access_token"])
    for role in ("BUYER", "OWNER", "BROKER"):
        grant_test_role(c, tok["user_id"], role)

    # 1. Buyer role
    assert c.post("/users/me/role", json={"role": "BUYER"}, headers=h).status_code == 200
    r = c.patch("/users/me", json={"display_name": "  Asha Buyer  "}, headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["display_name"] == "Asha Buyer"
    assert body["phone"] == phone
    assert body["role"] == "BUYER"

    # 2. Switch to Owner role -> edit name persists across switch & updates cleanly
    assert c.post("/users/me/role", json={"role": "OWNER"}, headers=h).status_code == 200
    assert c.get("/auth/me", headers=h).json()["display_name"] == "Asha Buyer"
    r = c.patch("/users/me", json={"display_name": "Asha Owner"}, headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["display_name"] == "Asha Owner"
    assert r.json()["role"] == "OWNER"
    assert r.json()["phone"] == phone

    # 3. Switch to Dealer (BROKER) role -> edit name persists across switch & updates cleanly
    assert c.post("/users/me/role", json={"role": "BROKER"}, headers=h).status_code == 200
    assert c.get("/auth/me", headers=h).json()["display_name"] == "Asha Owner"
    r = c.patch("/users/me", json={"display_name": "Asha Dealer"}, headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["display_name"] == "Asha Dealer"
    assert r.json()["role"] == "BROKER"
    assert r.json()["phone"] == phone

    # 4. Simulate logout & fresh OTP login -> name and authenticated phone persist
    relogin = register_phone(c, phone)
    h2 = auth_header(relogin["access_token"])
    me = c.get("/auth/me", headers=h2).json()
    assert me["id"] == tok["user_id"]
    assert me["display_name"] == "Asha Dealer"
    assert me["phone"] == phone


def test_edit_profile_blocks_unverified_phone_override_and_invalid_names(client):
    c, session = client
    phone = "+916000009102"
    tok = register_phone(c, phone)
    h = auth_header(tok["access_token"])
    for role in ("BUYER", "OWNER", "BROKER"):
        grant_test_role(c, tok["user_id"], role)

    # Empty / whitespace / >255 chars rejected across roles
    for role in ("BUYER", "OWNER", "BROKER"):
        assert c.post("/users/me/role", json={"role": role}, headers=h).status_code == 200
        assert c.patch("/users/me", json={"display_name": ""}, headers=h).status_code == 422
        assert c.patch("/users/me", json={"display_name": "   "}, headers=h).status_code == 422
        assert c.patch("/users/me", json={"display_name": "x" * 256}, headers=h).status_code == 422

    # Attempting to overwrite phone via PATCH /users/me must never alter auth identity or MeOut.phone
    res = c.patch(
        "/users/me",
        json={"display_name": "Vikram Seth", "phone": "+919999999999"},
        headers=h,
    )
    assert res.status_code == 200, res.text
    assert res.json()["display_name"] == "Vikram Seth"
    assert res.json()["phone"] == phone

    stored_phone = session.execute(
        text(
            "SELECT provider_identifier FROM auth_identities "
            "WHERE user_id = :u AND provider = 'phone'"
        ),
        {"u": tok["user_id"]},
    ).scalar_one()
    assert stored_phone == phone


def test_edit_profile_preserves_email_verification_status(client):
    c, _session = client
    phone = "+916000009103"
    tok = register_phone(c, phone)
    h = auth_header(tok["access_token"])

    # Set email via verification endpoint -> initially unverified
    put_res = c.put("/users/me/email", json={"email": "dealer.person@example.com"}, headers=h)
    assert put_res.status_code == 200, put_res.text
    code = put_res.json()["debug_code"]
    assert code

    me_unverified = c.get("/auth/me", headers=h).json()
    assert me_unverified["email"] == "dealer.person@example.com"
    assert me_unverified["email_verified"] is False

    # Saving display_name must not falsely verify email
    patch_res = c.patch("/users/me", json={"display_name": "Meera Iyer"}, headers=h)
    assert patch_res.status_code == 200
    assert patch_res.json()["email_verified"] is False

    # Verify email using emailed code -> email_verified becomes True and survives name edits & role switch
    verify_res = c.post("/users/me/email/verify", json={"code": code}, headers=h)
    assert verify_res.status_code == 200, verify_res.text
    assert verify_res.json()["verified"] is True

    grant_test_role(c, tok["user_id"], "BROKER")
    assert c.post("/users/me/role", json={"role": "BROKER"}, headers=h).status_code == 200
    after_edit = c.patch("/users/me", json={"display_name": "Meera Dealer"}, headers=h).json()
    assert after_edit["email"] == "dealer.person@example.com"
    assert after_edit["email_verified"] is True
    assert after_edit["phone"] == phone
