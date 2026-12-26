"""RESTAMP email templates (notification system Phase 3).

One shared layout (brand header, title, short message, optional button,
support footer) and one fixed entry per email type. Every email is rendered
server-side from:

- fixed subject / heading / button text defined here, and
- `message`: the in-app notification body for event emails (already rendered
  by services/notifications.py from fixed templates: a listing title and a
  formatted time at most), or fixed text for account/verification emails.

Privacy and safety:
- No phone numbers, names, enquiry/message text, admin notes, suspension or
  rejection reasons ever reach an email — the same rule as in-app
  notifications (the only user-derived text is the listing title inside the
  notification body).
- Every dynamic value is HTML-escaped; no user-provided HTML is ever
  inserted. Subjects are fixed strings (no header injection).
- Links are built ONLY from RESTAMP_APP_BASE_URL plus a fixed path chosen by
  the notification's fixed target kind. No link is built from request or
  user data; with no (or a non-https) base URL the email simply has no button.
"""
from __future__ import annotations

from dataclasses import dataclass
from html import escape
from urllib.parse import urlsplit

from ..config import is_production, settings

BRAND = "RESTAMP"


@dataclass(frozen=True)
class _Template:
    category: str          # outbox category
    subject: str
    heading: str
    button: str | None     # button label (needs a link target)
    fixed_message: str | None = None  # used when the email has no notification body


# Categories: ENQUIRY / VISIT / LISTING are optional (user preferences apply);
# VERIFICATION and ACCOUNT are mandatory account emails (no opt-out).
TEMPLATES: dict[str, _Template] = {
    "VERIFY_EMAIL": _Template("VERIFICATION", "Verify your email address for RESTAMP", "Verify your email address", None),
    "ENQUIRY_NEW": _Template("ENQUIRY", "New enquiry on your RESTAMP listing", "New enquiry received", "View enquiry"),
    "ENQUIRY_MESSAGE": _Template("ENQUIRY", "New message on an enquiry", "New message on an enquiry", "View enquiry"),
    "ENQUIRY_REPLY": _Template("ENQUIRY", "The owner replied to your enquiry", "The owner replied", "View enquiry"),
    "LEAD_CONTACTED": _Template("ENQUIRY", "Update on your RESTAMP enquiry", "Enquiry update", "View enquiry"),
    "LEAD_CLOSED": _Template("ENQUIRY", "Your RESTAMP enquiry was closed", "Enquiry closed", "View enquiry"),
    "VISIT_REQUESTED": _Template("VISIT", "A site visit was requested", "Visit requested", "View visit"),
    "VISIT_PROPOSED": _Template("VISIT", "A site visit time was proposed", "Visit proposed", "View visit"),
    "VISIT_CONFIRMED": _Template("VISIT", "Your site visit is confirmed", "Visit confirmed", "View visit"),
    "VISIT_DECLINED": _Template("VISIT", "A site visit was declined", "Visit declined", "View visit"),
    "VISIT_REJECTED": _Template("VISIT", "A site visit was not accepted", "Visit not accepted", "View visit"),
    "VISIT_CANCELLED": _Template("VISIT", "A site visit was cancelled", "Visit cancelled", "View visit"),
    "VISIT_RESCHEDULED": _Template("VISIT", "A site visit was rescheduled", "Visit rescheduled", "View visit"),
    # Smart reminders (Phase 4) — ordinary optional email for their category.
    "VISIT_REMINDER": _Template("VISIT", "Reminder: your site visit is coming up", "Visit reminder", "View visit"),
    "LEAD_REMINDER": _Template("ENQUIRY", "A lead is waiting for your reply", "Lead reminder", "View enquiry"),
    "LISTING_VERIFIED": _Template("LISTING", "Your RESTAMP listing is verified", "Listing verified", "View listing"),
    "LISTING_REJECTED": _Template("LISTING", "Your RESTAMP listing needs changes", "Listing rejected", "View listing"),
    "ACCOUNT_SUSPENDED": _Template(
        "ACCOUNT", "Your RESTAMP account has been suspended", "Account suspended", None,
        "Your RESTAMP account has been suspended, so you cannot sign in or use the app for now. "
        "If you believe this is a mistake, please contact support."),
    "ACCOUNT_REACTIVATED": _Template(
        "ACCOUNT", "Your RESTAMP account has been reactivated", "Account reactivated", "Open RESTAMP",
        "Your RESTAMP account has been reactivated. You can sign in and use the app again."),
}

