"""Phase 4 test isolation: every test runs inside a rolled-back transaction on the
LOCAL restamp_dev database, so no test rows ever persist. Requires env:
RESTAMP_DATABASE_URL (unix-socket URL), RESTAMP_JWT_SECRET,
RESTAMP_GOOGLE_DEV_MODE=1. RESTAMP_ENV is forced to "local": the app has no
default environment and production is decided by RESTAMP_ENV alone.
"""
import os

import pytest

os.environ["RESTAMP_ENV"] = "local"
os.environ["RESTAMP_JWT_SECRET"] = "phase4-test-secret"
os.environ["RESTAMP_GOOGLE_DEV_MODE"] = "1"
os.environ["RESTAMP_DISABLE_AUTO_VERIFY"] = "1"
# Phase 3: tests drive the email outbox explicitly (email_svc.process_outbox);
# the background loop must not race them.
os.environ["RESTAMP_DISABLE_EMAIL_WORKER"] = "1"
# Phase 4: the push outbox and the reminder scans are driven explicitly by the
# tests (push_svc.process_outbox / reminders.run_scan); the background loops
# must not race them.
os.environ["RESTAMP_DISABLE_PUSH_WORKER"] = "1"
os.environ["RESTAMP_DISABLE_REMINDER_WORKER"] = "1"
# Reva AI endpoints are rate limited against the SHARED rate_limit_windows
# table: the whole suite shares one client IP, so per-minute windows would
# make unrelated tests flaky. Disabled here; the dedicated rate-limit tests
# patch settings directly (services.rate_limit reads limits at call time).
os.environ["RESTAMP_CHAT_RPM_PER_IP"] = "0"
os.environ["RESTAMP_CHAT_RPM_PER_USER"] = "0"
os.environ["RESTAMP_CHAT_RPH_PER_IP"] = "0"
os.environ["RESTAMP_CHAT_RPH_PER_USER"] = "0"
os.environ["RESTAMP_TRANSCRIBE_PER_HOUR_PER_IP"] = "0"
# M8 communication limits: same reason (one shared client IP). Disabled for the
# general suite (production ignores the switch); test_rate_limit_m8.py re-enables
# them per test. A stable
# non-production HMAC key so production-config tests pass the M8 startup check.
os.environ["RESTAMP_COMM_RATE_LIMITS_DISABLED"] = "1"
os.environ["RESTAMP_DISABLE_RATE_LIMIT_CLEANUP"] = "1"
os.environ["RESTAMP_DISABLE_CCAVENUE_RECONCILE"] = "1"
os.environ.setdefault("RESTAMP_RATE_LIMIT_KEY", "m8-test-rate-limit-key-0123456789abcdefghij")
# Development-only approved photo-URL prefix used by test fixtures (ignored in
# production; see app/services/media_urls.py). Every other host is rejected.
os.environ["RESTAMP_DEV_MEDIA_URL_PREFIXES"] = "https://t.test/"

# The test database URL must come from the environment (see README:
# `export RESTAMP_DATABASE_URL=...`; pytest does not read .env). There is
# deliberately no in-repo fallback: credentials never live in tracked files,
# and a missing URL must stop the run instead of silently targeting the app's
# built-in default. Only local URLs (unix socket or loopback host) are
# accepted, so a production URL exported in the shell can never be tested
# against. Messages never include the URL or credentials. app.config reads
# the environment at import, so it is imported only after the forced test
# settings above.
from app.config import _is_local_database_url

if not os.environ.get("RESTAMP_DATABASE_URL", "").strip():
    pytest.exit(
        "RESTAMP_DATABASE_URL is not set. Export the local test database URL "
        "(unix-socket URL, see README) before running pytest.",
        returncode=4,
    )
if not _is_local_database_url(os.environ["RESTAMP_DATABASE_URL"]):
    pytest.exit(
        "RESTAMP_DATABASE_URL is not a local database URL (unix socket or "
        "loopback host). Refusing to run tests against it.",
        returncode=4,
    )

from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app import db as db_module
from app.db import engine
from app.main import create_app


