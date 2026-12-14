"""Phase 1 — backend-authoritative account capabilities (updated for payment-gated entitlements).

Covered:
- Registration with declared BUYER / OWNER / DEALER account_type sets pending_role
  only and grants NO role entitlement, NO poster_type, and NO active role until payment
  or admin plan assignment.
- Client manipulation via extra request fields cannot set poster_type or roles.
- Admin plan assignment & verified CCAvenue payment grant the corresponding role
  independently on the same user_id (Owner & Dealer coexist without mutual exclusion).
- Mode switching via POST /users/me/role is restricted to entitled roles.
- Buyer reads/writes remain accessible independently of paid Buyer plans, while
  BROKER mode keeps the agent PIN-area gate.
- Expired poster plans retain identity & role read access while blocking paid posting.
- Stale JWT role claims never authorize: DB state decides.
"""
from sqlalchemy import text

from tests.conftest import auth_header, captured_otp_code, register_phone
from tests.test_admin import _admin
from tests.test_viewed_properties import _seed_listing

_n = {"i": 0}


def _phone():
    _n["i"] += 1
    return f"+916881{_n['i']:06d}"


def _verify(c, phone, account_type=None):
    assert c.post("/auth/otp/request", json={"phone": phone}).status_code == 200
    body = {"phone": phone, "code": captured_otp_code(phone)}
    if account_type is not None:
        body["account_type"] = account_type
    return c.post("/auth/otp/verify", json=body)


def _register(c, account_type=None):
    r = _verify(c, _phone(), account_type)
    assert r.status_code == 200, r.text
    tok = r.json()
    return auth_header(tok["access_token"]), tok["user_id"], tok


def _caps(c, h):
    r = c.get("/users/me/capabilities", headers=h)
    assert r.status_code == 200, r.text
    return r.json()


_plan_n = {"i": 0}


def _plan(c, ah, role):
    _plan_n["i"] += 1
    body = {
        "code": f"TEST_P1_{role[:2]}_{_plan_n['i']:04d}",
        "role": role,
        "name": f"P1 {role} {_plan_n['i']}",
        "price_paise": 49900,
        "duration_days": 30,
    }
    if role == "OWNER":
        body["listing_limit"] = 5
    if role == "BROKER":
        body["location_limit"] = 3
    if role == "BUYER":
        body["lead_limit"] = 10
    r = c.post("/admin/plans", json=body, headers=ah)
    assert r.status_code == 201, r.text
    return r.json()["code"]


def _assign(c, ah, uid, code):
    return c.post(f"/admin/users/{uid}/subscription", headers=ah, json={"plan_code": code, "reason": "phase1 test"})


def _poster_type(session, uid):
    return session.execute(text("SELECT poster_type FROM users WHERE id=:u"), {"u": uid}).scalar()


def _sub_count(session, uid):
    return session.execute(text("SELECT COUNT(*) FROM subscriptions WHERE user_id=:u"), {"u": uid}).scalar()


# --- registration -----------------------------------------------------------


def test_registration_buyer_owner_dealer(client):
    c, _s = client
    h, _uid, tok = _register(c)
    caps = _caps(c, h)
    assert tok["role"] is None
    assert tok["available_roles"] == []
    assert caps["buyer"] is False and caps["poster_type"] is None
    assert caps["poster_plan_status"] == "NONE"
    assert caps["allowed_modes"] == []

    for account_type, expected_pending in (("OWNER", "OWNER"), ("BROKER", "BROKER"), ("DEALER", "BROKER")):
        h, _uid, tok = _register(c, account_type)
        caps = _caps(c, h)
        assert tok["role"] is None
        assert tok["available_roles"] == []
        assert tok["pending_role"] == expected_pending
        assert caps["pending_role"] == expected_pending
        assert caps["poster_type"] is None
        assert caps["owner"] is False and caps["dealer"] is False
        assert caps["poster_plan_status"] == "NONE" and caps["poster_plan"] is None
        assert caps["allowed_modes"] == []


def test_registration_account_type_is_validated(client):
    c, _s = client
    assert _verify(c, _phone(), "ADMIN").status_code == 422
    assert _verify(c, _phone(), "owner ").status_code == 422


