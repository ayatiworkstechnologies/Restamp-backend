#!/usr/bin/env python3
"""RESTAMP operator script: create an additional independent SUPER_ADMIN account.

Use this script when an active SUPER_ADMIN already exists in the database
(for first-time bootstrap when `admin_accounts` is empty, use
`scripts/bootstrap_admin.py` instead).

Security invariants:
- Refuses if NO admin account exists (must bootstrap first).
- Refuses unless the specified operator (`--operator-user-id` or
  `--operator-email`) is an existing, ACTIVE full-access admin holding
  `settings.manage_team` (SUPER_ADMIN or legacy ADMIN).
- Never modifies, deletes, resets, or alters the existing admin account or
  its permissions.
- Checks for duplicate email/username across `admin_credentials.username`,
  `users.email`, `auth_identities.provider_identifier`, and `user_emails.email`
  before writing anything.
- Creates an isolated `users` row with NO customer BUYER/OWNER/BROKER roles,
  NO `user_current_role`, NO phone numbers, NO OTP identities, and NO
  `auth_identities` or `user_emails` records.
- Grants `SUPER_ADMIN` via `app.services.admin.grant_staff()` and stores the
  scrypt-hashed credential via `app.services.admin_auth.set_admin_credentials()`.
- Records the existing operator's `user_id` in `audit_logs`
  (`ADMIN_STAFF_GRANTED`, `ADMIN_STAFF_CREDENTIALS_SET`, and
  `ADMIN_STAFF_PROVISIONED`).
- Executes all writes inside ONE database transaction; rolls back completely
  on any failure or refusal.
- Enforces interactive TTY confirmation and hidden password prompt with
  confirmation. Never accepts passwords on the CLI and never prints or logs
  passwords, password hashes, tokens, or database URLs.
- Local `restamp_dev` only by default. Production requires BOTH
  `--allow-production` AND `RESTAMP_ALLOW_PROD_ADMIN_PROVISION=1`.

Usage:
    python3 scripts/create_admin_staff.py \\
        --operator-email <existing-super-admin-email> \\
        --username info@restamp.in \\
        --display-name "Restamp Admin" \\
        --allow-production

Exit codes: 0 created, 2 refused (nothing changed), 1 unexpected error
(transaction rolled back).
"""
from __future__ import annotations

import argparse
import getpass
import os
import sys
from typing import Callable

# Allow `python3 scripts/create_admin_staff.py` from the backend root.
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

ALLOWED_DATABASE = "restamp_dev"
TARGET_ROLE = "SUPER_ADMIN"
PROVISION_AUDIT_ACTION = "ADMIN_STAFF_PROVISIONED"
PROD_PROVISION_ENV = "RESTAMP_ALLOW_PROD_ADMIN_PROVISION"
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


class Refused(Exception):
    """A safety or authorization check failed. Safe to print (no secrets/PII)."""


def confirmation_phrase(username: str, operator_user_id: int) -> str:
    return f"CREATE {TARGET_ROLE} {username} BY OPERATOR {int(operator_user_id)}"


def check_database_url(url: str | None, *, allow_production: bool = False) -> None:
    """Validate database URL before importing `app.db`.

    Messages never echo the URL, host, or any credential component.
    """
    from sqlalchemy.engine import make_url

    if not url or not str(url).strip():
        raise Refused("RESTAMP_DATABASE_URL is not set.")
    try:
        parsed = make_url(str(url).strip())
    except Exception:
        raise Refused("RESTAMP_DATABASE_URL could not be parsed.") from None
    if not parsed.drivername.startswith("mysql"):
        raise Refused(
            "Only MySQL databases are supported."
            if allow_production
            else "Only the local MySQL restamp_dev database is supported."
        )
    if allow_production:
        if os.environ.get(PROD_PROVISION_ENV, "").strip() != "1":
            raise Refused(f"{PROD_PROVISION_ENV}=1 is required alongside --allow-production.")
        if not (parsed.database or "").strip():
            raise Refused("Database name is missing from RESTAMP_DATABASE_URL.")
        return
    has_socket = bool(parsed.query.get("unix_socket"))
    host = (parsed.host or "").strip().lower()
    if not has_socket and host not in _LOCAL_HOSTS:
        raise Refused("The database host is not local (localhost / 127.0.0.1 / unix socket required).")
    if (parsed.database or "").strip() != ALLOWED_DATABASE:
        raise Refused(f"Only the '{ALLOWED_DATABASE}' database is allowed.")