OPTIONAL_CATEGORIES = ("ENQUIRY", "VISIT", "LISTING")
MANDATORY_CATEGORIES = ("VERIFICATION", "ACCOUNT")

# Notification target kind -> fixed web path (the website's own routes).
_TARGET_PATHS = {
    "OWNER_LEAD": "/owner/dashboard/leads",
    "OWNER_VISIT": "/owner/dashboard/visits",
    "OWNER_LISTING": "/owner/dashboard/properties",
    "BUYER_ENQUIRY": "/activity",
    "BUYER_VISIT": "/activity",
    "BUYER_PLANS": "/plans",
    "OWNER_PAYMENTS": "/owner/dashboard/payments",
    "ACCOUNT": "/profile",
}

# Email-only transactional templates (keep `TEMPLATES` strictly 1:1 with
# `notifications._TYPES` so in-app notification tests stay exact).
TRANSACTIONAL_TEMPLATES: dict[str, _Template] = {
    "EMAIL_LOGIN_OTP": _Template(
        "VERIFICATION",
        "Your RESTAMP sign-in code",
        "Sign in to RESTAMP",
        None,
    ),
    "EMAIL_CHANGE_OTP": _Template(
        "VERIFICATION",
        "Confirm your new email address for RESTAMP",
        "Confirm your new email address",
        None,
    ),
    "ACCOUNT_DELETION_OTP": _Template(
        "VERIFICATION",
        "Confirm permanent deletion of your RESTAMP account",
        "Confirm account deletion",
        None,
    ),
    "ACCOUNT_WELCOME": _Template(
        "ACCOUNT",
        "Welcome to RESTAMP",
        "Welcome to RESTAMP",
        "Open RESTAMP",
        "Your RESTAMP email address is verified and your account is ready. "
        "You can now receive important listing, enquiry, visit, and subscription updates here.",
    ),
    "LISTING_SUBMITTED": _Template(
        "LISTING",
        "Property submitted for review on RESTAMP",
        "Property submission received",
        "View listing",
    ),
    "LISTING_STATUS_CHANGED": _Template(
        "LISTING",
        "Update on your RESTAMP property listing",
        "Listing status updated",
        "View listing",
    ),
    "SUBSCRIPTION_CONFIRMED": _Template(
        "ACCOUNT",
        "Your RESTAMP subscription is active",
        "Subscription activated",
        "View plan",
    ),
    "PAYMENT_CONFIRMED": _Template(
        "ACCOUNT",
        "Payment confirmation from RESTAMP",
        "Payment confirmed",
        "View payments",
    ),
    "SUBSCRIPTION_EXPIRING": _Template(
        "ACCOUNT",
        "Your RESTAMP subscription expires soon",
        "Subscription expiry reminder",
        "Renew plan",
    ),
    "SMTP_TEST": _Template(
        "ACCOUNT",
        "RESTAMP SMTP Delivery Test",
        "SMTP delivery test succeeded",
        None,
        "This automated test message confirms that RESTAMP's SMTP transport "
        "connected, authenticated, and handed this message to the mail relay.",
    ),
    "INVOICE_DELIVERY": _Template(
        "ACCOUNT",
        "Your RESTAMP Payment Invoice",
        "Your payment invoice",
        "View payments",
    ),
    "ADMIN_BROADCAST": _Template(
        "ACCOUNT",
        "RESTAMP Update",
        "RESTAMP Update",
        None,
    ),
}


def template_spec(template: str) -> _Template | None:
    return TEMPLATES.get(template) or TRANSACTIONAL_TEMPLATES.get(template)