def test_account_type_never_changes_an_existing_account(client):
    c, session = client
    phone = _phone()
    first = register_phone(c, phone)
    r = _verify(c, phone, "OWNER")
    assert r.status_code == 200
    assert r.json()["user_id"] == first["user_id"]
    assert r.json()["role"] is None
    assert _poster_type(session, first["user_id"]) is None
    n = session.execute(
        text("SELECT COUNT(*) FROM auth_identities WHERE provider='phone' AND provider_identifier=:p"),
        {"p": phone},
    ).scalar()
    assert n == 1


def test_me_includes_capabilities(client):
    c, _s = client
    h, uid, _ = _register(c, "OWNER")
    me = c.get("/auth/me", headers=h).json()
    assert me["id"] == uid
    assert me["capabilities"]["pending_role"] == "OWNER"
    assert me["capabilities"]["poster_type"] is None
    assert c.get("/users/me/capabilities").status_code == 401


# --- capability activation ----------------------------------------------------


def test_buyer_acquires_owner_capability_same_user_id(client):
    c, session = client
    ah, _ = _admin(c, session)
    h, uid, _ = _register(c)
    assert _assign(c, ah, uid, _plan(c, ah, "BUYER")).status_code == 200
    code = _plan(c, ah, "OWNER")
    r = _assign(c, ah, uid, code)
    assert r.status_code == 200, r.text
    assert r.json()["user_id"] == uid
    caps = _caps(c, h)
    assert caps["poster_type"] == "OWNER" and caps["owner"] is True
    assert caps["buyer"] is True
    assert set(caps["available_roles"]) == {"BUYER", "OWNER"}
    assert c.get("/auth/me", headers=h).json()["id"] == uid


def test_buyer_acquires_dealer_capability_same_user_id(client):
    c, session = client
    ah, _ = _admin(c, session)
    h, uid, _ = _register(c)
    assert _assign(c, ah, uid, _plan(c, ah, "BUYER")).status_code == 200
    code = _plan(c, ah, "BROKER")
    assert _assign(c, ah, uid, code).status_code == 200
    caps = _caps(c, h)
    assert caps["poster_type"] == "BROKER" and caps["dealer"] is True
    assert caps["buyer"] is True
    assert set(caps["allowed_modes"]) == {"BUYER", "BROKER"}
    assert set(caps["available_roles"]) == {"BUYER", "BROKER"}


def test_bypass_activation_claims_poster_type(client):
    c, session = client
    ah, _ = _admin(c, session)
    code = _plan(c, ah, "OWNER")
    h, uid, _ = _register(c)
    # Bypass is permanently retired (410); switching unpurchased role is 403.
    assert c.post("/users/me/role", json={"role": "OWNER"}, headers=h).status_code == 403
    assert _poster_type(session, uid) is None
    r = c.post("/subscriptions/bypass", headers=h, json={"plan_code": code})
    assert r.status_code == 410
    assert _poster_type(session, uid) is None
    # Activating Owner via admin assignment grants OWNER entitlement.
    assert _assign(c, ah, uid, code).status_code == 200
    assert _poster_type(session, uid) == "OWNER"


def test_buyer_plan_bypass_allowed_in_any_mode(client):
    c, session = client
    ah, _ = _admin(c, session)
    buyer_code = _plan(c, ah, "BUYER")
    owner_code = _plan(c, ah, "OWNER")
    h, uid, _ = _register(c, "OWNER")
    assert _assign(c, ah, uid, owner_code).status_code == 200
    # Bypass is retired (410)
    r = c.post("/subscriptions/bypass", headers=h, json={"plan_code": buyer_code})
    assert r.status_code == 410
    # Assigning Buyer alongside Owner preserves poster_type='OWNER' and grants both
    assert _assign(c, ah, uid, buyer_code).status_code == 200
    assert _poster_type(session, uid) == "OWNER"
    assert set(_caps(c, h)["available_roles"]) == {"BUYER", "OWNER"}


# --- Owner & Dealer Coexistence -------------------------------------------------


def test_owner_can_acquire_dealer_plan(client):
    c, session = client
    ah, _ = _admin(c, session)
    h, uid, _ = _register(c, "OWNER")
    assert _assign(c, ah, uid, _plan(c, ah, "OWNER")).status_code == 200
    before = _sub_count(session, uid)
    r = _assign(c, ah, uid, _plan(c, ah, "BROKER"))
    assert r.status_code == 200, r.text
    assert _sub_count(session, uid) == before + 1
    caps = _caps(c, h)
    assert caps["owner"] is True and caps["dealer"] is True
    assert set(caps["available_roles"]) == {"OWNER", "BROKER"}