def _normalize_target_email(raw: str | None) -> str:
    from fastapi import HTTPException
    from app.services import admin_auth, email as email_svc

    value = str(raw or "").strip().lower()
    try:
        value = email_svc.normalize_email(value)
    except ValueError:
        raise Refused("Target --username must be a valid email address.") from None
    try:
        return admin_auth.normalize_username(value)
    except HTTPException as exc:
        raise Refused(str(exc.detail)) from None


def _normalize_display_name(raw: str | None) -> str:
    cleaned = str(raw or "").strip()
    if not cleaned:
        raise Refused("--display-name is required and cannot be blank.")
    if len(cleaned) > 255:
        raise Refused("--display-name cannot exceed 255 characters.")
    return cleaned


def _resolve_operator(
    db,
    *,
    operator_user_id: int | None,
    operator_email: str | None,
    for_update: bool = False,
):
    """Resolve and verify an active, authorized full-access admin operator."""
    from sqlalchemy import func
    from app.models import AdminAccount, AdminCredential, User
    from app.services import admin_rbac

    if (operator_user_id is None) == (not (operator_email or "").strip()):
        raise Refused("Specify exactly one of --operator-user-id or --operator-email.")

    if operator_user_id is not None:
        if operator_user_id < 1:
            raise Refused("--operator-user-id must be a positive integer.")
        q = db.query(User).filter(User.id == operator_user_id)
        if for_update:
            q = q.with_for_update()
        op_user = q.first()
        if op_user is None:
            raise Refused(f"Operator user {operator_user_id} does not exist.")
    else:
        norm_op_email = str(operator_email).strip().lower()
        cred_q = db.query(AdminCredential).filter(
            func.lower(AdminCredential.username) == norm_op_email
        )
        if for_update:
            cred_q = cred_q.with_for_update()
        cred = cred_q.first()
        if cred is None:
            raise Refused("Authorized operator account not found for --operator-email.")
        op_q = db.query(User).filter(User.id == cred.user_id)
        if for_update:
            op_q = op_q.with_for_update()
        op_user = op_q.first()
        if op_user is None:
            raise Refused("Operator user record does not exist.")

    if op_user.status != "active":
        raise Refused(f"Operator user {op_user.id} is not active (status: {op_user.status}).")

    acct_q = db.query(AdminAccount).filter(AdminAccount.user_id == op_user.id)
    if for_update:
        acct_q = acct_q.with_for_update()
    op_acct = acct_q.first()
    if op_acct is None:
        raise Refused(f"Operator user {op_user.id} does not have admin privileges.")
    if (
        op_acct.admin_role not in admin_rbac.FULL_ACCESS_ROLES
        or not admin_rbac.has_permission(op_acct.admin_role, "settings.manage_team")
    ):
        raise Refused(
            f"Operator user {op_user.id} (role: {op_acct.admin_role}) is not authorized "
            "to provision a SUPER_ADMIN account."
        )
    return op_user, op_acct


