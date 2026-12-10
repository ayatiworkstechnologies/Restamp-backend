"""CCAvenue payment gateway service (Phase 1 crypto/config + Phase 2 S2S flow).

Verified cryptographic specification from the supplied official kit
(``python/NON_SEAMLESS_KIT/ccavutil.py`` and ``python/IFRAME_KIT/ccavutil.py``):
- Cipher: AES-128-CBC (16-byte key, 16-byte block size)
- Key derivation: ``hashlib.md5(working_key.encode("utf-8")).digest()``
- Fixed IV: ``bytes(range(16))`` (``0x00`` through ``0x0f``)
- Padding: PKCS#7 (128-bit / 16-byte block) applied to UTF-8 encoded bytes
- Ciphertext encoding: lowercase hexadecimal string

Phase 2 server-authoritative flow:
1. ``create_checkout`` validates the plan/selection server-side, stores
   ``checkout_metadata`` and an ``INITIATED`` ``Payment`` row, generates a
   unique <=30-char ``order_id``, and returns encrypted ``enc_request`` + public
   ``access_code`` + ``transaction_url`` (never the Working Key).
2. ``verify`` (browser callback) decrypts ``encResp`` ONLY to extract
   ``order_id`` and verify ownership, then **always** performs mandatory
   server-to-server ``orderStatusTracker`` verification via ``DoWebTrans``
   before marking ``SUCCESS`` and activating entitlements.
3. ``handle_webhook`` (Dynamic Event Notifications) decrypts ``encResp`` /
   ``enc_response`` ONLY as a trigger, deduplicates via ``PaymentWebhookEvent``,
   and **always** confirms via ``orderStatusTracker`` S2S before activating.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from enum import Enum
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx
import jwt
from cryptography.hazmat.primitives import padding as sym_padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from fastapi import HTTPException, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..config import demo_payment_enabled, is_development, settings
from ..models import Payment, PaymentWebhookEvent, Plan
from . import agent_plans as agent_plan_svc
from . import agent_pricing as agent_pricing_svc
from . import buyer_plans as buyer_plan_svc
from . import capabilities
from . import contact_credits as credit_svc
from . import payments as payments_svc
from . import subscriptions as sub_svc

log = logging.getLogger("restamp.payments.cca_avenue")

PROVIDER = "CCAVENUE"
AES_BLOCK_SIZE = 16
AES_BLOCK_BITS = AES_BLOCK_SIZE * 8
_FIXED_IV = bytes(range(AES_BLOCK_SIZE))
_HEX_RE = re.compile(r"[0-9a-fA-F]+")

SANDBOX_TRANSACTION_URL = (
    "https://test.ccavenue.com/transaction/transaction.do?command=initiateTransaction"
)
PRODUCTION_TRANSACTION_URL = (
    "https://secure.ccavenue.com/transaction/transaction.do?command=initiateTransaction"
)
SANDBOX_STATUS_API_URL = "https://apitest.ccavenue.com/apis/servlet/DoWebTrans"
PRODUCTION_STATUS_API_URL = "https://api.ccavenue.com/apis/servlet/DoWebTrans"

_NOT_CONFIGURED = "Online payments are not configured yet. Please try again later."
_POSTER_ROLE = {"agent": "BROKER", "owner": "OWNER"}
_SUCCESS_STATUSES = {"Success"}
_FAILURE_STATUSES = {"Aborted", "Cancelled", "Failure", "Unsuccessful"}
_PENDING_STATUSES = {"Pending", "Awaited", "Initiated"}


class CCAvenueError(ValueError):
    """Base error for CCAvenue configuration and cryptographic failures."""


class CCAvenueConfigError(CCAvenueError):
    """Raised when CCAvenue configuration or Working Key is missing/invalid."""


class CCAvenueCryptoError(CCAvenueError):
    """Raised when CCAvenue encryption or decryption fails safely."""


class CCAvenueConfigStatus(str, Enum):
    DISABLED = "disabled"
    MISSING_CREDENTIALS = "missing_credentials"
    CONFIGURED = "configured"


@dataclass(frozen=True)
class CCAvenueAvailability:
    """Non-sensitive summary of CCAvenue configuration state.

    Contains only status flags and missing environment variable names — never
    credential values, prefixes, or lengths.
    """

    status: CCAvenueConfigStatus
    enabled: bool
    configured: bool
    sandbox: bool
    missing_fields: tuple[str, ...] = ()


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def _clean_setting(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def availability() -> CCAvenueAvailability:
    """Return CCAvenue's internal configuration state without exposing secrets."""
    enabled = bool(settings.CCAVENUE_ENABLED)
    sandbox = bool(settings.CCAVENUE_SANDBOX)
    if not enabled:
        return CCAvenueAvailability(
            status=CCAvenueConfigStatus.DISABLED,
            enabled=False,
            configured=False,
            sandbox=sandbox,
            missing_fields=(),
        )

    missing: list[str] = []
    if not _clean_setting(settings.CCAVENUE_MERCHANT_ID):
        missing.append("CCAVENUE_MERCHANT_ID")
    if not _clean_setting(settings.CCAVENUE_ACCESS_CODE):
        missing.append("CCAVENUE_ACCESS_CODE")
    if not _clean_setting(settings.CCAVENUE_WORKING_KEY):
        missing.append("CCAVENUE_WORKING_KEY")
    if not _clean_setting(settings.CCAVENUE_STATUS_API_ACCESS_CODE):
        missing.append("CCAVENUE_STATUS_API_ACCESS_CODE")
    if not _clean_setting(settings.CCAVENUE_STATUS_API_WORKING_KEY):
        missing.append("CCAVENUE_STATUS_API_WORKING_KEY")

    if missing:
        return CCAvenueAvailability(
            status=CCAvenueConfigStatus.MISSING_CREDENTIALS,
            enabled=True,
            configured=False,
            sandbox=sandbox,
            missing_fields=tuple(missing),
        )

    return CCAvenueAvailability(
        status=CCAvenueConfigStatus.CONFIGURED,
        enabled=True,
        configured=True,
        sandbox=sandbox,
        missing_fields=(),
    )