# --- Disposable-database safety guard (test-only) ---------------------------
#Enabled only via RESTAMP_TEST_REQUIRE_DISPOSABLE=1. When enabled, tests
# refuse to run against the shared dev database or any configured
# production database, so historical rows can never pollute results.
# Unset (default) preserves the existing local workflow byte-for-byte.
_REQUIRE_DISPOSABLE = os.environ.get("RESTAMP_TEST_REQUIRE_DISPOSABLE", "0") == "1"

# Always blocked when the guard is enabled. Production names are NOT
# hardcoded (none are configured in-repo); supply them via
# RESTAMP_TEST_BLOCKED_DBS as a comma-separated list when known.
_ALWAYS_BLOCKED_DBS = {"restamp_dev"}


def _blocked_db_names() -> set:
    extra = os.environ.get("RESTAMP_TEST_BLOCKED_DBS", "")
    return _ALWAYS_BLOCKED_DBS | {
        n.strip().lower() for n in extra.split(",") if n.strip()
    }


def _parse_db_name(url: str | None) -> str | None:
    """Extract the database name with a proper URL parser (fail closed).

    Returns None when the URL is missing, malformed, or carries no database
    name. Never raises; callers treat None as blocked when the guard is on.
    """
    if not url or not str(url).strip():
        return None
    try:
        name = make_url(str(url).strip()).database
    except Exception:
        return None
    name = (name or "").strip()
    return name or None


def check_test_database_allowed(url: str | None, require_disposable: bool) -> None:
    """Raise RuntimeError unless tests may run against `url`.

    Pass-through when the guard is off. When on: missing/malformed URLs,
    undeterminable names, and blocked names (dev + configured production)
    all fail closed. Messages name only the database, never credentials,
    hosts, or the full URL.
    """
    if not require_disposable:
        return
    name = _parse_db_name(url)
    if name is None:
        raise RuntimeError(
            "RESTAMP_TEST_REQUIRE_DISPOSABLE=1 is set, but RESTAMP_DATABASE_URL "
            "is missing, malformed, or has no database name. Set it to the "
            "dedicated disposable test database."
        )
    if name.lower() in _blocked_db_names():
        raise RuntimeError(
            f"Refusing to run tests against '{name}' with "
            "RESTAMP_TEST_REQUIRE_DISPOSABLE=1. Set RESTAMP_DATABASE_URL to "
            "the dedicated disposable test database."
        )


def _expected_heads() -> tuple:
    """Resolve expected Alembic heads from the project config (files only)."""
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    here = os.path.dirname(os.path.abspath(__file__))
    cfg = Config(os.path.join(here, "..", "alembic.ini"))
    return tuple(ScriptDirectory.from_config(cfg).get_heads())


def check_migration_head(connection, expected_heads: tuple) -> None:
    """Require the connected DB to sit exactly at the single expected head.

    Read-only (one SELECT on alembic_version); never migrates, creates, or
    writes. Multiple heads, missing table/row, or revision mismatch all
    fail. Messages carry revision ids only — never credentials.
    """
    if len(expected_heads) != 1:
        raise RuntimeError(
            "Expected exactly one Alembic head, found "
            f"{sorted(expected_heads)}; resolve multiple heads before testing."
        )
    try:
        row = connection.execute(
            text("SELECT version_num FROM alembic_version")
        ).fetchone()
    except Exception as exc:
        raise RuntimeError(
            "Cannot read alembic_version from the test database "
            f"({type(exc).__name__}); provision it with "
            "`alembic upgrade head`."
        )
    if row is None or not row[0]:
        raise RuntimeError(
            "Test database has no alembic revision recorded; run "
            "`alembic upgrade head` on the test database."
        )
    if row[0] != expected_heads[0]:
        raise RuntimeError(
            f"Test database is at revision '{row[0]}' but the code expects "
            f"'{expected_heads[0]}'; run `alembic upgrade head` on the test "
            "database."
        )


