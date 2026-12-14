#!/usr/bin/env python3
"""Test every RESTAMP email template by rendering and sending to RESTAMP_SMTP_TEST_RECIPIENT.

Discovers every template dynamically across both `email_templates.TEMPLATES`
(notification/verification templates) and `email_templates.TRANSACTIONAL_TEMPLATES`
(auth/listing/subscription/payment/SMTP-test templates) so no template can be
forgotten. Runs standalone without starting the FastAPI application.

Never accepts arbitrary recipient addresses, never hardcodes credentials, and
continues testing all remaining templates if any individual template fails.

Usage:
    .venv/bin/python scripts/test_all_email_templates.py
    .venv/bin/python scripts/test_all_email_templates.py --dry-run
"""
from __future__ import annotations

import argparse
import os
import sys
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.config import settings  # noqa: E402
from app.services import email as email_svc  # noqa: E402
from app.services import email_providers, email_templates  # noqa: E402
from app.services.email_providers import EmailMessage, EmailSendError  # noqa: E402


_SAMPLE_DATA: dict[str, dict] = {
    "VERIFY_EMAIL": {
        "label": "Email Address Verification OTP",
        "code": "482913",
        "code_minutes": 15,
    },
    "EMAIL_LOGIN_OTP": {
        "label": "Email Sign-In OTP",
        "code": "739204",
        "code_minutes": 10,
    },
    "EMAIL_CHANGE_OTP": {
        "label": "Email Change Verification OTP",
        "code": "519283",
        "code_minutes": 10,
    },
    "ACCOUNT_DELETION_OTP": {
        "label": "Account Deletion Verification OTP",
        "code": "628491",
        "code_minutes": 10,
    },
    "ACCOUNT_WELCOME": {
        "label": "Welcome Email",
        "target_kind": "ACCOUNT",
    },
    "ACCOUNT_SUSPENDED": {
        "label": "Account Suspended",
        "target_kind": "ACCOUNT",
    },
    "ACCOUNT_REACTIVATED": {
        "label": "Account Reactivated",
        "target_kind": "ACCOUNT",
    },
    "LISTING_SUBMITTED": {
        "label": "Listing Submitted",
        "message": "Your property listing “Emerald Greens Villa, Adyar” has been submitted and is pending verification.",
        "target_kind": "OWNER_LISTING",
    },
    "LISTING_VERIFIED": {
        "label": "Listing Verified",
        "message": "Your property listing “Emerald Greens Villa, Adyar” has been verified and is now live.",
        "target_kind": "OWNER_LISTING",
    },
    "LISTING_REJECTED": {
        "label": "Listing Rejected",
        "message": "Your property listing “Emerald Greens Villa, Adyar” was rejected. Review it and resubmit.",
        "target_kind": "OWNER_LISTING",
    },
    "LISTING_STATUS_CHANGED": {
        "label": "Listing Status Changed",
        "message": "Your property listing “Emerald Greens Villa, Adyar” has been marked as published.",
        "target_kind": "OWNER_LISTING",
    },
    "SUBSCRIPTION_CONFIRMED": {
        "label": "Subscription Confirmed",
        "message": "Your RESTAMP Owner Growth Plan is now active on your account until 04 Jan 2027.",
        "target_kind": "ACCOUNT",
    },
    "PAYMENT_CONFIRMED": {
        "label": "Payment Confirmed",
        "message": "Your payment of INR 1,499 for RESTAMP Buyer Plus was confirmed and your plan benefits are now active.",
        "target_kind": "ACCOUNT",
    },
    "SUBSCRIPTION_EXPIRING": {
        "label": "Subscription Expiring Reminder",
        "message": "Your RESTAMP Buyer Plus plan expires on 07 Dec 2026. Renew in the app to keep uninterrupted access.",
        "target_kind": "ACCOUNT",
    },
    "SMTP_TEST": {
        "label": "SMTP Relay Test",
        "target_kind": "ACCOUNT",
    },
    "ENQUIRY_NEW": {
        "label": "Enquiry New",
        "message": "You have received a new property enquiry for “Emerald Greens Villa, Adyar”.",
        "target_kind": "OWNER_LEAD",
    },
    "ENQUIRY_MESSAGE": {
        "label": "Enquiry Message",
        "message": "A buyer has sent a new message about “Emerald Greens Villa, Adyar”.",
        "target_kind": "OWNER_LEAD",
    },
    "ENQUIRY_REPLY": {
        "label": "Enquiry Reply",
        "message": "The owner has replied to your enquiry about “Emerald Greens Villa, Adyar”.",
        "target_kind": "BUYER_ENQUIRY",
    },
    "LEAD_CONTACTED": {
        "label": "Lead Contacted",
        "message": "The owner has marked your enquiry about “Emerald Greens Villa, Adyar” as contacted.",
        "target_kind": "BUYER_ENQUIRY",
    },
    "LEAD_CLOSED": {
        "label": "Lead Closed",
        "message": "The owner has closed your enquiry about “Emerald Greens Villa, Adyar”.",
        "target_kind": "BUYER_ENQUIRY",
    },
    "LEAD_REMINDER": {
        "label": "Lead Reminder",
        "message": "A buyer is waiting for a reply on their enquiry about “Emerald Greens Villa, Adyar”.",
        "target_kind": "OWNER_LEAD",
    },
    "VISIT_REQUESTED": {
        "label": "Visit Requested",
        "message": "A buyer has requested a visit to “Emerald Greens Villa, Adyar” on 06 Dec 2026, 4:30 PM IST.",
        "target_kind": "OWNER_VISIT",
    },
    "VISIT_PROPOSED": {
        "label": "Visit Proposed",
        "message": "The owner has proposed a visit to “Emerald Greens Villa, Adyar” on 06 Dec 2026, 5:30 PM IST.",
        "target_kind": "BUYER_VISIT",
    },
    "VISIT_CONFIRMED": {
        "label": "Visit Confirmed",
        "message": "Your visit to “Emerald Greens Villa, Adyar” on 06 Dec 2026, 5:30 PM IST has been confirmed.",
        "target_kind": "BUYER_VISIT",
    },
    "VISIT_DECLINED": {
        "label": "Visit Declined",
        "message": "The visit to “Emerald Greens Villa, Adyar” on 06 Dec 2026, 5:30 PM IST was declined.",
        "target_kind": "BUYER_VISIT",
    },
    "VISIT_REJECTED": {
        "label": "Visit Rejected",
        "message": "The visit to “Emerald Greens Villa, Adyar” on 06 Dec 2026, 5:30 PM IST was not accepted.",
        "target_kind": "BUYER_VISIT",
    },
    "VISIT_CANCELLED": {
        "label": "Visit Cancelled",
        "message": "The visit to “Emerald Greens Villa, Adyar” on 06 Dec 2026, 5:30 PM IST was cancelled.",
        "target_kind": "BUYER_VISIT",
    },
    "VISIT_RESCHEDULED": {
        "label": "Visit Rescheduled",
        "message": "The visit to “Emerald Greens Villa, Adyar” has been rescheduled to 07 Dec 2026, 11:00 AM IST.",
        "target_kind": "BUYER_VISIT",
    },
    "VISIT_REMINDER": {
        "label": "Visit Reminder",
        "message": "Reminder: your visit to “Emerald Greens Villa, Adyar” is scheduled for 06 Dec 2026, 5:30 PM IST.",
        "target_kind": "BUYER_VISIT",
    },
}