def configured() -> bool:
    """True only when CCAvenue is enabled and all required credentials are set."""
    return availability().configured


def require_configured() -> CCAvenueAvailability:
    """Ensure CCAvenue is enabled and fully configured without exposing secrets."""
    state = availability()
    if state.status == CCAvenueConfigStatus.DISABLED:
        raise CCAvenueConfigError("CCAvenue is disabled.")
    if state.status == CCAvenueConfigStatus.MISSING_CREDENTIALS:
        raise CCAvenueConfigError(
            "CCAvenue is enabled but missing required credentials: "
            + ", ".join(state.missing_fields)
            + "."
        )
    return state


def _resolve_working_key(working_key: str | None) -> str:
    if working_key is None:
        resolved = _clean_setting(settings.CCAVENUE_WORKING_KEY)
        if not resolved:
            raise CCAvenueConfigError("CCAvenue working key is not configured.")
        return resolved
    if not isinstance(working_key, str) or not working_key.strip():
        raise CCAvenueConfigError("CCAvenue working key must be a non-empty string.")
    return working_key


def _derive_aes_key(working_key: str) -> bytes:
    """Derive the 16-byte AES-128 key via MD5(working_key), matching ccavutil.py."""
    return hashlib.md5(working_key.encode("utf-8")).digest()


def encrypt(plain_text: str, working_key: str | None = None) -> str:
    """Encrypt plaintext using CCAvenue's AES-128-CBC / MD5 / PKCS#7 / hex scheme."""
    if not isinstance(plain_text, str):
        raise CCAvenueCryptoError("Plaintext must be a string.")
    key = _derive_aes_key(_resolve_working_key(working_key))
    plain_bytes = plain_text.encode("utf-8")

    padder = sym_padding.PKCS7(AES_BLOCK_BITS).padder()
    padded = padder.update(plain_bytes) + padder.finalize()

    cipher = Cipher(algorithms.AES(key), modes.CBC(_FIXED_IV))
    encryptor = cipher.encryptor()
    ciphertext = encryptor.update(padded) + encryptor.finalize()
    return ciphertext.hex()


def decrypt(cipher_text: str, working_key: str | None = None) -> str:
    """Decrypt a CCAvenue hexadecimal ciphertext and validate PKCS#7 padding."""
    if not isinstance(cipher_text, str):
        raise CCAvenueCryptoError("CCAvenue ciphertext must be a string.")
    cleaned = cipher_text.strip()
    if not cleaned:
        raise CCAvenueCryptoError("CCAvenue ciphertext must not be empty.")
    if len(cleaned) % 2 != 0:
        raise CCAvenueCryptoError(
            "CCAvenue ciphertext must have an even number of hexadecimal characters."
        )
    if not _HEX_RE.fullmatch(cleaned):
        raise CCAvenueCryptoError("CCAvenue ciphertext contains non-hexadecimal characters.")

    encrypted_bytes = bytes.fromhex(cleaned)
    if len(encrypted_bytes) == 0 or len(encrypted_bytes) % AES_BLOCK_SIZE != 0:
        raise CCAvenueCryptoError(
            "CCAvenue ciphertext length must be a positive multiple of 16 bytes."
        )

    key = _derive_aes_key(_resolve_working_key(working_key))
    cipher = Cipher(algorithms.AES(key), modes.CBC(_FIXED_IV))
    decryptor = cipher.decryptor()
    padded_plain = decryptor.update(encrypted_bytes) + decryptor.finalize()

    unpadder = sym_padding.PKCS7(AES_BLOCK_BITS).unpadder()
    try:
        plain_bytes = unpadder.update(padded_plain) + unpadder.finalize()
    except ValueError:
        raise CCAvenueCryptoError(
            "CCAvenue decryption failed: invalid padding or working key."
        ) from None

    try:
        return plain_bytes.decode("utf-8")
    except UnicodeDecodeError:
        raise CCAvenueCryptoError(
            "CCAvenue decryption failed: decrypted payload is not valid UTF-8."
        ) from None


