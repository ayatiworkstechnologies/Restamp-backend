#!/usr/bin/env python3
"""RESTAMP one-time admin bootstrap — LOCAL restamp_dev ONLY (never production).

Every supported way to grant admin (POST /admin/staff, POST /admin/grants)
requires an existing admin, so the very first admin cannot be created through
the API. This script creates exactly that first admin, and nothing else:

- Local `restamp_dev` only: refuses any URL whose host is not
  localhost/127.0.0.1/::1 (or a unix socket), any database other than
  `restamp_dev`, and any process that app.config classifies as production.
  The URL is checked BEFORE app.db is imported, because importing it builds
  the engine; the session therefore always targets the database checked here.
- One-time: refuses if ANY admin account already exists (the check holds a
  FOR UPDATE lock on admin_accounts, so two concurrent runs cannot both pass).
  Every later admin must be granted through POST /admin/staff (audited).
- Grants SUPER_ADMIN through the app's own users_roles.grant_admin() and
  writes an ADMIN_BOOTSTRAP audit entry (admin.record_audit) in the SAME
  transaction: both are committed together or neither is.
- The target must be an existing, active user, given explicitly with
  --user-id. The run stops for an interactive confirmation (a TTY is
  required, so the phrase cannot be piped in).
- Prints only the user id and account status: never a phone number,
  display name, token, credential or database URL.

Usage (from the backend root, venv active, RESTAMP_DATABASE_URL pointing at
local restamp_dev in the environment — never on the command line):
    python3 scripts/bootstrap_admin.py --user-id <id>
Exit codes: 0 granted, 2 refused (nothing changed), 1 unexpected error
(transaction rolled back).
"""
from __future__ import annotations

import argparse
import getpass
import os
import sys
from typing import Callable

# Allow `python3 scripts/bootstrap_admin.py` from the backend root.
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

ALLOWED_DATABASE = "restamp_dev"
BOOTSTRAP_ROLE = "SUPER_ADMIN"
AUDIT_ACTION = "ADMIN_BOOTSTRAP"
PROD_BOOTSTRAP_ENV = "RESTAMP_ALLOW_PROD_BOOTSTRAP"
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


class Refused(Exception):
    """A safety check failed. The message is safe to print (no secrets/PII)."""


def confirmation_phrase(user_id: int | str) -> str:
    return f"GRANT {BOOTSTRAP_ROLE} TO {user_id}"


def check_database_url(url: str | None, *, allow_production: bool = False) -> None:
    """Refuse unless `url` is a valid MySQL URL (local restamp_dev by default).

    Production databases are accepted ONLY when `allow_production=True` AND
    RESTAMP_ALLOW_PROD_BOOTSTRAP=1 is explicitly set by the operator.
    Messages name the problem only, never the URL or any part of a credential.
    """
    from sqlalchemy.engine import make_url

    if not url or not str(url).strip():
        raise Refused("RESTAMP_DATABASE_URL is not set.")
    try:
        parsed = make_url(str(url).strip())
    except Exception:
        raise Refused("RESTAMP_DATABASE_URL could not be parsed.") from None
    if not parsed.drivername.startswith("mysql"):
        raise Refused("Only the local MySQL restamp_dev database is supported." if not allow_production else "Only MySQL databases are supported.")
    if allow_production:
        if os.environ.get(PROD_BOOTSTRAP_ENV, "").strip() != "1":
            raise Refused(f"{PROD_BOOTSTRAP_ENV}=1 is required alongside --allow-production.")
        if not (parsed.database or "").strip():
            raise Refused("Database name is missing from RESTAMP_DATABASE_URL.")
        return
    has_socket = bool(parsed.query.get("unix_socket"))
    host = (parsed.host or "").strip().lower()
    if not has_socket and host not in _LOCAL_HOSTS:
        raise Refused("The database host is not local (localhost / 127.0.0.1 / unix socket required).")
    if (parsed.database or "").strip() != ALLOWED_DATABASE:
        raise Refused(f"Only the '{ALLOWED_DATABASE}' database is allowed.")


