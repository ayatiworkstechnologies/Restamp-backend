"""Tests for scripts/create_admin_staff.py and admin_auth allowlist hardening.

Database tests follow the repo's rolled-back outer transaction pattern
(same as tests/test_bootstrap_admin.py), so restamp_test is never mutated.
No real passwords, hashes, tokens, or connection URLs are ever printed.
"""
from __future__ import annotations

import importlib.util
import json
import pathlib
import uuid

import pytest
from fastapi import HTTPException
from sqlalchemy import delete, func, select

from app import config as config_module
from app import db as db_module
from app.db import engine
from app.models import (
    AdminAccount,
    AdminCredential,
    AuditLog,
    AuthIdentity,
    User,
    UserCurrentRole,
    UserEmail,
    UserRole,
)
from app.services import admin_auth as admin_auth_svc
from app.services import admin_rbac, users_roles

_SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "create_admin_staff.py"
_spec = importlib.util.spec_from_file_location("create_admin_staff_script", _SCRIPT)
staff_script = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(staff_script)

LOCAL_DEV = "mysql+pymysql://dev_user:s3cret-pass@localhost/restamp_dev?unix_socket=/tmp/mysql.sock"
PROD_URL = "mysql+pymysql://prod_user:p4ss@db.example.com/restamp_prod"
OP_PW = "ExistingOp!2026#Secure"
NEW_PW = "NewClientAdm!2026#Strong"


# --- pure URL & allowlist guards (no DB required) ---------------------------------

@pytest.mark.parametrize("url", [
    LOCAL_DEV,
    "mysql+pymysql://dev_user:s3cret-pass@localhost/restamp_dev",
    "mysql+pymysql://dev_user:s3cret-pass@127.0.0.1:3306/restamp_dev",
    "mysql+pymysql://dev_user:s3cret-pass@[::1]/restamp_dev",
])
def test_url_guard_accepts_local_restamp_dev(url):
    staff_script.check_database_url(url)


@pytest.mark.parametrize("url", [
    None,
    "",
    "not-a-url",
    "mysql+pymysql://u:s3cret-pass@remote.example.com/restamp_dev",
    "mysql+pymysql://u:s3cret-pass@localhost/restamp_test",
    "mysql+pymysql://u:s3cret-pass@localhost/restamp_prod",
    "postgresql://u:s3cret-pass@localhost/restamp_dev",
])
def test_url_guard_refuses_non_dev_without_prod_opt_in(url):
    with pytest.raises(staff_script.Refused) as exc:
        staff_script.check_database_url(url)
    msg = str(exc.value)
    assert "s3cret-pass" not in msg and "remote.example.com" not in msg and "://" not in msg


def test_url_guard_prod_requires_env_flag(monkeypatch):
    monkeypatch.delenv(staff_script.PROD_PROVISION_ENV, raising=False)
    with pytest.raises(staff_script.Refused) as exc:
        staff_script.check_database_url(PROD_URL, allow_production=True)
    assert staff_script.PROD_PROVISION_ENV in str(exc.value)

    monkeypatch.setenv(staff_script.PROD_PROVISION_ENV, "1")
    staff_script.check_database_url(PROD_URL, allow_production=True)


def test_authorized_admin_emails_env_override_and_fail_closed(monkeypatch):
    monkeypatch.delenv(admin_auth_svc.AUTHORIZED_ADMIN_EMAILS_ENV, raising=False)
    assert admin_auth_svc.authorized_admin_emails() == (admin_auth_svc.AUTHORIZED_ADMIN_EMAIL,)
    assert admin_auth_svc.is_authorized_admin_email(admin_auth_svc.AUTHORIZED_ADMIN_EMAIL)
    assert not admin_auth_svc.is_authorized_admin_email("random@example.com")

    monkeypatch.setenv(
        admin_auth_svc.AUTHORIZED_ADMIN_EMAILS_ENV,
        "  INFO@RESTAMP.IN , owner.ops@restamp.in ",
    )
    assert admin_auth_svc.authorized_admin_emails() == ("info@restamp.in", "owner.ops@restamp.in")
    assert admin_auth_svc.is_authorized_admin_email("info@restamp.in")
    assert admin_auth_svc.is_authorized_admin_email("OWNER.OPS@restamp.in")
    assert not admin_auth_svc.is_authorized_admin_email("other@restamp.in")

    # Non-empty whitespace-only env fails closed (never silently widens or falls back)
    monkeypatch.setenv(admin_auth_svc.AUTHORIZED_ADMIN_EMAILS_ENV, "   ,   ")
    assert admin_auth_svc.authorized_admin_emails() == ()
    assert not admin_auth_svc.is_authorized_admin_email(admin_auth_svc.AUTHORIZED_ADMIN_EMAIL)