# ---------------------------------------------------------------------------
# Phase 2: Endpoints, checkout, S2S status verification, and DEN webhooks
# ---------------------------------------------------------------------------


def transaction_url() -> str:
    override = _clean_setting(settings.CCAVENUE_TRANSACTION_URL)
    if override:
        return override
    return SANDBOX_TRANSACTION_URL if settings.CCAVENUE_SANDBOX else PRODUCTION_TRANSACTION_URL


def status_api_url() -> str:
    override = _clean_setting(settings.CCAVENUE_STATUS_API_URL)
    if override:
        return override
    return SANDBOX_STATUS_API_URL if settings.CCAVENUE_SANDBOX else PRODUCTION_STATUS_API_URL


def _require_gateway_ready(*, require_urls: bool = False) -> None:
    if demo_payment_enabled() or not configured():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_NOT_CONFIGURED,
        )
    if require_urls:
        redirect_url = _clean_setting(settings.CCAVENUE_REDIRECT_URL)
        cancel_url = _clean_setting(settings.CCAVENUE_CANCEL_URL)
        if not redirect_url or not cancel_url:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=_NOT_CONFIGURED,
            )


def _client() -> httpx.AsyncClient:
    """HTTP client for CCAvenue S2S DoWebTrans calls (patched in tests)."""
    return httpx.AsyncClient(timeout=settings.CCAVENUE_TIMEOUT_SECONDS)


def _generate_order_id(payment_id: int) -> str:
    """Generate a unique <=30-character CCAvenue order_id."""
    prefix = f"RS{payment_id}_"
    suffix_len = max(6, 30 - len(prefix))
    return f"{prefix}{uuid.uuid4().hex[:suffix_len]}"[:30]


def _format_amount_rupees(amount_paise: int) -> str:
    rupees = (Decimal(amount_paise) / Decimal(100)).quantize(Decimal("0.01"))
    return str(rupees)


def _parse_amount_paise(raw_amount: object) -> int | None:
    if raw_amount is None:
        return None
    text = str(raw_amount).strip()
    if not text:
        return None
    try:
        paise_dec = Decimal(text) * Decimal(100)
    except InvalidOperation:
        return None
    if paise_dec < 0 or paise_dec != int(paise_dec):
        return None
    return int(paise_dec)


def _parse_kv_payload(decrypted: str) -> dict[str, str]:
    return dict(parse_qsl(decrypted, keep_blank_values=True))


def _allowlisted_return_entries() -> list[str]:
    return [p.strip() for p in (settings.CCAVENUE_RETURN_ALLOWLIST or "").split(",") if p.strip()]


def validate_return_url(raw_url: str | None) -> str:
    """Validate a CCAvenue return URL against CCAVENUE_RETURN_ALLOWLIST (no open redirects)."""
    url = (raw_url or "").strip()
    if not url or any(ord(ch) <= 0x20 for ch in url) or "\\" in url or "*" in url:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Invalid return_url")
    try:
        parts = urlsplit(url)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Invalid return_url")
    if parts.fragment or parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Invalid return_url")

    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").lower()
    allowlist = _allowlisted_return_entries()
    if not allowlist:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Invalid return_url")

    for entry in allowlist:
        if entry == url:
            return url
        ep = urlsplit(entry)
        e_scheme = (ep.scheme or "").lower()
        e_host = (ep.hostname or "").lower()
        if e_scheme in ("http", "https") and not ep.path and not ep.query:
            if scheme == e_scheme and parts.netloc.lower() == ep.netloc.lower():
                if scheme == "https" or (is_development() and host in ("localhost", "127.0.0.1")):
                    return url
        elif e_scheme == "restamp" and scheme == "restamp":
            if parts.netloc.lower() == e_host and parts.path.startswith(ep.path):
                return url

    raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Invalid return_url")


def create_return_ref(payment_id: int, user_id: int, order_id: str, *, ttl_seconds: int = 900) -> str:
    """Mint a short-lived, secret-free opaque reference for browser/app return redirects."""
    now_dt = datetime.now(timezone.utc)
    payload = {
        "typ": "ccav_return",
        "pid": int(payment_id),
        "uid": int(user_id),
        "oid": str(order_id),
        "iat": int(now_dt.timestamp()),
        "exp": int((now_dt + timedelta(seconds=ttl_seconds)).timestamp()),
    }
    return jwt.encode(payload, settings.JWT_SECRET, algorithm=settings.JWT_ALGORITHM)


def decode_return_ref(ref: str, expected_user_id: int) -> tuple[int, str]:
    """Validate a short-lived return reference against the authenticated caller."""
    try:
        data = jwt.decode(ref, settings.JWT_SECRET, algorithms=[settings.JWT_ALGORITHM])
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid payment reference")
    if data.get("typ") != "ccav_return" or int(data.get("uid", -1)) != int(expected_user_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    return int(data["pid"]), str(data["oid"])


def _append_ref_to_return_url(base_url: str, ref: str) -> str:
    parts = urlsplit(base_url)
    query_items = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "ref"]
    query_items.append(("ref", ref))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query_items), ""))