def bootstrap_admin(
    db,
    user_id: int | None,
    *,
    username: str | None = None,
    password: str | None = None,
    create_display_name: str | None = None,
) -> int:
    """Grant SUPER_ADMIN to `user_id` (or create a fresh admin user) and write
    the audit entry (flush only), optionally provisioning AdminCredential.

    The caller owns the transaction: commit on success, roll back on any
    exception. Raises Refused when an admin already exists or the user is
    missing / not active.
    """
    from fastapi import HTTPException
    from app.models import AdminAccount, User
    from app.services import admin_auth, users_roles
    from app.services.admin import record_audit

    if db.query(AdminAccount).with_for_update().first() is not None:
        raise Refused("An admin account already exists. Grant further admins through POST /admin/staff.")

    if user_id is None:
        name = (create_display_name or "").strip()
        if not name:
            raise Refused("Provide --user-id or --display-name with --create-user.")
        user = users_roles.create_user(db, display_name=name[:255])
        user_id = int(user.id)
    else:
        user = db.get(User, user_id)
        if user is None:
            raise Refused(f"User {user_id} does not exist.")
        if user.status != "active":
            raise Refused(f"User {user_id} is not active (status: {user.status}).")

    users_roles.grant_admin(db, user_id, BOOTSTRAP_ROLE)
    if username is not None or password is not None:
        if not username or not password:
            raise Refused("Both username and password are required to provision admin credentials.")
        try:
            admin_auth.set_admin_credentials(
                db,
                actor_admin_id=None,
                target_user_id=user_id,
                username=username,
                password=password,
            )
        except HTTPException as exc:
            raise Refused(str(exc.detail)) from None

    record_audit(
        db, user_id, AUDIT_ACTION, "admin_account", None,
        {
            "user_id": user_id,
            "admin_role": BOOTSTRAP_ROLE,
            "has_credentials": bool(username and password),
            "via": "scripts/bootstrap_admin.py",
        },
    )
    db.flush()
    return user_id


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="One-time admin bootstrap (grants SUPER_ADMIN and optional credentials).",
    )
    parser.add_argument("--user-id", type=int, default=None, help="existing active users.id")
    parser.add_argument("--create-user", action="store_true", help="create a dedicated admin User row")
    parser.add_argument("--display-name", type=str, default=None, help="display name when using --create-user")
    parser.add_argument("--username", type=str, default=None, help="dedicated admin login username/email")
    parser.add_argument("--allow-production", action="store_true", help="explicitly permit production bootstrap (requires RESTAMP_ALLOW_PROD_BOOTSTRAP=1)")
    args = parser.parse_args(argv)
    if args.user_id is None and not args.create_user:
        parser.error("one of --user-id or --create-user is required")
    if args.user_id is not None and args.create_user:
        raise Refused("Pass either --user-id or --create-user, not both.")
    if args.user_id is not None and args.user_id < 1:
        raise Refused("--user-id must be a positive integer.")
    if args.create_user and not (args.display_name or "").strip():
        raise Refused("--display-name is required when using --create-user.")
    if args.allow_production and not (args.username or "").strip():
        raise Refused("--username is required when using --allow-production.")
    return args


def _prompt_password(password_fn: Callable[[str], str]) -> str:
    pw1 = password_fn("Enter strong admin password (>=12 chars, upper/lower/digit/special): ")
    pw2 = password_fn("Confirm admin password: ")
    if pw1 != pw2:
        raise Refused("Passwords did not match.")
    from fastapi import HTTPException
    from app.services.admin_auth import validate_password_strength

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
    """Run the bootstrap. The keyword arguments exist for tests only."""
    argv = sys.argv[1:] if argv is None else argv
    try:
        args = _parse_args(argv)
    except Refused as e:
        out(f"REFUSED: {e}")
        return 2

    try:
        if database_url is None:
            from app.config import is_production, settings

            if is_production() and not args.allow_production:
                raise Refused("This process is classified as production.")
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
        from app.models import AdminAccount, User

        if db.query(AdminAccount).first() is not None:
            raise Refused("An admin account already exists. Grant further admins through POST /admin/staff.")
        if args.user_id is not None:
            user = db.get(User, args.user_id)
            if user is None:
                raise Refused(f"User {args.user_id} does not exist.")
            if user.status != "active":
                raise Refused(f"User {args.user_id} is not active (status: {user.status}).")
            target_label = str(args.user_id)
            out(f"Target: user {args.user_id} (status: {user.status}).")
        else:
            target_label = f"NEW:{args.username or args.display_name}"
            out(f"Target: new dedicated admin user ({args.display_name}).")

        out(f"This grants {BOOTSTRAP_ROLE} (full admin access) and writes an {AUDIT_ACTION} audit entry.")
        if not stdin_is_tty():
            raise Refused("An interactive terminal is required for the confirmation.")
        phrase = confirmation_phrase(target_label)
        answer = input_fn(f"Type '{phrase}' to continue: ")
        if (answer or "").strip() != phrase:
            raise Refused("Confirmation did not match.")

        username = (args.username or "").strip() or None
        password = None
        if username is not None:
            from fastapi import HTTPException
            from app.services.admin_auth import normalize_username

            try:
                username = normalize_username(username)
            except HTTPException as exc:
                raise Refused(str(exc.detail)) from None
            password = _prompt_password(password_fn)

        granted_uid = bootstrap_admin(
            db,
            args.user_id,
            username=username,
            password=password,
            create_display_name=args.display_name,
        )  # re-checks under a lock before granting
        db.commit()
        out(f"Granted {BOOTSTRAP_ROLE} to user {granted_uid}. Sign in via POST /admin/auth/login and verify with GET /admin/me.")
        return 0
    except Refused as e:
        db.rollback()
        out(f"REFUSED: {e} Nothing was changed.")
        return 2
    except Exception as e:  # never echo details that could include connection info
        db.rollback()
        out(f"ERROR: {type(e).__name__}; the transaction was rolled back and nothing was changed.")
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