# --- DB-backed tests (always rolled back) -----------------------------------------

@pytest.fixture()
def db_conn():
    conn = engine.connect()
    trans = conn.begin()
    try:
        yield conn
    finally:
        trans.rollback()
        conn.close()


def _session(conn):
    return db_module.sessionmaker(bind=conn, join_transaction_mode="create_savepoint")()


def _unique_email(prefix="target"):
    return f"{prefix}.{uuid.uuid4().hex[:8]}@restamp.in"


def _seed_existing_admin(conn, *, email=None, role="SUPER_ADMIN", status="active") -> tuple[int, str]:
    s = _session(conn)
    op_email = (email or _unique_email("existing.admin")).lower()
    user = users_roles.create_user(s, display_name="Existing Admin")
    user.email = op_email
    user.status = status
    s.flush()
    s.add(AdminAccount(user_id=user.id, admin_role=role))
    s.flush()
    s.add(
        AdminCredential(
            user_id=user.id,
            username=op_email,
            password_hash=admin_auth_svc.hash_password(OP_PW),
            password_updated_at=admin_auth_svc._utcnow_naive(),
            failed_attempts=0,
        )
    )
    s.commit()
    uid = int(user.id)
    s.close()
    return uid, op_email


def _run(
    conn,
    *,
    operator_user_id=None,
    operator_email=None,
    username="info@restamp.in",
    display_name="Restamp Admin",
    passwords=(NEW_PW, NEW_PW),
    answer=None,
    tty=True,
    allow_production=False,
    database_url=LOCAL_DEV,
):
    out, prompts = [], []
    pw_iter = iter(passwords)

    def _input(prompt):
        prompts.append(prompt)
        if answer is not None:
            return answer
        if operator_user_id is not None:
            return staff_script.confirmation_phrase(username.strip().lower(), operator_user_id)
        # Resolve expected phrase directly from prompt string
        start = prompt.index("'") + 1
        end = prompt.index("'", start)
        return prompt[start:end]

    argv = ["--username", username, "--display-name", display_name]
    if operator_user_id is not None:
        argv += ["--operator-user-id", str(operator_user_id)]
    if operator_email is not None:
        argv += ["--operator-email", operator_email]
    if allow_production:
        argv += ["--allow-production"]

    code = staff_script.main(
        argv,
        database_url=database_url,
        session_factory=lambda: _session(conn),
        input_fn=_input,
        password_fn=lambda _p: next(pw_iter),
        stdin_is_tty=lambda: tty,
        out=out.append,
    )
    return code, out, prompts