async def create_checkout(
    db: Session,
    user_id: int,
    kind: str,
    code: str,
    localities: list[str] | None = None,
    group_ids: list[int] | None = None,
    duration_days: int | None = None,
    area_ids: list[int] | None = None,
    return_url: str | None = None,
) -> dict:
    """Create an INITIATED CCAvenue payment row and encrypted checkout payload."""
    _require_gateway_ready(require_urls=True)
    validated_return_url: str | None = None
    candidate_return = (return_url or "").strip() or _clean_setting(settings.CCAVENUE_DEFAULT_RETURN_URL)
    if candidate_return:
        validated_return_url = validate_return_url(candidate_return)
    plan, plan_row, kind = payments_svc._plan_and_kind(
        db, kind, code, duration_days=duration_days
    )
    if kind == "owner":
        sub_svc.ensure_owner_plan_purchase_allowed(db, user_id)
    if kind in _POSTER_ROLE:
        capabilities.ensure_compatible(db, user_id, _POSTER_ROLE[kind])

    metadata: dict[str, str] = {
        "kind": kind,
        "plan_code": plan.code,
        "user_id": str(user_id),
    }
    if validated_return_url:
        metadata["return_url"] = validated_return_url
    charge_amount_paise = int(plan.price_paise)
    result_extra: dict = {}
    plan_extra: dict = {"locality_limit": plan.locality_limit} if kind == "agent" else {}

    if kind == "agent" and area_ids:
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail="Area-based dealer purchases are deprecated. Please select PIN-code groups (group_ids).",
        )
    if kind == "agent" and plan.code in agent_plan_svc.PIN_PLAN_CODES:
        groups = agent_plan_svc._resolve_pin_groups_strict(db, group_ids)
        agent_plan_svc.ensure_pin_groups_purchasable(db, user_id, groups)
        pin_count = len(groups)
        unit_price_paise, charge_amount_paise = agent_pricing_svc.calculate_total(
            db, plan.duration_days, pin_count
        )
        metadata["group_ids"] = ",".join(str(int(g.id)) for g in groups)
        metadata["duration_days"] = str(plan.duration_days)
        metadata["pin_count"] = str(pin_count)
        metadata["unit_price_paise"] = str(unit_price_paise)
        metadata["total_price_paise"] = str(charge_amount_paise)
        result_extra = {"unmatched_localities": [], "unavailable_localities": []}
        plan_extra = {
            "locality_limit": pin_count,
            "pin_count": pin_count,
            "unit_price_paise": unit_price_paise,
        }
    elif kind == "agent":
        _postcode_ids, canonical, unmatched, unavailable = agent_plan_svc._resolve_choice(
            db,
            plan,
            list(localities or []),
            list(group_ids or []),
            user_id=user_id,
            materialize=False,
        )
        if group_ids:
            metadata["group_ids"] = ",".join(str(int(i)) for i in group_ids)
        else:
            metadata["localities"] = "|".join(canonical)
        result_extra = {
            "unmatched_localities": unmatched,
            "unavailable_localities": unavailable,
        }

    idempotency_key = uuid.uuid4().hex
    payment = Payment(
        user_id=user_id,
        provider=PROVIDER,
        amount_paise=charge_amount_paise,
        currency="INR",
        status="INITIATED",
        plan_id=plan_row.id,
        idempotency_key=idempotency_key,
        checkout_metadata=metadata,
    )
    db.add(payment)
    db.flush()

    order_id = _generate_order_id(payment.id)
    payment.provider_order_id = order_id
    db.flush()

    merchant_params = {
        "merchant_id": _clean_setting(settings.CCAVENUE_MERCHANT_ID),
        "order_id": order_id,
        "currency": "INR",
        "amount": _format_amount_rupees(charge_amount_paise),
        "redirect_url": _clean_setting(settings.CCAVENUE_REDIRECT_URL),
        "cancel_url": _clean_setting(settings.CCAVENUE_CANCEL_URL),
        "language": "EN",
    }
    enc_request = encrypt(urlencode(merchant_params))

    return {
        "payment_id": payment.id,
        "provider": "cca_avenue",
        "transaction_url": transaction_url(),
        "access_code": _clean_setting(settings.CCAVENUE_ACCESS_CODE),
        "enc_request": enc_request,
        "order_id": order_id,
        "amount_paise": charge_amount_paise,
        "currency": "INR",
        "plan": {
            "kind": kind,
            "code": plan.code,
            "name": plan.name,
            "price_paise": charge_amount_paise,
            "duration_days": plan.duration_days or 0,
            **plan_extra,
        },
        **result_extra,
    }


def _parse_dowebtrans_envelope(raw_text: str) -> dict[str, str]:
    stripped = (raw_text or "").strip()
    if not stripped:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="The payment gateway returned an empty verification response.",
        )
    if stripped.startswith("{"):
        try:
            data = json.loads(stripped)
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="The payment gateway returned an invalid verification response.",
            )
        if not isinstance(data, dict):
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="The payment gateway returned an invalid verification response.",
            )
        return {str(k): "" if v is None else str(v) for k, v in data.items()}
    return dict(parse_qsl(stripped, keep_blank_values=True))