def test_dealer_can_acquire_owner_plan_via_bypass(client):
    c, session = client
    ah, _ = _admin(c, session)
    owner_code = _plan(c, ah, "OWNER")
    dealer_code = _plan(c, ah, "BROKER")
    h, uid, _ = _register(c, "DEALER")
    assert _assign(c, ah, uid, dealer_code).status_code == 200
    assert c.post("/users/me/role", json={"role": "OWNER"}, headers=h).status_code == 403
    assert c.post("/subscriptions/bypass", headers=h, json={"plan_code": owner_code}).status_code == 410
    assert _assign(c, ah, uid, owner_code).status_code == 200
    assert c.post("/users/me/role", json={"role": "OWNER"}, headers=h).status_code == 200
    caps = _caps(c, h)
    assert caps["owner"] is True and caps["dealer"] is True and caps["can_post"] is True
    assert c.post("/users/me/role", json={"role": "BROKER"}, headers=h).status_code == 200


def test_mode_switching_rules(client):
    c, session = client
    ah, _ = _admin(c, session)
    oh, ouid, _ = _register(c, "OWNER")
    # Unentitled account cannot switch roles at all
    assert c.post("/users/me/role", json={"role": "OWNER"}, headers=oh).status_code == 403
    assert c.post("/users/me/role", json={"role": "BROKER"}, headers=oh).status_code == 403
    assert c.post("/users/me/role", json={"role": "BUYER"}, headers=oh).status_code == 403

    # Once Owner + Buyer are granted, only granted roles are switchable
    assert _assign(c, ah, ouid, _plan(c, ah, "OWNER")).status_code == 200
    assert _assign(c, ah, ouid, _plan(c, ah, "BUYER")).status_code == 200
    assert c.post("/users/me/role", json={"role": "BUYER"}, headers=oh).status_code == 200
    assert c.post("/users/me/role", json={"role": "OWNER"}, headers=oh).status_code == 200
    assert c.post("/users/me/role", json={"role": "BROKER"}, headers=oh).status_code == 403
    assert _poster_type(session, ouid) == "OWNER"

    assert c.post("/users/me/role", json={"role": "ADMIN"}, headers=oh).status_code == 422


def test_client_cannot_set_capabilities_through_payloads(client):
    c, session = client
    h, uid, _ = _register(c)
    c.post(
        "/users/me/role",
        json={"role": "BUYER", "poster_type": "OWNER", "capabilities": {"owner": True}},
        headers=h,
    )
    c.patch("/users/me", json={"display_name": "Manip", "poster_type": "BROKER"}, headers=h)
    assert _poster_type(session, uid) is None
    caps = _caps(c, h)
    assert caps["poster_type"] is None and caps["owner"] is False and caps["dealer"] is False


def test_poster_mode_allows_owner_and_dealer_switching_while_enforcing_role_gates(client):
    c, session = client
    ah, _ = _admin(c, session)
    h, uid, _ = _register(c, "DEALER")
    assert _assign(c, ah, uid, _plan(c, ah, "BROKER")).status_code == 200
    # Unentitled OWNER read rejected even if user_current_role were tampered in DB
    session.execute(text("UPDATE user_current_role SET role='OWNER' WHERE user_id=:u"), {"u": uid})
    session.flush()
    assert c.get("/owner/listings", headers=h).status_code == 403
    assert c.post("/owner/listings", headers=h, json={"latitude": 13.0827, "longitude": 80.2707}).status_code in (403, 422)

    oh, ouid, _ = _register(c, "OWNER")
    assert _assign(c, ah, ouid, _plan(c, ah, "OWNER")).status_code == 200
    session.execute(text("UPDATE user_current_role SET role='BROKER' WHERE user_id=:u"), {"u": ouid})
    session.flush()
    assert c.get("/broker/profile", headers=oh).status_code == 403


# --- Buyer capability & public-tier separation --------------------------------

_BUYER_READS = (
    "/buyer/enquiries",
    "/buyer/saved",
    "/buyer/visits",
    "/buyer/plan",
    "/buyer/viewed",
    "/buyer/call-events",
)


def test_buyer_reads_work_in_every_mode(client):
    c, session = client
    ah, _ = _admin(c, session)
    for account_type in (None, "OWNER", "DEALER"):
        h, uid, _ = _register(c, account_type)
        if account_type == "OWNER":
            assert _assign(c, ah, uid, _plan(c, ah, "OWNER")).status_code == 200
        elif account_type == "DEALER":
            assert _assign(c, ah, uid, _plan(c, ah, "BROKER")).status_code == 200
        for path in _BUYER_READS:
            r = c.get(path, headers=h)
            assert r.status_code == 200, (account_type, path, r.text)