def test_successful_creation_isolation_audit_and_existing_admin_preserved(db_conn, client):
    c, _ = client
    op_uid, op_email = _seed_existing_admin(db_conn, role="SUPER_ADMIN")
    # Snapshot existing admin BEFORE provisioning
    before_op = db_conn.execute(
        select(
            AdminAccount.admin_role,
            AdminCredential.username,
            AdminCredential.password_hash,
            AdminCredential.password_updated_at,
        )
        .join(AdminCredential, AdminCredential.user_id == AdminAccount.user_id)
        .where(AdminAccount.user_id == op_uid)
    ).one()

    target_email = _unique_email("info")
    code, out, _ = _run(
        db_conn,
        operator_email=op_email,
        username=f"  {target_email.upper()}  ",
        display_name="Restamp Client Admin",
    )
    assert code == 0, out

    # Output never leaks password, hash, or connection details
    joined = "\n".join(out)
    assert NEW_PW not in joined
    assert "scrypt$" not in joined
    assert "s3cret-pass" not in joined

    # Separate User, AdminAccount(SUPER_ADMIN), scrypt AdminCredential
    new_cred = db_conn.execute(
        select(AdminCredential.user_id, AdminCredential.username, AdminCredential.password_hash).where(
            AdminCredential.username == target_email
        )
    ).one()
    new_uid = int(new_cred.user_id)
    assert new_uid != op_uid
    assert new_cred.password_hash.startswith("scrypt$")
    assert admin_auth_svc.verify_password(NEW_PW, new_cred.password_hash)

    new_acct_role = db_conn.execute(
        select(AdminAccount.admin_role).where(AdminAccount.user_id == new_uid)
    ).scalar()
    assert new_acct_role == "SUPER_ADMIN"

    # NO customer roles, active mode, phone, OTP, or auth identities attached
    assert db_conn.execute(select(func.count()).select_from(UserRole).where(UserRole.user_id == new_uid)).scalar() == 0
    assert db_conn.execute(select(func.count()).select_from(UserCurrentRole).where(UserCurrentRole.user_id == new_uid)).scalar() == 0
    assert db_conn.execute(select(func.count()).select_from(AuthIdentity).where(AuthIdentity.user_id == new_uid)).scalar() == 0
    assert db_conn.execute(select(func.count()).select_from(UserEmail).where(UserEmail.user_id == new_uid)).scalar() == 0

    # Operator identity recorded in audit_logs
    audits = db_conn.execute(
        select(AuditLog.user_id, AuditLog.action, AuditLog.after_json).where(
            AuditLog.user_id == op_uid,
            AuditLog.action.in_(("ADMIN_STAFF_GRANTED", "ADMIN_STAFF_CREDENTIALS_SET", "ADMIN_STAFF_PROVISIONED")),
        )
    ).all()
    actions = {a.action for a in audits}
    assert {"ADMIN_STAFF_GRANTED", "ADMIN_STAFF_CREDENTIALS_SET", "ADMIN_STAFF_PROVISIONED"} <= actions
    prov_rows = [a for a in audits if a.action == "ADMIN_STAFF_PROVISIONED"]
    payload = json.loads(prov_rows[-1].after_json) if isinstance(prov_rows[-1].after_json, str) else prov_rows[-1].after_json
    assert payload["operator_user_id"] == op_uid
    assert payload["target_user_id"] == new_uid
    assert payload["target_admin_role"] == "SUPER_ADMIN"
    assert payload["username"] == target_email
    assert NEW_PW not in json.dumps(payload)

    # Existing admin preserved byte-for-byte
    after_op = db_conn.execute(
        select(
            AdminAccount.admin_role,
            AdminCredential.username,
            AdminCredential.password_hash,
            AdminCredential.password_updated_at,
        )
        .join(AdminCredential, AdminCredential.user_id == AdminAccount.user_id)
        .where(AdminAccount.user_id == op_uid)
    ).one()
    assert after_op == before_op

    # Both accounts can authenticate independently via /admin/auth/login and /admin/me
    for email, pw, expected_uid in ((op_email, OP_PW, op_uid), (target_email, NEW_PW, new_uid)):
        r = c.post("/admin/auth/login", json={"email": email, "password": pw})
        assert r.status_code == 200, r.text
        tok = r.json()["access_token"]
        me = c.get("/admin/me", headers={"Authorization": f"Bearer {tok}"})
        assert me.status_code == 200
        assert me.json()["user_id"] == expected_uid
        assert me.json()["admin_role"] == "SUPER_ADMIN"
        assert set(me.json()["permissions"]) == set(admin_rbac.PERMISSIONS)


def test_duplicate_username_in_admin_credentials_refused(db_conn):
    op_uid, op_email = _seed_existing_admin(db_conn)
    code, out, _ = _run(db_conn, operator_user_id=op_uid, username=op_email.upper())
    assert code == 2 and "already exists in admin_credentials" in out[-1]


def test_duplicate_email_in_users_refused(db_conn):
    op_uid, _ = _seed_existing_admin(db_conn)
    dup = _unique_email("dup.user")
    s = _session(db_conn)
    u = users_roles.create_user(s, display_name="Existing User")
    u.email = dup
    s.commit()
    s.close()

    code, out, _ = _run(db_conn, operator_user_id=op_uid, username=dup)
    assert code == 2 and "already exists in users" in out[-1]


def test_duplicate_email_in_auth_identities_refused(db_conn):
    op_uid, _ = _seed_existing_admin(db_conn)
    dup = _unique_email("dup.ident")
    s = _session(db_conn)
    u = users_roles.create_user(s, display_name="OTP User")
    s.flush()
    s.add(AuthIdentity(user_id=u.id, provider="email", provider_identifier=dup))
    s.commit()
    s.close()

    code, out, _ = _run(db_conn, operator_user_id=op_uid, username=dup)
    assert code == 2 and "already exists in auth_identities" in out[-1]


def test_duplicate_email_in_user_emails_refused(db_conn):
    op_uid, _ = _seed_existing_admin(db_conn)
    dup = _unique_email("dup.uemail")
    s = _session(db_conn)
    u = users_roles.create_user(s, display_name="Email Pref User")
    s.flush()
    now = admin_auth_svc._utcnow_naive()
    s.add(UserEmail(user_id=u.id, email=dup, created_at=now, updated_at=now))
    s.commit()
    s.close()

    code, out, _ = _run(db_conn, operator_user_id=op_uid, username=dup)
    assert code == 2 and "already exists in user_emails" in out[-1]


@pytest.mark.parametrize("passwords", [
    ("weak", "weak"),
    ("alllowercase123!", "alllowercase123!"),
    ("ALLUPPERCASE123!", "ALLUPPERCASE123!"),
    ("NoDigitsHere!@#", "NoDigitsHere!@#"),
    ("NoSpecialChars123", "NoSpecialChars123"),
    (NEW_PW, "Different!2026#Valid"),
])
def test_invalid_or_mismatched_password_refused(db_conn, passwords):
    op_uid, _ = _seed_existing_admin(db_conn)
    target = _unique_email("badpw")
    code, out, _ = _run(db_conn, operator_user_id=op_uid, username=target, passwords=passwords)
    assert code == 2
    assert passwords[0] not in "\n".join(out)
    assert db_conn.execute(select(func.count()).select_from(AdminCredential).where(AdminCredential.username == target)).scalar() == 0