def all_template_names() -> list[str]:
    """Ordered list of every template across both notification & transactional registries."""
    ordered: list[str] = []
    seen: set[str] = set()
    for name in list(email_templates.TEMPLATES.keys()) + list(email_templates.TRANSACTIONAL_TEMPLATES.keys()):
        if name not in seen:
            seen.add(name)
            ordered.append(name)
    return ordered


def sample_params_for(template_name: str) -> dict:
    """Return realistic dummy rendering kwargs and human label for any template."""
    entry = dict(_SAMPLE_DATA.get(template_name) or {})
    if not entry.get("label"):
        entry["label"] = template_name.replace("_", " ").title()
    spec = email_templates.template_spec(template_name)
    if spec is not None and spec.fixed_message is None and template_name not in ("VERIFY_EMAIL", "EMAIL_LOGIN_OTP"):
        entry.setdefault(
            "message",
            f"Automated verification message for RESTAMP template {template_name}.",
        )
        entry.setdefault(
            "target_kind",
            "ACCOUNT" if spec.category == "ACCOUNT" else "OWNER_LISTING",
        )
    return entry


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Render and send every RESTAMP email template to RESTAMP_SMTP_TEST_RECIPIENT.")
    parser.add_argument("--to", default=None, help="Must match RESTAMP_SMTP_TEST_RECIPIENT if supplied.")
    parser.add_argument("--dry-run", action="store_true", help="Render and validate every template without opening an SMTP connection.")
    parser.add_argument("--delay", type=float, default=0.15, help="Optional pause in seconds between SMTP sends (default 0.15s).")
    args = parser.parse_args(argv)

    templates = all_template_names()
    print("RESTAMP EMAIL TEMPLATE TEST\n")

    provider = None
    target_email = None
    if not args.dry_run:
        provider_name = (settings.EMAIL_PROVIDER or "").strip().lower()
        if provider_name != "smtp":
            print(f"FAIL: RESTAMP_EMAIL_PROVIDER is '{provider_name or 'disabled'}', not 'smtp'.")
            return 2

        configured_target = (getattr(settings, "SMTP_TEST_RECIPIENT", "") or "").strip()
        if not configured_target:
            print("FAIL: RESTAMP_SMTP_TEST_RECIPIENT is not configured.")
            return 2
        try:
            target_email = email_svc.normalize_email(configured_target)
        except ValueError:
            print("FAIL: RESTAMP_SMTP_TEST_RECIPIENT is not a valid email address.")
            return 2
        if args.to is not None:
            try:
                cli_target = email_svc.normalize_email(args.to)
            except ValueError:
                print("FAIL: --to is not a valid email address.")
                return 2
            if cli_target != target_email:
                print("FAIL: Test emails may only be sent to RESTAMP_SMTP_TEST_RECIPIENT.")
                return 2

        provider = email_providers.get_provider()
        if not getattr(provider, "enabled", False) or getattr(provider, "name", "") != "smtp":
            print("FAIL: SMTP provider configuration is incomplete or invalid.")
            return 2
        try:
            provider.check_connection()
        except EmailSendError as exc:
            print(f"FAIL: SMTP handshake/auth failed ({exc.kind}).")
            return 1

    run_tag = int(time.time())
    passed = 0
    failed = 0
    for idx, tpl in enumerate(templates):
        params = sample_params_for(tpl)
        label = params.pop("label")
        try:
            subject, text_body, html_body = email_templates.render(tpl, **params)
            if not subject.strip() or not text_body.strip() or "<html" not in html_body.lower():
                raise ValueError("Rendered output missing required subject, text, or HTML markup")
            if not args.dry_run:
                provider.send(
                    EmailMessage(
                        to=target_email,
                        subject=f"[Template Test] {subject}",
                        text=text_body,
                        html=html_body,
                    ),
                    f"restamp-tpl-test-{tpl.lower()}-{run_tag}-{idx}",
                )
                if args.delay > 0 and idx + 1 < len(templates):
                    time.sleep(args.delay)
            print(f"[PASS] {label} ({tpl})")
            passed += 1
        except EmailSendError as exc:
            print(f"[FAIL] {label} ({tpl}): smtp error '{exc.kind}'")
            failed += 1
        except Exception as exc:
            print(f"[FAIL] {label} ({tpl}): {type(exc).__name__}: {exc}")
            failed += 1

    total = len(templates)
    print(f"\nTotal: {total}")
    print(f"Passed: {passed}")
    print(f"Failed: {failed}")
    if not args.dry_run:
        print(f"Target: {email_svc.mask_email(target_email)} (accepted by SMTP relay)")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