def _check_no_duplicates(db, norm_email: str) -> None:
    """Reject if `norm_email` already exists in any relevant identity/credential table."""
    from sqlalchemy import func
    from app.models import AdminCredential, AuthIdentity, User, UserEmail

    if (
        db.query(AdminCredential.user_id)
        .filter(func.lower(func.trim(AdminCredential.username)) == norm_email)
        .first()
        is not None
    ):
        raise Refused(f"Username '{norm_email}' already exists in admin_credentials.")
    if (
        db.query(User.id)
        .filter(func.lower(func.trim(User.email)) == norm_email)
        .first()
        is not None
    ):
        raise Refused(f"Email '{norm_email}' already exists in users.")
    if (
        db.query(AuthIdentity.id)
        .filter(func.lower(func.trim(AuthIdentity.provider_identifier)) == norm_email)
        .first()
        is not None
    ):
        raise Refused(f"Email '{norm_email}' already exists in auth_identities.")
    if (
        db.query(UserEmail.user_id)
        .filter(func.lower(func.trim(UserEmail.email)) == norm_email)
        .first()
        is not None
    ):
        raise Refused(f"Email '{norm_email}' already exists in user_emails.")


def create_admin_staff(
    db,
    *,
    operator_user_id: int | None = None,
    operator_email: str | None = None,
    username: str,
    display_name: str,
    password: str,
) -> dict:
    """Create a dedicated independent SUPER_ADMIN user + credentials + audits.

    Flushes only; caller owns commit/rollback so all writes are atomic.
    Never modifies the existing operator account or any customer role table.
    """
    from fastapi import HTTPException
    from app.models import AdminAccount
    from app.services import admin as admin_svc
    from app.services import admin_auth as admin_auth_svc
    from app.services import users_roles

    norm_email = _normalize_target_email(username)
    clean_name = _normalize_display_name(display_name)
    try:
        admin_auth_svc.validate_password_strength(password)
    except HTTPException as exc:
        raise Refused(str(exc.detail)) from None

    # Lock admin_accounts check so bootstrap vs staff provisioning cannot race.
    if db.query(AdminAccount).with_for_update().first() is None:
        raise Refused(
            "No existing admin account found. Use scripts/bootstrap_admin.py for the first admin."
        )

    op_user, op_acct = _resolve_operator(
        db,
        operator_user_id=operator_user_id,
        operator_email=operator_email,
        for_update=True,
    )
    _check_no_duplicates(db, norm_email)

    # Create a completely isolated User row with no customer roles or OTP identities.
    new_user = users_roles.create_user(db, display_name=clean_name, poster_type=None)
    new_user.email = norm_email
    new_uid = int(new_user.id)
    db.flush()

    try:
        admin_svc.grant_staff(db, int(op_user.id), new_uid, TARGET_ROLE)
        admin_auth_svc.set_admin_credentials(
            db,
            actor_admin_id=int(op_user.id),
            target_user_id=new_uid,
            username=norm_email,
            password=password,
            audit_action="ADMIN_STAFF_CREDENTIALS_SET",
        )
    except HTTPException as exc:
        raise Refused(str(exc.detail)) from None

    admin_svc.record_audit(
        db,
        int(op_user.id),
        PROVISION_AUDIT_ACTION,
        "admin_account",
        None,
        {
            "operator_user_id": int(op_user.id),
            "operator_admin_role": op_acct.admin_role,
            "target_user_id": new_uid,
            "target_admin_role": TARGET_ROLE,
            "username": norm_email,
            "via": "scripts/create_admin_staff.py",
        },
        entity_id=new_uid,
    )
    db.flush()
    return {
        "user_id": new_uid,
        "restamp_user_id": getattr(new_user, "restamp_user_id", None),
        "admin_role": TARGET_ROLE,
        "username": norm_email,
        "operator_user_id": int(op_user.id),
    }


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Provision an additional independent SUPER_ADMIN account (audited).",
    )
    op_group = parser.add_mutually_exclusive_group(required=True)
    op_group.add_argument("--operator-user-id", type=int, default=None, help="existing active SUPER_ADMIN users.id")
    op_group.add_argument("--operator-email", type=str, default=None, help="existing active SUPER_ADMIN admin username/email")
    parser.add_argument("--username", type=str, required=True, help="new dedicated admin login email (e.g. info@restamp.in)")
    parser.add_argument("--display-name", type=str, required=True, help="display name for the new admin account")
    parser.add_argument(
        "--allow-production",
        action="store_true",
        help=f"explicitly permit production provisioning (requires {PROD_PROVISION_ENV}=1)",
    )
    return parser.parse_args(argv)