def _status_api_credentials() -> tuple[str, str]:
    """Return the (access_code, working_key) pair for the DoWebTrans Status API.

    CCAvenue binds each credential pair to one registered origin. The website
    pair (``CCAVENUE_ACCESS_CODE`` / ``CCAVENUE_WORKING_KEY``) is only valid for
    browser checkout and the browser callback; the S2S API rejects it from the
    server IP (error 51407 "Access_code: Invalid Parameter"). There is NO
    fallback to the website pair: a missing Status API pair fails closed with a
    config error naming only the setting, never a value.
    """
    access_code = _clean_setting(settings.CCAVENUE_STATUS_API_ACCESS_CODE)
    working_key = _clean_setting(settings.CCAVENUE_STATUS_API_WORKING_KEY)
    missing = [
        name
        for name, value in (
            ("CCAVENUE_STATUS_API_ACCESS_CODE", access_code),
            ("CCAVENUE_STATUS_API_WORKING_KEY", working_key),
        )
        if not value
    ]
    if missing:
        raise CCAvenueConfigError(
            "CCAvenue Status API credentials are not configured: " + ", ".join(missing) + "."
        )
    return access_code, working_key


async def fetch_order_status(order_id: str, reference_no: str = "") -> dict:
    """Mandatory S2S verification via CCAvenue orderStatusTracker (DoWebTrans).

    Uses the server-IP Status API credential pair for the access code, the
    request encryption and the ``enc_response`` decryption (CCAvenue encrypts
    the response with the same working key as the request).
    """
    try:
        status_access_code, status_working_key = _status_api_credentials()
    except CCAvenueConfigError as exc:
        log.error("CCAvenue order status check refused: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_NOT_CONFIGURED,
        )
    inner_json = json.dumps(
        {"order_no": order_id, "reference_no": reference_no},
        separators=(",", ":"),
    )
    form_payload = {
        "enc_request": encrypt(inner_json, status_working_key),
        "access_code": status_access_code,
        "command": "orderStatusTracker",
        "request_type": "JSON",
        "response_type": "JSON",
        "version": _clean_setting(settings.CCAVENUE_API_VERSION) or "1.2",
    }

    async with _client() as client:
        try:
            resp = await client.post(status_api_url(), data=form_payload)
        except httpx.HTTPError:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="The payment gateway is unreachable. Please try again.",
            )

    if resp.status_code != 200:
        log.warning("CCAvenue status API HTTP %s", resp.status_code)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="The payment could not be confirmed. Please try again.",
        )

    envelope = _parse_dowebtrans_envelope(resp.text)
    if str(envelope.get("status", "")).strip() != "0":
        err_code = str(envelope.get("error_code", "")).strip()
        log.warning("CCAvenue status API returned non-zero status (error_code=%s)", err_code or "unknown")
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="The payment could not be confirmed. Please try again.",
        )

    enc_response = str(envelope.get("enc_response") or "").strip()
    if not enc_response:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="The payment gateway returned an unexpected verification response.",
        )

    try:
        decrypted = decrypt(enc_response, status_working_key)
        payload = json.loads(decrypted)
    except (CCAvenueError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="The payment gateway returned an unreadable verification response.",
        )

    if isinstance(payload, dict) and isinstance(payload.get("Order_Status_Result"), dict):
        payload = payload["Order_Status_Result"]
    if not isinstance(payload, dict):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="The payment gateway returned an unexpected verification payload.",
        )

    returned_order_no = str(payload.get("order_no") or payload.get("order_id") or "").strip()
    if returned_order_no != order_id:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This payment's order does not match its record. Contact support.",
        )
    return payload


def _extract_s2s_fields(s2s: dict) -> tuple[str, str, int | None, str]:
    order_status = str(s2s.get("order_status") or "").strip()
    tracking_id = str(s2s.get("reference_no") or s2s.get("tracking_id") or "").strip()
    amount_paise = _parse_amount_paise(s2s.get("order_amt") or s2s.get("amount"))
    currency = str(
        s2s.get("order_currncy")
        or s2s.get("order_currency")
        or s2s.get("currency")
        or ""
    ).strip().upper()
    return order_status, tracking_id, amount_paise, currency


def _validate_success_fields(row: Payment, s2s: dict) -> tuple[str, int, str]:
    order_status, tracking_id, amount_paise, currency = _extract_s2s_fields(s2s)
    if not tracking_id:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Payment verification is missing a gateway transaction reference.",
        )
    if currency != (row.currency or "INR").upper():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Payment currency does not match the order. Contact support.",
        )
    if amount_paise is None or amount_paise != int(row.amount_paise):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Payment amount does not match the order. Contact support.",
        )
    return tracking_id, amount_paise, order_status