def test_refuses_when_no_admin_exists(db_conn):
    db_conn.execute(delete(AdminCredential))
    db_conn.execute(delete(AdminAccount))
    code, out, _ = _run(db_conn, operator_user_id=1, username=_unique_email("first"))
    assert code == 2 and "bootstrap_admin.py" in out[-1]


@pytest.mark.parametrize("role", ["OPERATIONS_MANAGER", "LISTING_REVIEWER", "SUPPORT_SPECIALIST"])
def test_refuses_unauthorized_operator_role(db_conn, role):
    op_uid, _ = _seed_existing_admin(db_conn, role=role)
    target = _unique_email("unauth")
    code, out, _ = _run(db_conn, operator_user_id=op_uid, username=target)
    assert code == 2 and "not authorized" in out[-1]
    assert db_conn.execute(select(func.count()).select_from(AdminCredential).where(AdminCredential.username == target)).scalar() == 0


@pytest.mark.parametrize("status", ["suspended", "closed"])
def test_refuses_inactive_operator(db_conn, status):
    op_uid, _ = _seed_existing_admin(db_conn, status=status)
    target = _unique_email("inactive.op")
    code, out, _ = _run(db_conn, operator_user_id=op_uid, username=target)
    assert code == 2 and "not active" in out[-1]


def test_refuses_non_admin_operator(db_conn):
    s = _session(db_conn)
    u = users_roles.create_user(s, display_name="Regular User")
    s.commit()
    uid = int(u.id)
    s.close()
    code, out, _ = _run(db_conn, operator_user_id=uid, username=_unique_email("regop"))
    assert code == 2 and "does not have admin privileges" in out[-1]


def test_refuses_production_without_flag_and_env(db_conn, monkeypatch):
    op_uid, _ = _seed_existing_admin(db_conn)
    target = _unique_email("prod")
    monkeypatch.setattr(config_module, "is_production", lambda: True)

    code1, out1, _ = _run(
        db_conn, operator_user_id=op_uid, username=target, allow_production=False, database_url=None
    )
    assert code1 == 2 and "--allow-production" in out1[-1]

    monkeypatch.delenv(staff_script.PROD_PROVISION_ENV, raising=False)
    code2, out2, _ = _run(
        db_conn, operator_user_id=op_uid, username=target, allow_production=True, database_url=PROD_URL
    )
    assert code2 == 2 and staff_script.PROD_PROVISION_ENV in out2[-1]


def test_transaction_rollback_on_audit_failure(db_conn, monkeypatch):
    from app.services import admin as admin_svc

    op_uid, _ = _seed_existing_admin(db_conn)
    target = _unique_email("rollback")

    def boom(*_a, **_k):
        raise RuntimeError("simulated audit failure")

    monkeypatch.setattr(admin_svc, "record_audit", boom)
    code, out, _ = _run(db_conn, operator_user_id=op_uid, username=target)
    assert code == 1 and out[-1].startswith("ERROR: RuntimeError")
    assert "simulated" not in out[-1]

    assert db_conn.execute(select(func.count()).select_from(User).where(User.email == target)).scalar() == 0
    assert db_conn.execute(select(func.count()).select_from(AdminCredential).where(AdminCredential.username == target)).scalar() == 0


def test_set_admin_credentials_rejects_unauthorized_actor(db_conn):
    s = _session(db_conn)
    low_uid, _ = _seed_existing_admin(db_conn, role="LISTING_REVIEWER")
    target_uid, _ = _seed_existing_admin(db_conn, role="SUPER_ADMIN")
    with pytest.raises(HTTPException) as exc:
        admin_auth_svc.set_admin_credentials(
            s,
            actor_admin_id=low_uid,
            target_user_id=target_uid,
            username=_unique_email("hijack"),
            password=NEW_PW,
        )
    assert exc.value.status_code == 403
    s.rollback()
    s.close()


def test_requires_tty_and_exact_confirmation(db_conn):
    op_uid, _ = _seed_existing_admin(db_conn)
    target = _unique_email("confirm")

    code_tty, out_tty, _ = _run(db_conn, operator_user_id=op_uid, username=target, tty=False)
    assert code_tty == 2 and "interactive terminal" in out_tty[-1]

    code_ans, out_ans, _ = _run(db_conn, operator_user_id=op_uid, username=target, answer="YES")
    assert code_ans == 2 and "Confirmation did not match" in out_ans[-1]