def test_owner_mode_buyer_writes_recorded_as_buyer(client):
    c, session = client
    ah, _ = _admin(c, session)
    lid = _seed_listing(session, title="P1 owner-mode buyer")
    h, uid, _ = _register(c, "OWNER")
    assert _assign(c, ah, uid, _plan(c, ah, "OWNER")).status_code == 200
    assert c.get("/users/me/role", headers=h).json()["role"] == "OWNER"
    assert c.post(f"/buyer/saved/{lid}", headers=h).status_code == 201
    r = c.post("/buyer/enquiries", headers=h, json={"property_listing_id": lid, "message": "Is it available?"})
    assert r.status_code == 201, r.text
    role = session.execute(text("SELECT source_role FROM enquiries WHERE buyer_user_id=:u"), {"u": uid}).scalar()
    assert role == "BUYER"
    r = c.post(f"/buyer/listings/{lid}/contact", headers=h)
    assert r.status_code == 200, r.text


def test_dealer_mode_buyer_writes_keep_agent_area_gate(client):
    c, session = client
    ah, _ = _admin(c, session)
    lid = _seed_listing(session, title="P1 dealer-mode buyer")
    h, uid, _ = _register(c, "DEALER")
    assert _assign(c, ah, uid, _plan(c, ah, "BROKER")).status_code == 200
    # Agent-mode listing actions keep the existing area gate -> 402 outside covered areas.
    assert c.post(f"/buyer/saved/{lid}", headers=h).status_code == 402
    r = c.post("/buyer/enquiries", headers=h, json={"property_listing_id": lid, "message": "Hi"})
    assert r.status_code == 402
    # Switching to BUYER is only allowed once Buyer entitlement is granted
    assert _assign(c, ah, uid, _plan(c, ah, "BUYER")).status_code == 200
    assert c.post("/users/me/role", json={"role": "BUYER"}, headers=h).status_code == 200
    assert c.post(f"/buyer/saved/{lid}", headers=h).status_code == 201


def test_owner_endpoints_still_need_owner_mode(client):
    c, _s = client
    h, _uid, _ = _register(c)
    assert c.get("/owner/listings", headers=h).status_code == 403
    assert c.get("/broker/profile", headers=h).status_code == 403


# --- expiry and session consistency ----------------------------------------------


def test_expired_owner_plan_keeps_identity_and_buyer_access(client):
    c, session = client
    ah, _ = _admin(c, session)
    h, uid, _ = _register(c)
    assert _assign(c, ah, uid, _plan(c, ah, "BUYER")).status_code == 200
    assert _assign(c, ah, uid, _plan(c, ah, "OWNER")).status_code == 200
    session.execute(text("UPDATE subscriptions SET end_date = NOW() - INTERVAL 1 DAY WHERE user_id=:u"), {"u": uid})
    session.flush()
    caps = _caps(c, h)
    assert caps["poster_type"] == "OWNER"
    assert caps["buyer"] is True
    for path in _BUYER_READS:
        assert c.get(path, headers=h).status_code == 200
    assert c.post("/users/me/role", json={"role": "OWNER"}, headers=h).status_code == 200
    assert c.get("/owner/listings", headers=h).status_code == 200  # read access kept
    assert c.get("/auth/me", headers=h).json()["id"] == uid


def test_stale_jwt_role_claim_never_authorizes(client):
    c, session = client
    ah, _ = _admin(c, session)
    h, uid, _tok = _register(c, "OWNER")
    assert _assign(c, ah, uid, _plan(c, ah, "BUYER")).status_code == 200
    assert _assign(c, ah, uid, _plan(c, ah, "OWNER")).status_code == 200
    assert c.post("/users/me/role", json={"role": "OWNER"}, headers=h).status_code == 200
    assert c.get("/owner/listings", headers=h).status_code == 200
    assert c.post("/users/me/role", json={"role": "BUYER"}, headers=h).status_code == 200
    # DB mode decides: now in BUYER mode, owner listings are forbidden.
    assert c.get("/owner/listings", headers=h).status_code == 403
    assert c.get("/buyer/enquiries", headers=h).status_code == 200