def _confirm_and_activate(
    db: Session,
    payment: Payment,
    provider_payment_id: str,
    notes: dict,
) -> dict:
    """Lock the payment row FOR UPDATE, mark SUCCESS, and activate its plan idempotently."""
    locked = db.query(Payment).filter(Payment.id == payment.id).with_for_update().first()
    if locked is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")

    if locked.status in ("INITIATED", "FAILED"):
        duplicate = (
            db.query(Payment.id)
            .filter(
                Payment.provider == PROVIDER,
                Payment.provider_payment_id == provider_payment_id,
                Payment.id != locked.id,
            )
            .first()
        )
        if duplicate is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This payment is already recorded on another order.",
            )
        locked.status = "SUCCESS"
        locked.provider_payment_id = provider_payment_id
        locked.paid_at = _now()
        db.flush()

    plan_row = db.get(Plan, locked.plan_id) if locked.plan_id else None
    if plan_row is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This payment is not linked to a purchasable plan.",
        )
    if plan_row.role == "OWNER":
        plan_obj, kind = plan_row, "owner"
    elif plan_row.role == "BUYER":
        plan_obj, kind = buyer_plan_svc._from_row(plan_row), "buyer"
    elif plan_row.code == credit_svc.PACK_CODE and plan_row.role is None:
        plan_obj, kind = plan_row, "credits"
    elif plan_row.role == "BROKER":
        plan_obj, kind = agent_plan_svc._from_row(plan_row), "agent"
    else:
        plan_obj, kind = payments_svc._plan_by_code(db, plan_row.code)

    def _review_result() -> dict:
        from . import invoices as invoices_svc

        invoices_svc.ensure_invoice_for_payment(db, locked)
        return {
            "payment_id": locked.id,
            "status": locked.status,
            "activated": False,
            "manual_review": True,
            "review_reason": locked.activation_review_reason,
            "transaction_id": locked.provider_payment_id,
            "amount_paise": locked.amount_paise,
        }

    if locked.activation_review_status == "PENDING":
        return _review_result()

    target = _POSTER_ROLE.get(kind)
    if target is not None:
        capabilities.try_claim(db, locked.user_id, target)

    if kind == "buyer":
        result = buyer_plan_svc.activate_for_payment(db, locked, plan_obj)
    elif kind == "owner":
        result = sub_svc.activate_for_payment(db, locked, plan_obj)
    elif kind == "credits":
        result = credit_svc.grant_for_payment(db, locked)
    else:
        localities = [n for n in str(notes.get("localities", "")).split("|") if n]
        group_ids = [
            int(i) for i in str(notes.get("group_ids", "")).split(",") if i.strip().isdigit()
        ]
        result = agent_plan_svc.activate_for_payment(
            db, locked, plan_obj, localities, group_ids, order_notes=notes
        )

    from . import invoices as invoices_svc

    invoices_svc.ensure_invoice_for_payment(db, locked)
    result["payment_id"] = locked.id
    result["status"] = locked.status
    if result.get("activated") and locked.activation_review_status != "PENDING":
        from . import email as email_svc

        email_svc.enqueue_transactional(
            db,
            user_id=locked.user_id,
            template="PAYMENT_CONFIRMED",
            dedupe_key=f"payment:{locked.id}:confirmed",
            message=f"Your payment for RESTAMP {plan_row.name} was confirmed and your plan benefits are now active.",
            target_kind="ACCOUNT",
        )
    return result


def _mark_failed_if_initiated(db: Session, payment: Payment) -> Payment:
    locked = db.query(Payment).filter(Payment.id == payment.id).with_for_update().first()
    if locked is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    if locked.status == "INITIATED":
        locked.status = "FAILED"
        db.flush()
    return locked


def _trusted_metadata(row: Payment) -> dict:
    meta = row.checkout_metadata if isinstance(row.checkout_metadata, dict) else {}
    if meta and str(meta.get("user_id", "")) != str(row.user_id):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This payment's order does not match its record. Contact support.",
        )
    return meta


async def verify(db: Session, user_id: int, enc_resp: str) -> dict:
    """Verify a browser-relayed CCAvenue encResp via mandatory S2S orderStatusTracker."""
    _require_gateway_ready()
    try:
        decrypted = decrypt(enc_resp)
    except CCAvenueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Payment verification failed",
        ) from None

    parsed = _parse_kv_payload(decrypted)
    order_id = str(parsed.get("order_id") or parsed.get("order_no") or "").strip()
    if not order_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Payment verification failed",
        )

    row = (
        db.query(Payment)
        .filter(Payment.provider == PROVIDER, Payment.provider_order_id == order_id)
        .first()
    )
    if row is None or row.user_id != user_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")

    s2s = await fetch_order_status(row.provider_order_id)
    order_status, _tracking_id, _amount_paise, _currency = _extract_s2s_fields(s2s)

    if order_status in _SUCCESS_STATUSES:
        tracking_id, _amt, _ = _validate_success_fields(row, s2s)
        notes = _trusted_metadata(row)
        result = _confirm_and_activate(db, row, tracking_id, notes)
        db.flush()
        return result

    if order_status in _FAILURE_STATUSES:
        locked = _mark_failed_if_initiated(db, row)
        return {
            "payment_id": locked.id,
            "status": locked.status,
            "activated": False,
            "transaction_id": locked.provider_payment_id,
            "amount_paise": locked.amount_paise,
        }

    if order_status in _PENDING_STATUSES:
        return {
            "payment_id": row.id,
            "status": row.status,
            "activated": False,
            "transaction_id": row.provider_payment_id,
            "amount_paise": row.amount_paise,
        }

    raise HTTPException(
        status_code=status.HTTP_502_BAD_GATEWAY,
        detail="The payment status could not be confirmed. Please try again.",
    )


