#!/usr/bin/env python3
"""Safe real SMTP verification script for RESTAMP.

Reads SMTP configuration via `app.config.settings` (from process environment /
backend `.env`). Refuses to send unless:
- `RESTAMP_EMAIL_PROVIDER=smtp`, `RESTAMP_EMAIL_FROM`, `RESTAMP_SMTP_HOST`, and
  complete credentials/security settings are configured, AND
- `RESTAMP_SMTP_TEST_RECIPIENT` is configured (and if `--to` is supplied, it
  must match `RESTAMP_SMTP_TEST_RECIPIENT`).

Never prints passwords, usernames, or full credentials. Distinguishes between
SMTP relay acceptance and actual recipient inbox placement.

Usage:
    python3 scripts/test_smtp.py --check-only
    python3 scripts/test_smtp.py
"""
from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.config import settings  # noqa: E402
from app.services import email_providers  # noqa: E402
from app.services.email_providers import EmailSendError  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Safely test RESTAMP SMTP connection and test email delivery.")
    parser.add_argument("--check-only", action="store_true", help="Only test TCP/TLS/STARTTLS + SMTP login without sending an email.")
    parser.add_argument("--to", default=None, help="Must match RESTAMP_SMTP_TEST_RECIPIENT if supplied.")
    args = parser.parse_args(argv)

    provider_name = (settings.EMAIL_PROVIDER or "").strip().lower()
    if provider_name != "smtp":
        print(f"SKIP: RESTAMP_EMAIL_PROVIDER is '{provider_name or 'disabled'}', not 'smtp'.")
        return 2

    provider = email_providers.get_provider()
    if not getattr(provider, "enabled", False) or getattr(provider, "name", "") != "smtp":
        print("FAIL: SMTP provider configuration is incomplete or invalid. Check RESTAMP_EMAIL_FROM, RESTAMP_SMTP_HOST, RESTAMP_SMTP_PORT, RESTAMP_SMTP_SECURITY, RESTAMP_SMTP_USERNAME, and RESTAMP_SMTP_PASSWORD.")
        return 2

    try:
        if args.check_only:
            conn = provider.check_connection()
            print(
                f"OK: SMTP handshake/auth succeeded (host={conn['host']}, port={conn['port']}, "
                f"security={conn['security']}, authenticated={conn['authenticated']})."
            )
            return 0
        res = email_providers.send_test_email(to_email=args.to)
    except ValueError as exc:
        print(f"FAIL: {exc}")
        return 2
    except EmailSendError as exc:
        print(f"FAIL: SMTP operation failed with error kind '{exc.kind}'.")
        return 1

    print(
        f"OK: {res['status']} (host={res['host']}, port={res['port']}, security={res['security']}, "
        f"recipient={res['recipient']}, message_id={res['message_id']})."
    )
    print(f"NOTE: {res['note']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