def _prompt_password(password_fn: Callable[[str], str]) -> str:
    from fastapi import HTTPException
    from app.services.admin_auth import validate_password_strength

    pw1 = password_fn("Enter strong admin password (>=12 chars, upper/lower/digit/special): ")
    pw2 = password_fn("Confirm admin password: ")
    if pw1 != pw2:
        raise Refused("Passwords did not match.")
    try:
        validate_password_strength(pw1)
    except HTTPException as exc:
        raise Refused(str(exc.detail)) from None
    return pw1


def main(
    argv: list[str] | None = None,
    *,
    database_url: str | None = None,
    session_factory: Callable | None = None,
    input_fn: Callable[[str], str] = input,
    password_fn: Callable[[str], str] = getpass.getpass,
    stdin_is_tty: Callable[[], bool] = lambda: sys.stdin.isatty(),
    out: Callable[[str], None] = print,
) -> int:
    """Run additional SUPER_ADMIN provisioning. Keyword args are for tests only."""
    argv = sys.argv[1:] if argv is None else argv
    args = _parse_args(argv)

    try:
        norm_email = _normalize_target_email(args.username)
        clean_name = _normalize_display_name(args.display_name)
        if database_url is None:
            from app.config import is_production, settings

            if is_production() and not args.allow_production:
                raise Refused("This process is classified as production. Pass --allow-production.")
            database_url = settings.DATABASE_URL
        check_database_url(database_url, allow_production=bool(args.allow_production))
    except Refused as e:
        out(f"REFUSED: {e} Nothing was changed.")
        return 2

    if session_factory is None:
        # Imported only now: app.db builds its engine from the URL checked above.
        from app.db import SessionLocal

        session_factory = SessionLocal

    db = session_factory()
    try:
        from app.models import AdminAccount

        if db.query(AdminAccount).first() is None:
            raise Refused(
                "No existing admin account found. Use scripts/bootstrap_admin.py for the first admin."
            )
        op_user, op_acct = _resolve_operator(
            db,
            operator_user_id=args.operator_user_id,
            operator_email=args.operator_email,
            for_update=False,
        )
        _check_no_duplicates(db, norm_email)

        if not stdin_is_tty():
            raise Refused("An interactive terminal is required for confirmation and hidden password input.")

        out(f"Operator: user {op_user.id} (admin_role: {op_acct.admin_role}).")
        out(f"Target: new dedicated {TARGET_ROLE} account '{norm_email}' (display_name: '{clean_name}').")
        out("Existing admin accounts and permissions will NOT be modified.")
        if args.allow_production:
            out("WARNING: PRODUCTION MODE ACTIVE.")

        phrase = confirmation_phrase(norm_email, int(op_user.id))
        answer = input_fn(f"Type '{phrase}' to continue: ")
        if (answer or "").strip() != phrase:
            raise Refused("Confirmation did not match.")

        password = _prompt_password(password_fn)
        result = create_admin_staff(
            db,
            operator_user_id=int(op_user.id),
            username=norm_email,
            display_name=clean_name,
            password=password,
        )
        db.commit()
        out(
            f"Created {result['admin_role']} user {result['user_id']} "
            f"(restamp_user_id: {result['restamp_user_id'] or 'pending'}, "
            f"username: {result['username']}, operator_user_id: {result['operator_user_id']}). "
            "Sign in at /admin-login (POST /admin/auth/login) and verify with GET /admin/me."
        )
        return 0
    except Refused as e:
        db.rollback()
        out(f"REFUSED: {e} Nothing was changed.")
        return 2
    except Exception as e:
        db.rollback()
        out(f"ERROR: {type(e).__name__}; the transaction was rolled back and nothing was changed.")
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