def _extract_webhook_enc_resp(body: bytes, content_type: str | None) -> str:
    media_type = (content_type or "").split(";", 1)[0].strip().lower()
    if media_type and media_type not in ("application/x-www-form-urlencoded", "application/json"):
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail="Unsupported content type",
        )
    try:
        raw_text = body.decode("utf-8")
    except UnicodeDecodeError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid payload")

    if media_type == "application/json" or (not media_type and raw_text.lstrip().startswith("{")):
        try:
            data = json.loads(raw_text)
        except ValueError:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid payload")
        if not isinstance(data, dict):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid payload")
        enc = str(data.get("enc_response") or data.get("encResp") or "").strip()
    else:
        form = dict(parse_qsl(raw_text, keep_blank_values=True))
        enc = str(form.get("encResp") or form.get("enc_response") or "").strip()

    if not enc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid payload")
    return enc


def _decrypt_callback_payload(body: bytes, content_type: str | None) -> dict:
    enc_resp = _extract_webhook_enc_resp(body, content_type)
    try:
        decrypted = decrypt(enc_resp)
    except CCAvenueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid payload") from None

    if decrypted.lstrip().startswith("{"):
        try:
            parsed = json.loads(decrypted)
        except ValueError:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid payload")
        if not isinstance(parsed, dict):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid payload")
        return parsed
    return _parse_kv_payload(decrypted)


async def handle_browser_callback(
    db: Session,
    body: bytes,
    content_type: str | None = None,
) -> dict:
    """Unauthenticated CCAvenue browser POST callback receiver.

    CCAvenue's browser redirect POST carries ``encResp`` with no Authorization
    header. We decrypt ``encResp`` only to extract ``order_id``, perform
    mandatory S2S ``orderStatusTracker`` verification, and return an allowlisted
    redirect URL carrying only a short-lived opaque ``ref`` (never ``encResp``
    or credentials).
    """
    _require_gateway_ready()
    parsed = _decrypt_callback_payload(body, content_type)
    order_id = str(parsed.get("order_id") or parsed.get("order_no") or "").strip()
    if not order_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid payload")

    row = (
        db.query(Payment)
        .filter(Payment.provider == PROVIDER, Payment.provider_order_id == order_id)
        .first()
    )
    if row is None or row.provider != PROVIDER:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")

    s2s = await fetch_order_status(row.provider_order_id)
    order_status, _tracking_id, _amount_paise, _currency = _extract_s2s_fields(s2s)
    if order_status in _SUCCESS_STATUSES:
        tracking_id, _amt, _ = _validate_success_fields(row, s2s)
        notes = _trusted_metadata(row)
        _confirm_and_activate(db, row, tracking_id, notes)
        db.flush()
    elif order_status in _FAILURE_STATUSES:
        row = _mark_failed_if_initiated(db, row)
    elif order_status in _PENDING_STATUSES:
        pass
    else:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="The payment status could not be confirmed. Please try again.",
        )

    meta = _trusted_metadata(row)
    raw_return = (meta.get("return_url") or "").strip() or _clean_setting(settings.CCAVENUE_DEFAULT_RETURN_URL)
    redirect_url: str | None = None
    if raw_return:
        safe_return = validate_return_url(raw_return)
        ref = create_return_ref(row.id, row.user_id, row.provider_order_id)
        redirect_url = _append_ref_to_return_url(safe_return, ref)

    return {
        "payment_id": row.id,
        "order_id": row.provider_order_id,
        "status": row.status,
        "redirect_url": redirect_url,
    }


async def get_payment_status(
    db: Session,
    user_id: int,
    *,
    ref: str | None = None,
    order_id: str | None = None,
) -> dict:
    """Authenticated status endpoint for website/Android after callback redirect or app reopen."""
    if ref:
        pid, ref_oid = decode_return_ref(ref, user_id)
        row = (
            db.query(Payment)
            .filter(
                Payment.id == pid,
                Payment.provider == PROVIDER,
                Payment.provider_order_id == ref_oid,
                Payment.user_id == user_id,
            )
            .first()
        )
    elif order_id:
        row = (
            db.query(Payment)
            .filter(
                Payment.provider == PROVIDER,
                Payment.provider_order_id == order_id.strip(),
                Payment.user_id == user_id,
            )
            .first()
        )
    else:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Either ref or order_id is required.",
        )

    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")

    activated = False
    if row.status == "INITIATED" and not demo_payment_enabled() and configured():
        s2s = await fetch_order_status(row.provider_order_id)
        order_status, _tracking_id, _amount_paise, _currency = _extract_s2s_fields(s2s)
        if order_status in _SUCCESS_STATUSES:
            tracking_id, _amt, _ = _validate_success_fields(row, s2s)
            res = _confirm_and_activate(db, row, tracking_id, _trusted_metadata(row))
            activated = bool(res.get("activated"))
            db.flush()
        elif order_status in _FAILURE_STATUSES:
            row = _mark_failed_if_initiated(db, row)

    plan_row = db.get(Plan, row.plan_id) if row.plan_id else None
    return {
        "payment_id": row.id,
        "order_id": row.provider_order_id,
        "status": row.status,
        "activated": activated or (row.status == "SUCCESS"),
        "transaction_id": row.provider_payment_id,
        "amount_paise": row.amount_paise,
        "currency": row.currency,
        "plan_code": plan_row.code if plan_row else None,
    }