@pytest.fixture(scope="session", autouse=True)
def _guard_test_database():
    """Session gate: fail fast unless the target DB is allowed and migrated.

    Runs once per pytest session before database-dependent fixtures.
    Read-only; connection failures surface as credential-free errors.
    """
    url = os.environ.get("RESTAMP_DATABASE_URL", "")
    check_test_database_allowed(
        url, os.environ.get("RESTAMP_TEST_REQUIRE_DISPOSABLE", "0") == "1")
    expected = _expected_heads()
    try:
        with engine.connect() as conn:
            check_migration_head(conn, expected)
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError(
            "Cannot connect to the test database "
            f"({type(exc).__name__}); check RESTAMP_DATABASE_URL points at a "
            "provisioned test database."
        )
    yield


@pytest.fixture()
def client():
    conn = engine.connect()
    trans = conn.begin()
    # Join the test Session into the outer transaction via SAVEPOINTs
    # (documented SQLAlchemy 2.x "joining a Session into an external
    # transaction" pattern, sqlalchemy.orm.Session join_transaction_mode).
    # With "create_savepoint", every Session transaction — including the
    # ones implicitly begun around route-level db.commit() calls — runs as
    # a savepoint inside the outer transaction: commits release only the
    # savepoint, so test rows stay visible to all requests within the test
    # (multi-request flows keep working) while the teardown rollback below
    # reliably discards everything, even when application code commits.
    # Production sessions (app/db.get_db, request-scoped SessionLocal) are
    # untouched by this test-only configuration.
    TestSession = db_module.sessionmaker(
        bind=conn, join_transaction_mode="create_savepoint")
    session: Session = TestSession()

    def _override():
        try:
            yield session
        finally:
            pass

    app = create_app()
    app.dependency_overrides[db_module.get_db] = _override
    with TestClient(app) as c:
        # Helpers that only receive the client allocate pincodes on this
        # test's session (fresh_pincode).
        c.test_session = session
        yield c, session
    session.close()
    trans.rollback()
    conn.close()


def captured_otp_code(phone: str) -> str:
    """The code the backend issues for `phone` under the simplified OTP.

    One fixed testing code (app/services.otp.TEST_OTP) exists for every
    number in local/staging, so the value does not depend on the request;
    keeping this helper preserves the call sites that emulate "the user
    reads their SMS". Tests that assert the display contract instead read
    `debug_code` straight from the /auth/otp/request response.
    """
    from app.services.otp import TEST_OTP

    return TEST_OTP