def _base_url() -> str | None:
    base = (settings.APP_BASE_URL or "").strip().rstrip("/")
    if not base:
        return None
    try:
        parts = urlsplit(base)
    except ValueError:
        return None
    if not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
        return None
    if parts.scheme == "https":
        return base
    # Plain http only for a local development site, never in production.
    if parts.scheme == "http" and not is_production() and parts.hostname in ("localhost", "127.0.0.1"):
        return base
    return None


def link_for(target_kind: str | None) -> str | None:
    """Fixed link for a fixed target kind, or None (no base URL / unknown kind)."""
    base = _base_url()
    path = _TARGET_PATHS.get(target_kind or "")
    return f"{base}{path}" if base and path else None


def _support_line() -> str:
    return (settings.EMAIL_SUPPORT or "").strip()[:120]


def _html(heading: str, paragraphs: list[str], code: str | None, button: str | None, link: str | None) -> str:
    support = _support_line()
    preheader = escape((paragraphs[0] if paragraphs else heading)[:140])
    body = "".join(
        f'<p style="margin:0 0 14px;font-size:15px;line-height:24px;color:#334155;">{escape(p)}</p>' for p in paragraphs
    )
    code_block = (
        '<div style="margin:12px 0 20px;padding:16px 20px;background:#F8FAFC;border:1px solid #E2E8F0;'
        'border-radius:12px;text-align:center;">'
        f'<span style="font-size:30px;letter-spacing:8px;font-weight:700;color:#0F172A;font-family:monospace;">{escape(code)}</span>'
        '</div>'
        if code else ""
    )
    button_block = (
        f'<p style="margin:18px 0 6px;"><a href="{escape(link, quote=True)}" '
        f'style="display:inline-block;background:#2563EB;color:#FFFFFF;text-decoration:none;'
        f'font-size:14px;font-weight:600;padding:12px 24px;border-radius:999px;">{escape(button)}</a></p>'
        if button and link else ""
    )
    support_block = (
        f'<p style="margin:0 0 6px;">Need help? Contact {escape(support)}.</p>' if support else ""
    )
    font_stack = "-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,Helvetica,sans-serif"
    return (
        '<!doctype html><html lang="en"><head>'
        '<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1.0">'
        '</head><body style="margin:0;padding:0;background:#F1F5F9;">'
        f'<div style="display:none;max-height:0;overflow:hidden;opacity:0;color:transparent;">{preheader}</div>'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#F1F5F9;padding:24px 12px;">'
        '<tr><td align="center">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        'style="max-width:560px;background:#FFFFFF;border:1px solid #E2E8F0;border-radius:16px;overflow:hidden;">'
        f'<tr><td style="padding:20px 28px;background:#0E2773;font-family:{font_stack};">'
        f'<span style="font-size:20px;font-weight:800;letter-spacing:4px;color:#FFFFFF;">{BRAND}</span>'
        '<span style="display:block;margin-top:4px;font-size:12px;color:#BFDBFE;">Verified Real Estate Marketplace</span>'
        '</td></tr>'
        f'<tr><td style="padding:26px 28px 24px;font-family:{font_stack};">'
        f'<h1 style="margin:0 0 14px;font-size:21px;line-height:28px;font-weight:700;color:#0F172A;">{escape(heading)}</h1>'
        f'{body}{code_block}{button_block}'
        '</td></tr>'
        f'<tr><td style="padding:18px 28px 22px;background:#F8FAFC;border-top:1px solid #E2E8F0;font-family:{font_stack};'
        'font-size:12px;line-height:18px;color:#64748B;">'
        f'{support_block}'
        f'<p style="margin:0;">This is a transactional service email from {BRAND} regarding your account or activity.</p>'
        '</td></tr></table></td></tr></table></body></html>'
    )


def _text(heading: str, paragraphs: list[str], code: str | None, button: str | None, link: str | None) -> str:
    lines = [BRAND, "", heading, ""]
    lines += paragraphs
    if code:
        lines += ["", code]
    if button and link:
        lines += ["", f"{button}: {link}"]
    support = _support_line()
    lines += ["", "--"]
    if support:
        lines.append(f"Need help? Contact {support}.")
    lines.append(f"This is a transactional service email from {BRAND} regarding your account or activity.")
    return "\n".join(lines)