async def handle_webhook(
    db: Session,
    body: bytes,
    content_type: str | None = None,
) -> dict:
    """Process a CCAvenue Dynamic Event Notification (DEN) via mandatory S2S check."""
    _require_gateway_ready()
    parsed = _decrypt_callback_payload(body, content_type)

    order_id = str(parsed.get("order_id") or parsed.get("order_no") or "").strip()
    if not order_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid payload")

    row = (
        db.query(Payment)
        .filter(Payment.provider == PROVIDER, Payment.provider_order_id == order_id)
        .first()
    )
    if row is None or row.provider != PROVIDER:
        return {"status": "ok", "ignored": True}

    # Short-circuit already-completed events BEFORE calling S2S to avoid redundant
    # outbound DoWebTrans calls on duplicate deliveries, while preserving retries
    # for FAILED/PENDING/unseen events.
    if row.status == "SUCCESS":
        completed_success = (
            db.query(PaymentWebhookEvent.id)
            .filter(
                PaymentWebhookEvent.provider == PROVIDER,
                PaymentWebhookEvent.payment_id == row.id,
                PaymentWebhookEvent.event_type == "ccavenue.success",
                PaymentWebhookEvent.processing_status == "COMPLETED",
            )
            .first()
        )
        if completed_success is not None:
            return {"status": "ok", "duplicate": True}

    hint_status = str(parsed.get("order_status") or "").strip()
    hint_tracking = str(parsed.get("reference_no") or parsed.get("tracking_id") or "").strip()
    if hint_status:
        hint_event_id = f"{order_id}:{hint_status}:{hint_tracking or 'none'}"[:255]
        completed_hint = (
            db.query(PaymentWebhookEvent.id)
            .filter(
                PaymentWebhookEvent.provider == PROVIDER,
                PaymentWebhookEvent.provider_event_id == hint_event_id,
                PaymentWebhookEvent.processing_status == "COMPLETED",
            )
            .first()
        )
        if completed_hint is not None:
            return {"status": "ok", "duplicate": True}

    # Mandatory S2S verification BEFORE recording event so transient 502s allow retry.
    s2s = await fetch_order_status(row.provider_order_id)
    order_status, tracking_id, amount_paise, currency = _extract_s2s_fields(s2s)
    if order_status not in (_SUCCESS_STATUSES | _FAILURE_STATUSES | _PENDING_STATUSES):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="The payment status could not be confirmed. Please try again.",
        )

    event_id = f"{order_id}:{order_status}:{tracking_id or 'none'}"[:255]
    existing_event = (
        db.query(PaymentWebhookEvent)
        .filter(
            PaymentWebhookEvent.provider == PROVIDER,
            PaymentWebhookEvent.provider_event_id == event_id,
        )
        .first()
    )
    if existing_event is not None:
        if existing_event.processing_status == "COMPLETED":
            return {"status": "ok", "duplicate": True}
        event = existing_event
        event.processing_status = "PENDING"
        event.error_message = None
    else:
        event = PaymentWebhookEvent(
            payment_id=row.id,
            provider=PROVIDER,
            provider_event_id=event_id,
            event_type=f"ccavenue.{order_status.lower()}"[:100],
            processing_status="PENDING",
            payload={
                "order_id": order_id,
                "tracking_id": tracking_id or None,
                "order_status": order_status,
                "amount_paise": amount_paise,
                "currency": currency or None,
            },
        )
        try:
            with db.begin_nested():
                db.add(event)
                db.flush()
        except IntegrityError as exc:
            if getattr(exc.orig, "args", (None,))[0] != 1062:
                raise
            return {"status": "ok", "duplicate": True}

    try:
        if order_status in _SUCCESS_STATUSES:
            valid_tracking_id, _amt, _ = _validate_success_fields(row, s2s)
            notes = _trusted_metadata(row)
            _confirm_and_activate(db, row, valid_tracking_id, notes)
            event.processing_status = "COMPLETED"
        elif order_status in _FAILURE_STATUSES:
            _mark_failed_if_initiated(db, row)
            event.processing_status = "COMPLETED"
        else:
            event.processing_status = "COMPLETED"
    except HTTPException as exc:
        event.processing_status = "FAILED"
        event.error_message = str(exc.detail)[:500]
        db.flush()
        return {"status": "ok", "activation_failed": True}
    except Exception:
        db.rollback()
        raise

    event.processed_at = _now()
    db.flush()
    return {"status": "ok"}