def auth_header(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def register_phone(client, phone: str) -> dict:
    """Full OTP request+verify cycle; returns the TokenOut body.

    The local request response carries the fixed testing code as
    `debug_code`; the code used for verification comes from
    captured_otp_code() (the same TEST_OTP), so both paths stay covered.
    """
    r = client.post("/auth/otp/request", json={"phone": phone})
    assert r.status_code == 200, r.text
    code = captured_otp_code(phone)
    r = client.post("/auth/otp/verify", json={"phone": phone, "code": code})
    assert r.status_code == 200, r.text
    return r.json()


_postcode_seq = {"n": 0}


def _allocate_pincode(session) -> str:
    """Deterministically allocate a free in-range Chennai test pincode.

    Cycles 600001–600118 (the application's accepted rule) and returns the
    first value that no location data owns, so repeated calls — within one
    test, across tests, and across suite reruns against the same database —
    never collide with each other or with pre-existing rows. Probing (not
    randomness) keeps runs reproducible; the whole range is covered before
    giving up. The probe runs on the caller's session, so same-test flushed
    rows and previously committed rows are both skipped.

    "Owned" covers postcodes AND the Dealer Location Master
    (agent_location_groups, location_master_records): owner listings refuse
    an invented locality name for a master PIN
    (owner_listings._is_dealer_master_pincode -> PINCODE_LOCALITY_MISMATCH),
    so a master PIN is never "free" for a test that invents a locality.
    """
    from sqlalchemy import text as _text

    for _ in range(118):
        _postcode_seq["n"] = _postcode_seq["n"] % 118 + 1
        cand = f"{600000 + _postcode_seq['n']}"
        owned = session.execute(
            _text(
                "SELECT 1 FROM postcodes WHERE pincode=:p "
                "UNION ALL SELECT 1 FROM agent_location_groups WHERE pincode=:p "
                "UNION ALL SELECT 1 FROM location_master_records WHERE pincode=:p "
                "LIMIT 1"
            ),
            {"p": cand},
        ).fetchone()
        if not owned:
            return cand
    # The 112-group Dealer Location Master (plus dev postcodes) now owns
    # nearly every PIN in 600001-600118. Owner listings accept any valid
    # Indian PIN (schemas.normalize_indian_pincode), so fall back to a probed
    # out-of-service-area block that the master never uses. Same probe, so a
    # value that any row already owns is still never returned.
    for n in range(600201, 601000):
        cand = str(n)
        owned = session.execute(
            _text(
                "SELECT 1 FROM postcodes WHERE pincode=:p "
                "UNION ALL SELECT 1 FROM agent_location_groups WHERE pincode=:p "
                "UNION ALL SELECT 1 FROM location_master_records WHERE pincode=:p "
                "LIMIT 1"
            ),
            {"p": cand},
        ).fetchone()
        if not owned:
            return cand
    raise RuntimeError(
        "No free Chennai test pincode in 600001–600118: every PIN in the range is "
        "already a postcode or part of the Dealer Location Master. This database "
        "has the location master loaded (scripts/init_location_master.py), which "
        "exhausts the test PINs; run the suite on a clean disposable database "
        "without the master seed."
    )


def fresh_pincode(c) -> str:
    """A free Chennai pincode for a listing created through the API.

    A pincode belongs to exactly one locality and owner listings must pair
    it with that locality (owner_listings.PINCODE_LOCALITY_MISMATCH), so a
    helper that invents a new locality name needs a pincode nobody owns yet.
    """
    return _allocate_pincode(c.test_session)


def paired_locality(c_or_session, pincode: str, tag: str = "") -> str:
    """Locality name that owner listings must pair with ``pincode``.

    Tests that need a SPECIFIC pincode (range boundaries, PATCH targets)
    cannot invent a locality name: a pincode belongs to exactly one locality
    (owner_listings.PINCODE_LOCALITY_MISMATCH). Rather than hard-coding names
    that happen to exist in one shared database, this reads the pairing from
    the test's own session and, when the pincode is unowned, creates the
    location chain for it inside the test's rolled-back transaction. Never
    modifies pre-existing rows.
    """
    from sqlalchemy import text as _text

    session = getattr(c_or_session, "test_session", c_or_session)
    row = session.execute(
        _text("SELECT l.name FROM postcodes p JOIN localities l ON l.id = p.locality_id "
              "WHERE p.pincode = :p"),
        {"p": pincode},
    ).fetchone()
    if row is not None:
        return row[0]
    # A Dealer Location Master PIN without a postcode row: owner validation
    # accepts only a published master name for it (location_master.
    # master_name_keys), so use the group's published primary name.
    master = session.execute(
        _text("SELECT g.primary_name FROM agent_location_groups g "
              "JOIN location_master_state s ON s.id = 1 "
              "WHERE g.pincode = :p AND g.created_version <= s.published_version "
              "LIMIT 1"),
        {"p": pincode},
    ).fetchone()
    if master is not None and master[0]:
        return master[0]
    tag = f"{tag}{pincode}" if tag else f"Pair{pincode}"
    make_postcode(session, tag, pincode=pincode)
    return f"L1{tag}"


def make_postcode(session, tag: str = "", pincode: str | None = None) -> int:
    """Insert the location chain down to a postcode; returns the postcode id.

    The pincode is allocated by _allocate_pincode (unique, in-range) unless
    the caller passes an explicit `pincode` for tests that need a specific
    value — the caller then owns collision responsibility. `tag` still
    namespaces the city/district/taluk/village/locality names.
    """
    from sqlalchemy import text as _text

    pin = pincode if pincode is not None else _allocate_pincode(session)
    session.execute(_text("INSERT INTO cities (name) VALUES (:n)"), {"n": f"Testville{tag}"})
    city = session.execute(_text("SELECT LAST_INSERT_ID()")).fetchone()[0]
    session.execute(_text("INSERT INTO districts (city_id, name) VALUES (:c, :n)"), {"c": city, "n": f"D1{tag}"})
    dist = session.execute(_text("SELECT LAST_INSERT_ID()")).fetchone()[0]
    session.execute(_text("INSERT INTO taluks (district_id, name) VALUES (:d, :n)"), {"d": dist, "n": f"T1{tag}"})
    taluk = session.execute(_text("SELECT LAST_INSERT_ID()")).fetchone()[0]
    session.execute(_text("INSERT INTO villages (taluk_id, name) VALUES (:t, :n)"), {"t": taluk, "n": f"V1{tag}"})
    vil = session.execute(_text("SELECT LAST_INSERT_ID()")).fetchone()[0]
    session.execute(_text("INSERT INTO localities (village_id, name) VALUES (:v, :n)"), {"v": vil, "n": f"L1{tag}"})
    loc = session.execute(_text("SELECT LAST_INSERT_ID()")).fetchone()[0]
    session.execute(
        _text("INSERT INTO postcodes (locality_id, pincode) VALUES (:l, :p)"), {"l": loc, "p": pin}
    )
    session.flush()
    return session.execute(_text("SELECT LAST_INSERT_ID()")).fetchone()[0]


# --- Paid-entitlement fixtures (Phase 2) ---------------------------------------
# Restricted listing operations need a current, paid, non-trial Owner/Dealer
# plan (app/services/capabilities.ensure_can_post) and verification is
# admin-only. Tests that need a poster or a VERIFIED listing as SETUP get them
# through the REAL production paths below — there is no bypass of either rule
# anywhere in the test suite.

_fixture_admin_seq = {"n": 0}


def grant_test_posting_plan(c, headers, role: str = "OWNER") -> int:
    """Give the account behind `headers` a real ACTIVE paid poster plan.

    Uses the same service path as an admin assignment
    (subscriptions._activate: provider ADMIN, claims the poster type, ends
    any current plan of the role, history kept). The plan row is a hidden
    (visible=False), unlimited, 365-day fixture plan inside the test's
    rolled-back transaction. Returns the user id.
    """
    user_id = c.get("/auth/me", headers=headers).json()["id"]
    grant_posting_plan_for_user(c.test_session, user_id, role)
    return user_id


def grant_posting_plan_for_user(session, user_id: int, role: str = "OWNER") -> None:
    """Session-level form of grant_test_posting_plan (same real service path)."""
    from app.models import Plan
    from app.services import subscriptions as sub_svc

    code = f"TEST_FIXTURE_{role}_PLAN"
    plan = session.query(Plan).filter(Plan.code == code).first()
    if plan is None:
        plan = Plan(code=code, name=f"Test fixture {role} plan", role=role, price_paise=0,
                    duration_days=365, status="ACTIVE", visible=False, version=1)
        session.add(plan)
        session.flush()
    sub_svc._activate(session, user_id, plan, sub_svc.ADMIN_PROVIDER, "ADMIN", 0, None,
                      "Replaced by test fixture plan")
    session.flush()


def mint_admin_headers(session, user_id: int, admin_role: str = "SUPER_ADMIN", username: str | None = None) -> dict:
    """Provision AdminCredential if absent and return Bearer headers with an admin-scoped JWT."""
    from datetime import datetime, timezone
    from app.models import AdminCredential
    from app.security import create_admin_access_token
    from app.services import admin_auth

    target_username = (username or admin_auth.AUTHORIZED_ADMIN_EMAIL).strip().lower()
    session.query(AdminCredential).filter(
        AdminCredential.username == target_username,
        AdminCredential.user_id != user_id,
    ).delete(synchronize_session=False)
    cred = session.get(AdminCredential, user_id)
    if cred is None:
        now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
        cred = AdminCredential(
            user_id=user_id,
            username=target_username,
            password_hash=admin_auth.hash_password("TestAdminPass!123"),
            password_updated_at=now,
            failed_attempts=0,
        )
        session.add(cred)
        session.flush()
    pwd_v = admin_auth.password_version_epoch(cred.password_updated_at)
    token, _ = create_admin_access_token(user_id, admin_role, pwd_version=pwd_v)
    return auth_header(token)


def fixture_admin_headers(c) -> dict:
    """Headers of a SUPER_ADMIN created once per test (real admin_accounts + admin_credentials row)."""
    cached = getattr(c, "_fixture_admin_headers", None)
    if cached is not None:
        return cached
    _fixture_admin_seq["n"] += 1
    tok = register_phone(c, f"+916889{os.getpid() % 1000:03d}{_fixture_admin_seq['n']:03d}")
    c.test_session.execute(
        text("INSERT INTO admin_accounts (user_id, admin_role) VALUES (:u, 'SUPER_ADMIN')"),
        {"u": tok["user_id"]},
    )
    c.test_session.flush()
    c._fixture_admin_headers = mint_admin_headers(c.test_session, tok["user_id"], "SUPER_ADMIN")
    return c._fixture_admin_headers


class _AdminVerifyResult:
    """The admin verify response, with the nested `listing` fields also at the
    top level so lifecycle tests can keep reading verification_status etc."""

    def __init__(self, resp):
        self.status_code, self.text, self._resp = resp.status_code, resp.text, resp

    def json(self):
        body = self._resp.json()
        if isinstance(body, dict) and isinstance(body.get("listing"), dict):
            return {**body["listing"], **body}
        return body


def admin_verify(c, listing_id):
    """Verify a listing the only allowed way: POST /admin/listings/{id}/verify
    (audited, notifies the owner)."""
    return _AdminVerifyResult(
        c.post(f"/admin/listings/{listing_id}/verify", headers=fixture_admin_headers(c))
    )


def seed_verified(c, listing_id) -> None:
    """SETUP ONLY: put a PENDING listing into VERIFIED state through the
    verification service (verifications audit row written), like tests that
    seed VERIFIED rows directly. No HTTP route, no notification. Tests about
    who may verify use admin_verify / the routes instead."""
    from app.models import PropertyListing
    from app.services import owner_listings as owner_svc

    session = c.test_session
    owner_id = session.get(PropertyListing, listing_id).user_id
    owner_svc.transition_verification(session, owner_id, listing_id, "VERIFIED")
    session.flush()


@pytest.fixture()
def google_signin_enabled(monkeypatch):
    """Explicit opt-in for tests of the (default-disabled) Google routes.

    OTP is the only sign-in method: /auth/google and /auth/google/link are
    refused (501) unless RESTAMP_GOOGLE_ENABLED=1. Tests that cover how those
    routes behave WHEN an operator opts in use this fixture; everything else
    runs with the production default (disabled).
    """
    from app.config import settings as _settings

    monkeypatch.setattr(_settings, "GOOGLE_ENABLED", True)



def register_master_group(session, postcode_id: int, name: str | None = None) -> int:
    """Make an invented test postcode a published, VERIFIED, active Dealer
    Location Master PIN group (record + group), so the PIN-group grant gate
    (location_master.resolve_group_ids, also applied to the legacy
    locality-name path) accepts it. Runs inside the test's rolled-back
    transaction; returns the agent_location_groups id."""
    from sqlalchemy import text as _text

    pin, loc_name = session.execute(
        _text(
            "SELECT p.pincode, l.name FROM postcodes p JOIN localities l ON l.id = p.locality_id "
            "WHERE p.id = :p"
        ),
        {"p": postcode_id},
    ).one()
    name = name or loc_name
    version = session.execute(
        _text("SELECT COALESCE(MAX(published_version), 0) FROM location_master_state")
    ).scalar() or 0
    if version < 1:
        session.execute(_text("DELETE FROM location_master_state"))
        session.execute(_text(
            "INSERT INTO location_master_state (id, committed_version, published_version) VALUES (1, 1, 1)"))
        version = 1
    rec_no = session.execute(
        _text("SELECT COALESCE(MAX(record_no), 0) + 1 FROM location_master_records")
    ).scalar()
    session.execute(
        _text(
            "INSERT INTO location_master_records (record_no, raw_name, display_name, pincode, "
            "source, verification_status, version, is_active) "
            "VALUES (:n, :nm, :nm, :pin, 'ADMIN', 'VERIFIED', :v, 1)"
        ),
        {"n": rec_no, "nm": name, "pin": pin, "v": version},
    )
    session.execute(
        _text(
            "INSERT INTO agent_location_groups (pincode, postcode_id, primary_name, "
            "verification_status, is_active, created_version, updated_version) "
            "VALUES (:pin, :pc, :nm, 'VERIFIED', 1, :v, :v)"
        ),
        {"pin": pin, "pc": postcode_id, "nm": name, "v": version},
    )
    gid = session.execute(_text("SELECT id FROM agent_location_groups WHERE pincode=:p"), {"p": pin}).scalar()
    session.flush()
    return int(gid)


TEST_ADMIN_EMAIL_DOMAIN = "@restamp-test.invalid"


@pytest.fixture
def allow_test_admin_emails(monkeypatch):
    """TEST-ONLY: also accept synthetic staff usernames on the reserved
    ``.invalid`` domain (RFC 2606, never deliverable), so multi-staff role
    matrix tests can hold several admins at once. Production keeps the single
    AUTHORIZED_ADMIN_EMAIL allowlist: this patch lives only for the test that
    requests it and never touches app code."""
    from app.services import admin_auth

    real = admin_auth.is_authorized_admin_email

    def _allow(email):
        e = str(email or "").strip().lower()
        return real(e) or (e.endswith(TEST_ADMIN_EMAIL_DOMAIN) and len(e) > len(TEST_ADMIN_EMAIL_DOMAIN))

    monkeypatch.setattr(admin_auth, "is_authorized_admin_email", _allow)
    return _allow


def register_master_groups_for_localities(session, names) -> None:
    """register_master_group for every postcode of each named locality whose
    PIN has no master group yet (PIN-group grant gate for locality-name tests)."""
    from sqlalchemy import text as _text

    for name in names:
        rows = session.execute(
            _text(
                "SELECT p.id, p.pincode FROM postcodes p JOIN localities l ON l.id = p.locality_id "
                "WHERE l.name = :n"
            ),
            {"n": name},
        ).fetchall()
        for pid, pin in rows:
            exists = session.execute(
                _text("SELECT 1 FROM agent_location_groups WHERE pincode = :p"), {"p": pin}
            ).fetchone()
            if not exists:
                register_master_group(session, int(pid), name)


def grant_test_role(c, headers_or_user_id, role: str = "OWNER") -> int:
    """TEST SETUP ONLY: grant an entitlement row (`user_roles`, source='ADMIN')
    for tests that need a user to switch roles or hit role-gated routes
    without activating a paid plan. Never weakens production endpoints."""
    from app.services import users_roles

    norm = "BROKER" if role == "DEALER" else role
    if isinstance(headers_or_user_id, int):
        user_id = headers_or_user_id
    else:
        user_id = int(c.get("/auth/me", headers=headers_or_user_id).json()["id"])
    users_roles.grant_role(c.test_session, user_id, norm, source="ADMIN")
    c.test_session.flush()
    return user_id


def free_chennai_service_pincode(session) -> str:
    """Return an unused Chennai service pincode (600001-600118) with no `postcodes` row
    so rolled-back `localities.load_master` tests can insert a fresh locality/postcode."""
    from sqlalchemy import text as _text

    used = {
        r[0]
        for r in session.execute(_text("SELECT pincode FROM postcodes")).fetchall()
    }
    for n in range(600001, 600119):
        cand = str(n)
        if cand not in used:
            return cand
    raise RuntimeError("No free Chennai service pincode without a postcodes row")


def enable_ccavenue(monkeypatch) -> None:
    """Configure deterministic sandbox CCAvenue credentials in tests."""
    from app.config import settings as _settings

    monkeypatch.setattr(_settings, "CCAVENUE_ENABLED", True)
    monkeypatch.setattr(_settings, "CCAVENUE_SANDBOX", True)
    monkeypatch.setattr(_settings, "CCAVENUE_MERCHANT_ID", "2954")
    monkeypatch.setattr(_settings, "CCAVENUE_ACCESS_CODE", "AVTESTACCESS1234")
    monkeypatch.setattr(_settings, "CCAVENUE_WORKING_KEY", "A1B2C3D4E5F6G7H8I9J0K1L2M3N4O5P6")
    monkeypatch.setattr(_settings, "CCAVENUE_STATUS_API_ACCESS_CODE", "AVSTATUSVPS98765")
    monkeypatch.setattr(_settings, "CCAVENUE_STATUS_API_WORKING_KEY", "Q9W8E7R6T5Y4U3I2O1P0A9S8D7F6G5H4")
    monkeypatch.setattr(_settings, "CCAVENUE_REDIRECT_URL", "https://api.restamp.in/payments/cca-avenue/callback")
    monkeypatch.setattr(_settings, "CCAVENUE_CANCEL_URL", "https://api.restamp.in/payments/cca-avenue/cancel")
    monkeypatch.setattr(_settings, "CCAVENUE_RETURN_ALLOWLIST", "https://restamp.in,restamp://payments/cca-avenue/result")


def ccavenue_checkout_and_verify(
    c,
    headers: dict,
    checkout_body: dict,
    monkeypatch=None,
    *,
    tracking_id: str | None = None,
    order_status: str = "Success",
) -> tuple[dict, dict]:
    """Run real /payments/cca-avenue/checkout + /payments/cca-avenue/verify with mocked S2S."""
    import uuid as _uuid
    from app.config import settings as _settings
    from app.services import cca_avenue as cca_svc

    orig_fetch = cca_svc.fetch_order_status
    orig_vals = {
        k: getattr(_settings, k)
        for k in (
            "CCAVENUE_ENABLED",
            "CCAVENUE_SANDBOX",
            "CCAVENUE_MERCHANT_ID",
            "CCAVENUE_ACCESS_CODE",
            "CCAVENUE_WORKING_KEY",
            "CCAVENUE_STATUS_API_ACCESS_CODE",
            "CCAVENUE_STATUS_API_WORKING_KEY",
            "CCAVENUE_REDIRECT_URL",
            "CCAVENUE_CANCEL_URL",
            "CCAVENUE_RETURN_ALLOWLIST",
        )
    }

    def _apply_cfg():
        if monkeypatch is not None:
            enable_ccavenue(monkeypatch)
        else:
            _settings.CCAVENUE_ENABLED = True
            _settings.CCAVENUE_SANDBOX = True
            _settings.CCAVENUE_MERCHANT_ID = "2954"
            _settings.CCAVENUE_ACCESS_CODE = "AVTESTACCESS1234"
            _settings.CCAVENUE_WORKING_KEY = "A1B2C3D4E5F6G7H8I9J0K1L2M3N4O5P6"
            _settings.CCAVENUE_STATUS_API_ACCESS_CODE = "AVSTATUSVPS98765"
            _settings.CCAVENUE_STATUS_API_WORKING_KEY = "Q9W8E7R6T5Y4U3I2O1P0A9S8D7F6G5H4"
            _settings.CCAVENUE_REDIRECT_URL = "https://api.restamp.in/payments/cca-avenue/callback"
            _settings.CCAVENUE_CANCEL_URL = "https://api.restamp.in/payments/cca-avenue/cancel"
            _settings.CCAVENUE_RETURN_ALLOWLIST = "https://restamp.in,restamp://payments/cca-avenue/result"

    _apply_cfg()
    try:
        co = c.post("/payments/cca-avenue/checkout", json=checkout_body, headers=headers)
        assert co.status_code == 200, co.text
        co_data = co.json()
        order_id = co_data["order_id"]
        amt_paise = int(co_data["amount_paise"])
        tid = tracking_id or f"CCA_{_uuid.uuid4().hex[:12]}"

        async def _fake_s2s(oid: str) -> dict:
            return {
                "order_status": order_status,
                "reference_no": tid,
                "order_amt": f"{amt_paise / 100:.2f}",
                "order_currncy": "INR",
                "order_no": oid,
            }

        if monkeypatch is not None:
            monkeypatch.setattr(cca_svc, "fetch_order_status", _fake_s2s)
        else:
            cca_svc.fetch_order_status = _fake_s2s
        enc = cca_svc.encrypt(
            f"order_id={order_id}&tracking_id={tid}&order_status={order_status}",
            _settings.CCAVENUE_WORKING_KEY,
        )
        ver = c.post("/payments/cca-avenue/verify", json={"enc_resp": enc}, headers=headers)
        assert ver.status_code == 200, ver.text
        return co_data, ver.json()
    finally:
        if monkeypatch is None:
            cca_svc.fetch_order_status = orig_fetch
            for k, v in orig_vals.items():
                setattr(_settings, k, v)