def render(template: str, *, message: str | None = None, target_kind: str | None = None,
           code: str | None = None, code_minutes: int | None = None,
           requested_at_ist: str | None = None) -> tuple[str, str, str]:
    """(subject, text, html) for one email. Raises KeyError for an unknown template."""
    spec = template_spec(template)
    if spec is None:
        raise KeyError(template)
    if template in ("VERIFY_EMAIL", "EMAIL_LOGIN_OTP", "EMAIL_CHANGE_OTP", "ACCOUNT_DELETION_OTP"):
        if not code:
            raise ValueError("verification email needs a code")
        if template == "EMAIL_LOGIN_OTP":
            timing_line = (
                f"Requested at {requested_at_ist}. "
                if requested_at_ist
                else ""
            )
            paragraphs = [
                f"Enter this 6-digit code in {BRAND} to sign in to your account.",
                f"{timing_line}If you requested another code afterward, use the latest email. "
                "Previous codes are no longer valid.",
                f"The code expires in {int(code_minutes or 10)} minutes and can only be used once. "
                "If you did not request a sign-in code, you can safely ignore this email.",
            ]
        elif template == "EMAIL_CHANGE_OTP":
            paragraphs = [
                f"Enter this 6-digit verification code in {BRAND} to confirm changing your account email address.",
                f"The code expires in {int(code_minutes or 10)} minutes and can only be used once. "
                "If you did not request an email change, your current email remains unchanged and you can safely ignore this email.",
            ]
        elif template == "ACCOUNT_DELETION_OTP":
            paragraphs = [
                f"Enter this 6-digit verification code to permanently delete your {BRAND} account and erase your personal information. This action cannot be undone.",
                f"The code expires in {int(code_minutes or 10)} minutes and can only be used once. "
                "If you did not request account deletion, ignore this email — your account will remain active.",
            ]
        else:
            paragraphs = [
                f"Enter this code in {BRAND} to confirm that this email address is yours.",
                f"The code expires in {int(code_minutes or 15)} minutes and can be used once. "
                "If you did not ask for it, you can ignore this email — nothing will change.",
            ]
        link = None
    else:
        text = (spec.fixed_message or message or "").strip()
        if not text:
            raise ValueError("email has no message")
        paragraphs = [text[:600]]
        if template == "INVOICE_DELIVERY" and target_kind in ("BUYER_PLANS", "OWNER_PAYMENTS", "ACCOUNT"):
            link = link_for(target_kind)
        else:
            link = link_for("ACCOUNT" if spec.category == "ACCOUNT" else target_kind)
    return (
        spec.subject,
        _text(spec.heading, paragraphs, code, spec.button, link),
        _html(spec.heading, paragraphs, code, spec.button, link),
    )


def render_admin_broadcast(title: str, message: str, link: str | None = None) -> tuple[str, str, str]:
    clean_title = " ".join(str(title or "RESTAMP Update").replace("\r", " ").replace("\n", " ").split())[:160] or "RESTAMP Update"
    clean_msg = str(message or "").strip()[:1000] or clean_title
    safe_link = None
    if link:
        raw_link = str(link).strip()
        if raw_link.startswith("/") and not raw_link.startswith("//"):
            base = _base_url()
            safe_link = f"{base}{raw_link}" if base else None
        elif raw_link.startswith("https://") and _base_url():
            if urlsplit(raw_link).hostname == urlsplit(_base_url() or "").hostname:
                safe_link = raw_link
    button = "Open RESTAMP" if safe_link else None
    paragraphs = [p.strip() for p in clean_msg.splitlines() if p.strip()] or [clean_msg]
    return (
        clean_title,
        _text(clean_title, paragraphs, None, button, safe_link),
        _html(clean_title, paragraphs, None, button, safe_link),
    )
