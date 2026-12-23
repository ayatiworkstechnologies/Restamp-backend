"""Real online payments (Razorpay) for buyer and agent plans.

Flow — a subscription is NEVER activated by a checkout click or by anything
the frontend alone claims:

  1. POST /payments/checkout   validates the plan (and, for agent plans, the
     locality choice server-side), records an INITIATED payment row and
     creates a Razorpay order (amount = the server's plan price, notes carry
     the validated selection). Returns only the PUBLIC key id + order id.
  2. POST /payments/verify     the client relays Razorpay's checkout
     signature (HMAC-SHA256 of "order_id|payment_id" with the SERVER's key
     secret — unforgeable by the client, which never sees the secret). The
     order is then re-fetched server-to-server to confirm the amount, and
     only then is the payment marked SUCCESS and the plan activated.
  3. POST /payments/webhook    Razorpay's signed event is the authoritative
     confirmation (HMAC of the raw body with the webhook secret). It can
     activate a plan on its own and is fully idempotent via the
     payment_webhook_events unique event id. Agent localities are NEVER read
     from the webhook body: the ORDER we created at checkout is re-fetched
     server-to-server (same source as /verify) and its notes must name this
     payment's user and plan. Razorpay's payment entity carries the notes of
     the checkout call, not reliably the order's notes, so the webhook body is
     not a dependable (or trusted) source for the selection.

verify and webhook race safely: both confirm under a FOR UPDATE lock on the
payment row, and the plan services' activate_for_payment() skips activation
when a subscription already references the payment.

Fail-closed posture (mirrors the email providers): PAYMENT_PROVIDER !=
"razorpay" or any missing secret → every endpoint returns 503, nothing is
simulated, no subscription can be created through this module. Secrets are
read only from the server environment and never logged or returned.

The simulated flows (buyer_plans/agent_plans subscribe_simulated) remain the
development/demo paths and are untouched.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import uuid
from datetime import datetime, timezone

import httpx
from fastapi import HTTPException, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..config import demo_payment_enabled, payment_bypass_enabled, settings
from ..models import Payment, PaymentWebhookEvent, Plan, Subscription, User, UserEmail
from . import agent_plans as agent_plan_svc
from . import agent_pricing as agent_pricing_svc
from . import capabilities
from . import subscriptions as sub_svc
from . import payment_refunds as refund_svc
from . import contact_credits as credit_svc
from . import buyer_plans as buyer_plan_svc

PROVIDER = "RAZORPAY"
ORDERS_URL = "https://api.razorpay.com/v1/orders"

_NOT_CONFIGURED = "Online payments are not configured yet. Please try again later."


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def configured() -> bool:
    """True only when Razorpay is fully configured and Demo Payment mode is off."""
    if demo_payment_enabled():
        return False
    return (
        settings.PAYMENT_PROVIDER == "razorpay"
        and bool(settings.RAZORPAY_KEY_ID)
        and bool(settings.RAZORPAY_KEY_SECRET)
        and bool(settings.RAZORPAY_WEBHOOK_SECRET)
    )


def _require_configured() -> None:
    if not configured():
        # Never tell the caller which part is missing.
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=_NOT_CONFIGURED)


def _client() -> httpx.AsyncClient:
    """The Razorpay HTTP client (basic auth with the server's key pair).
    Patched in tests; production timeout comes from settings."""
    return httpx.AsyncClient(
        timeout=settings.RAZORPAY_TIMEOUT_SECONDS,
        auth=(settings.RAZORPAY_KEY_ID, settings.RAZORPAY_KEY_SECRET),
    )


def config_public(db: Session | None = None, user_id: int | None = None) -> dict:
    """Public checkout configuration: CCAvenue only (no bypass, demo, or Razorpay)."""
    from . import cca_avenue as cca_avenue_svc

    return {
        "provider": "ccavenue" if cca_avenue_svc.configured() else "none",
        "razorpay_key_id": None,
        "bypass_enabled": False,
        "demo_mode": False,
    }


def _plan_and_kind(db: Session, kind: str, code: str, duration_days: int | None = None):
    """Resolve the client's plan choice: (plan_obj, plan_row, kind)."""
    if kind == "buyer":
        if code == buyer_plan_svc.FREE.code:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
        row = db.query(Plan).filter(Plan.code == code, Plan.role == "BUYER").first()
        if row is None and code in buyer_plan_svc.BY_CODE:
            row = buyer_plan_svc._plan_row(db, buyer_plan_svc.BY_CODE[code])
        if (
            row is None
            or row.status != "ACTIVE"
            or not row.visible
            or row.archived_at is not None
            or (row.price_paise or 0) <= 0
        ):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
        return buyer_plan_svc._from_row(row), row, "buyer"
    if kind == "agent":
        plan = agent_plan_svc.resolve_pin_plan(code, duration_days)
        if plan is not None:
            if plan.code in capabilities.TRIAL_PLAN_CODES:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
            if plan.code in agent_plan_svc.PIN_PLAN_CODES:
                # Authoritative availability & pricing for 30/60-day PIN plans
                # lives in AgentPinPricing; never reject with 404 if the legacy
                # Plan catalogue row was deactivated/archived in `plans`.
                agent_pricing_svc.get_tier(db, plan.duration_days)
                row = agent_plan_svc._plan_row(db, plan)
                return plan, row, "agent"
            row = agent_plan_svc._plan_row(db, plan)
            if row.status != "ACTIVE" or row.archived_at is not None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
            return plan, row, "agent"
        row = db.query(Plan).filter(Plan.code == code, Plan.role == "BROKER").first()
        if row is None or row.status != "ACTIVE" or not row.visible or row.archived_at is not None or (row.price_paise or 0) <= 0:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
        return agent_plan_svc._from_row(row), row, "agent"
    if kind == "credits":
        # The 25-credit contact pack: only purchasable once an admin has
        # priced and activated it (the commercial price is not decided).
        row = credit_svc.pack_row(db)
        if row is None or code != credit_svc.PACK_CODE or row.status != "ACTIVE" or (row.price_paise or 0) <= 0:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
        return row, row, "credits"
    if kind == "owner":
        # Owner plans are admin-managed rows (role OWNER); only a purchasable
        # (ACTIVE, visible, not archived) plan can be bought, at the ROW price.
        row = db.query(Plan).filter(Plan.code == code, Plan.role == "OWNER").first()
        if row is None or row.status != "ACTIVE" or not row.visible or row.archived_at is not None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
        return row, row, "owner"
    raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Invalid request")


log = logging.getLogger("restamp.payments")
_POSTER_ROLE = {"agent": "BROKER", "owner": "OWNER"}
MANUAL_REVIEW_POSTER_CONFLICT = "POSTER_TYPE_CONFLICT"


def _plan_by_code(db: Session, code: str):
    """(plan_obj, kind) from OUR plan-row code — the authoritative record of
    what was bought (the client's declared kind is only a checkout hint)."""
    if code.startswith("RESTAMP_BUYER_"):
        return buyer_plan_svc.BY_CODE[code], "buyer"
    if code.startswith("RESTAMP_AGENT_"):
        return agent_plan_svc.BY_KEY[code], "agent"
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="This payment is not linked to a purchasable plan.",
    )


async def create_checkout(
    db: Session, user_id: int, kind: str, code: str, localities: list[str] | None = None,
    group_ids: list[int] | None = None, duration_days: int | None = None,
    area_ids: list[int] | None = None,
) -> dict:
    """Retired Razorpay checkout. Only CCAvenue checkout is supported."""
    raise HTTPException(
        status_code=status.HTTP_410_GONE,
        detail="Razorpay checkout has been retired. Use CCAvenue checkout.",
    )
    _require_configured()
    plan, plan_row, kind = _plan_and_kind(db, kind, code, duration_days=duration_days)
    if kind == "owner":
        sub_svc.ensure_owner_plan_purchase_allowed(db, user_id)
    if kind in _POSTER_ROLE:
        capabilities.ensure_compatible(db, user_id, _POSTER_ROLE[kind])

    notes: dict[str, str] = {
        "kind": kind,
        "plan_code": plan.code,
        "user_id": str(user_id),
    }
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
        notes["group_ids"] = ",".join(str(int(g.id)) for g in groups)
        notes["duration_days"] = str(plan.duration_days)
        notes["pin_count"] = str(pin_count)
        notes["unit_price_paise"] = str(unit_price_paise)
        notes["total_price_paise"] = str(charge_amount_paise)
        result_extra = {"unmatched_localities": [], "unavailable_localities": []}
        plan_extra = {
            "locality_limit": pin_count,
            "pin_count": pin_count,
            "unit_price_paise": unit_price_paise,
        }
    elif kind == "agent":
        # Validate now; refuse before any order exists. The canonical names
        # (not the raw input) are what the webhook will re-validate.
        # Validation only (materialize=False): no postcodes row is created
        # before payment; activation re-validates and links/creates them.
        _postcode_ids, canonical, unmatched, unavailable = agent_plan_svc._resolve_choice(
            db, plan, list(localities or []), list(group_ids or []),
            user_id=user_id, materialize=False,
        )
        if group_ids:
            # Stable Agent Location Master group ids (re-validated by the webhook).
            notes["group_ids"] = ",".join(str(int(i)) for i in group_ids)
        else:
            notes["localities"] = "|".join(canonical)
        result_extra = {"unmatched_localities": unmatched, "unavailable_localities": unavailable}

    idempotency_key = uuid.uuid4().hex
    payment = Payment(
        user_id=user_id,
        provider=PROVIDER,
        amount_paise=charge_amount_paise,
        currency="INR",
        status="INITIATED",
        plan_id=plan_row.id,
        idempotency_key=idempotency_key,
    )
    db.add(payment)
    db.flush()

    async with _client() as client:
        try:
            resp = await client.post(
                ORDERS_URL,
                json={
                    "amount": charge_amount_paise,  # the server's price, in paise
                    "currency": "INR",
                    "receipt": idempotency_key[:40],
                    "notes": notes,
                },
            )
        except httpx.HTTPError:
            # Connection/timeout errors: nothing is persisted (the session
            # rolls back), so no half-created orders are left behind.
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="The payment gateway is unreachable. Please try again.",
            )
    if resp.status_code != 201:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="The payment gateway rejected the order. Please try again.",
        )
    order = resp.json()
    order_id = order.get("id")
    if not order_id:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="The payment gateway returned an unexpected response.",
        )
    payment.provider_order_id = order_id
    db.flush()

    return {
        "payment_id": payment.id,
        "provider": "razorpay",
        "razorpay_key_id": settings.RAZORPAY_KEY_ID,  # PUBLIC checkout key
        "razorpay_order_id": order_id,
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


def _signature(order_id: str, payment_id: str) -> str:
    """Razorpay checkout signature: HMAC-SHA256 over "order|payment" with the
    SERVER's key secret. The client can relay it but can never compute it."""
    digest = hmac.new(
        settings.RAZORPAY_KEY_SECRET.encode(),
        f"{order_id}|{payment_id}".encode(),
        hashlib.sha256,
    ).hexdigest()
    return digest


async def _fetch_order(order_id: str) -> dict:
    """Re-fetch the order server-to-server: the client's relayed data is not
    trusted on its own (only the signature is; the order confirms the amount
    and carries the notes recorded at checkout)."""
    async with _client() as client:
        try:
            resp = await client.get(f"{ORDERS_URL}/{order_id}")
        except httpx.HTTPError:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="The payment gateway is unreachable. Please try again.",
            )
    if resp.status_code != 200:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="The payment could not be confirmed. Please try again.",
        )
    return resp.json()


def _trusted_order_notes(order: dict, payment: Payment, plan_code: str | None) -> dict:
    """Notes of an order WE created, cross-checked against our payment row.

    The order is fetched with the server's credentials, so its notes are the
    selection recorded at checkout. They must name this payment's user and
    plan; anything else is refused (409) rather than guessed."""
    notes = order.get("notes") or {}
    if not isinstance(notes, dict):
        notes = {}
    if str(notes.get("user_id", "")) != str(payment.user_id) or (
        plan_code is not None and notes.get("plan_code") != plan_code
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This payment's order does not match its record. Contact support.",
        )
    return notes


def _plan_code_of(db: Session, payment: Payment) -> str | None:
    plan_row = db.get(Plan, payment.plan_id) if payment.plan_id else None
    return plan_row.code if plan_row else None


def _confirm_and_activate(db: Session, payment: Payment, provider_payment_id: str, notes: dict) -> dict:
    """Mark the payment SUCCESS and activate its plan — under a row lock, so
    a concurrent webhook and verify serialise and cannot double-activate.
    Returns the plan-activation result (with activated=True/False)."""
    locked = db.query(Payment).filter(Payment.id == payment.id).with_for_update().first()
    if locked is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    # FAILED is not terminal: Razorpay lets the customer retry inside the
    # SAME order, so a failed first attempt (payment.failed webhook) can be
    # followed by a captured second attempt. Both callers reach this point
    # only after a verified signature and an amount cross-check, so money
    # really moved and the plan must be activated (refusing here charged the
    # customer with no plan).
    if locked.status in ("INITIATED", "FAILED"):
        # (provider, provider_payment_id) is unique: a different row already
        # holding this id means the event belongs elsewhere — refuse rather
        # than guess.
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
        plan_obj, kind = _plan_by_code(db, plan_row.code)

    def _review_result() -> dict:
        from . import invoices as invoices_svc

        invoices_svc.ensure_invoice_for_payment(db, locked)
        return {"payment_id": locked.id, "status": locked.status, "activated": False,
                "manual_review": True, "review_reason": locked.activation_review_reason,
                "transaction_id": locked.provider_payment_id, "amount_paise": locked.amount_paise}

    # Already flagged: retries return the same answer and write nothing.
    if locked.activation_review_status == "PENDING":
        return _review_result()
    # Owner XOR Dealer at activation time. The poster type may have changed
    # since checkout. The payment is real (verified above), so it stays
    # SUCCESS; activating would grant the wrong poster type and raising would
    # roll the SUCCESS record back. Flag it for manual review instead: no
    # subscription, no coverage, no posting right. A payment that already has
    # a subscription is never re-flagged (idempotent replays).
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
        group_ids = [int(i) for i in str(notes.get("group_ids", "")).split(",") if i.strip().isdigit()]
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


async def verify(
    db: Session,
    user_id: int,
    razorpay_order_id: str,
    razorpay_payment_id: str,
    razorpay_signature: str,
) -> dict:
    """Retired Razorpay verification. Only CCAvenue verification is supported."""
    raise HTTPException(
        status_code=status.HTTP_410_GONE,
        detail="Razorpay verification has been retired. Use CCAvenue verification.",
    )
    _require_configured()
    row = (
        db.query(Payment)
        .filter(Payment.provider == PROVIDER, Payment.provider_order_id == razorpay_order_id)
        .first()
    )
    if row is None or row.user_id != user_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")

    expected = _signature(razorpay_order_id, razorpay_payment_id)
    if not hmac.compare_digest(expected, str(razorpay_signature or "")):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Payment verification failed")

    order = await _fetch_order(razorpay_order_id)
    if int(order.get("amount", -1)) != row.amount_paise:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Payment amount does not match the order. Contact support.",
        )
    notes = _trusted_order_notes(order, row, _plan_code_of(db, row))
    result = _confirm_and_activate(db, row, razorpay_payment_id, notes)
    db.flush()
    return result


async def handle_webhook(db: Session, signature: str | None, body: bytes, event_id_header: str | None) -> dict:
    """Retired Razorpay webhook. Only CCAvenue webhook is supported."""
    raise HTTPException(
        status_code=status.HTTP_410_GONE,
        detail="Razorpay webhook has been retired. Use CCAvenue webhook.",
    )
    _require_configured()
    expected = hmac.new(settings.RAZORPAY_WEBHOOK_SECRET.encode(), body, hashlib.sha256).hexdigest()
    if not signature or not hmac.compare_digest(expected, signature):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid signature")

    try:
        data = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid payload")
    if not isinstance(data, dict):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid payload")

    event_type = str(data.get("event") or "")
    if event_type.startswith("refund."):
        # Admin refunds of manual-review payments (services/payment_refunds):
        # only OUR refund rows are updated; idempotent by the refund's state.
        refund_entity = (data.get("payload") or {}).get("refund", {}).get("entity") or {}
        outcome = refund_svc.apply_refund_webhook(db, event_type, refund_entity)
        if outcome == "ignored":
            return {"status": "ok", "ignored": True}
        if outcome == "duplicate":
            return {"status": "ok", "duplicate": True}
        return {"status": "ok"}
    entity = (data.get("payload") or {}).get("payment", {}).get("entity") or {}
    order_id = entity.get("order_id")
    provider_payment_id = entity.get("id")
    event_id = event_id_header or f"{event_type}:{provider_payment_id or order_id}"

    if (
        str(order_id or "").startswith("DEMO-")
        or str(provider_payment_id or "").startswith("DEMO-")
    ):
        return {"status": "ok", "ignored": True}
    row = (
        db.query(Payment)
        .filter(Payment.provider == PROVIDER, Payment.provider_order_id == order_id)
        .first()
        if order_id
        else None
    )
    if row is None or row.provider != PROVIDER:
        # Not our order (or not a payment event we track): acknowledge so
        # Razorpay stops retrying; nothing is recorded or changed.
        return {"status": "ok", "ignored": True}

    duplicate = (
        db.query(PaymentWebhookEvent)
        .filter(
            PaymentWebhookEvent.provider == PROVIDER,
            PaymentWebhookEvent.provider_event_id == event_id,
        )
        .first()
    )
    if duplicate is not None:
        return {"status": "ok", "duplicate": True}

    # A capture we may act on: recover the checkout selection from the ORDER
    # we created (server-to-server, our credentials) BEFORE recording the
    # event. A gateway failure raises 502 with nothing recorded, so Razorpay
    # retries the event later. Notes in the webhook body are never used.
    amount_ok = event_type == "payment.captured" and _int_or_none(entity.get("amount")) == row.amount_paise
    order_notes: dict | None = None
    order_error: HTTPException | None = None
    if amount_ok:
        order = await _fetch_order(order_id)
        try:
            if _int_or_none(order.get("amount")) != row.amount_paise:
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="order_amount_mismatch")
            order_notes = _trusted_order_notes(order, row, _plan_code_of(db, row))
        except HTTPException as exc:
            order_error = exc

    # Store a MINIMAL payload only: ids, amount, status — never the full
    # entity (it carries buyer contact details we have no reason to keep).
    event = PaymentWebhookEvent(
        payment_id=row.id,
        provider=PROVIDER,
        provider_event_id=event_id[:255],
        event_type=(event_type or "unknown")[:100],
        processing_status="PENDING",
        payload={
            "event": event_type,
            "payment_id": provider_payment_id,
            "order_id": order_id,
            "amount": entity.get("amount"),
            "status": entity.get("status"),
        },
    )
    # Two deliveries of the same event can race past the duplicate check
    # above; the unique (provider, provider_event_id) key decides. The insert
    # runs in a savepoint so the loser gets a clean duplicate answer (MySQL
    # 1062) instead of a 500, and the winner's processing is untouched.
    try:
        with db.begin_nested():
            db.add(event)
            db.flush()
    except IntegrityError as exc:
        if getattr(exc.orig, "args", (None,))[0] != 1062:
            raise
        return {"status": "ok", "duplicate": True}

    try:
        if event_type == "payment.captured":
            if not amount_ok:
                event.processing_status = "FAILED"
                event.error_message = "amount_mismatch"
            elif order_error is not None:
                raise order_error
            else:
                _confirm_and_activate(db, row, provider_payment_id, order_notes or {})
                event.processing_status = "COMPLETED"
        elif event_type == "payment.failed":
            # Never overwrite a confirmed payment: FAILED only from INITIATED.
            if row.status == "INITIATED":
                row.status = "FAILED"
            event.processing_status = "COMPLETED"
        else:
            event.processing_status = "COMPLETED"
    except HTTPException as exc:
        # Money moved but activation failed (e.g. the plan's localities can
        # no longer be granted). The event is marked FAILED and the caller
        # can still re-activate via POST /payments/verify (idempotent).
        event.processing_status = "FAILED"
        event.error_message = str(exc.detail)[:500]
        db.flush()
        return {"status": "ok", "activation_failed": True}
    except Exception:
        # Unexpected errors bubble up (500): Razorpay will retry the event,
        # and the unique event id keeps the retry from double-processing.
        db.rollback()
        raise
    event.processed_at = _now()
    db.flush()
    return {"status": "ok"}


def _int_or_none(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def history(db: Session, user_id: int, *, role: str | None = None) -> list[dict]:
    """The caller's own payments, newest first.

    When `role` (BUYER | OWNER | BROKER) is specified, returns strictly paid
    payments reliably associated with that role (never guessing unknown history).
    """
    from ..models import Invoice
    from . import invoices as invoices_svc

    norm_role = invoices_svc.normalize_role_filter(role)
    rows = (
        db.query(Payment, Plan, Invoice.id, Invoice.invoice_number)
        .outerjoin(Plan, Plan.id == Payment.plan_id)
        .outerjoin(Invoice, Invoice.payment_id == Payment.id)
        .filter(Payment.user_id == user_id)
        .order_by(Payment.id.desc())
        .limit(200 if norm_role is not None else 50)
        .all()
    )

    def _dt(value):
        return value.replace(tzinfo=timezone.utc) if value is not None else None

    items: list[dict] = []
    for p, plan, inv_id, inv_number in rows:
        plan_role = invoices_svc.resolve_payment_role(p, plan)
        paid = p.provider not in sub_svc.UNPAID_PROVIDERS
        if norm_role is not None and (plan_role != norm_role or not paid):
            continue
        items.append(
            {
                "payment_id": p.id,
                "provider": p.provider,
                "status": p.status,
                "amount_paise": p.amount_paise,
                "currency": p.currency,
                "plan_code": plan.code if plan else None,
                "plan_name": plan.name if plan else None,
                "plan_role": plan_role,
                "paid": paid,
                "invoice_id": int(inv_id) if inv_id is not None else None,
                "invoice_number": str(inv_number) if inv_number else None,
                "provider_payment_id": p.provider_payment_id,
                "provider_order_id": p.provider_order_id,
                "created_at": _dt(p.created_at),
                "paid_at": _dt(p.paid_at),
            }
        )
        if len(items) >= 50:
            break
    return items


def invoice(db: Session, user_id: int, payment_id: int, *, role: str | None = None) -> dict:
    """Invoice details for ONE SUCCESS payment. Backed by the immutable invoices
    snapshot — updating the template later never changes historical invoices.
    When `role` is provided, rejects cross-role access with 404."""
    from . import invoices as invoices_svc

    row = db.get(Payment, int(payment_id))
    if row is None or row.user_id != user_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    plan = db.get(Plan, int(row.plan_id)) if row.plan_id else None
    resolved_role = invoices_svc.resolve_payment_role(row, plan)
    norm_role = invoices_svc.normalize_role_filter(role)
    if norm_role is not None and resolved_role != norm_role:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    if row.provider in sub_svc.UNPAID_PROVIDERS or row.status != "SUCCESS":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An invoice is available once the payment has succeeded.",
        )

    inv = invoices_svc.ensure_invoice_for_payment(db, row)
    if inv is not None:
        tpl_snap = inv.template_snapshot if isinstance(inv.template_snapshot, dict) else {}
        payload_snap = inv.snapshot_payload if isinstance(inv.snapshot_payload, dict) else {}
        note = str(payload_snap.get("note") or "This invoice reflects a payment verified by the payment provider.")
        inv_role = str(payload_snap.get("plan_role") or resolved_role or "") or None
        return {
            "id": int(inv.id),
            "invoice_number": inv.invoice_number,
            "issued_at": inv.issued_at.replace(tzinfo=timezone.utc) if inv.issued_at.tzinfo is None else inv.issued_at,
            "plan_role": inv_role,
            "seller": {
                "name": str(tpl_snap.get("brand_name") or "RESTAMP"),
                "legal_name": tpl_snap.get("legal_name"),
                "address": tpl_snap.get("address") or None,
                "phone": tpl_snap.get("phone") or None,
                "gstin": tpl_snap.get("gstin") or None,
                "support": tpl_snap.get("email") or settings.EMAIL_SUPPORT or None,
            },
            "buyer": {
                "user_id": user_id,
                "name": inv.customer_name,
                "email": inv.customer_email,
            },
            "plan": {
                "code": inv.plan_code,
                "name": inv.plan_name,
                "description": inv.plan_description,
            },
            "payment": {
                "provider": inv.provider,
                "provider_payment_id": row.provider_payment_id,
                "provider_order_id": row.provider_order_id,
                "paid_at": row.paid_at.replace(tzinfo=timezone.utc) if row.paid_at else None,
            },
            "amount_paise": int(inv.total_paise),
            "taxable_paise": int(inv.taxable_paise),
            "cgst_rate": round(int(inv.cgst_bps or 0) / 100.0, 2),
            "sgst_rate": round(int(inv.sgst_bps or 0) / 100.0, 2),
            "cgst_paise": int(inv.cgst_paise),
            "sgst_paise": int(inv.sgst_paise),
            "is_gst_invoice": bool(inv.is_gst_invoice),
            "document_title": inv.document_title,
            "template_version": int(inv.template_version),
            "template_snapshot": tpl_snap,
            "subscription_period_start": payload_snap.get("period_start"),
            "subscription_period_end": payload_snap.get("period_end"),
            "currency": inv.currency,
            "note": note,
        }
    plan = db.get(Plan, row.plan_id) if row.plan_id else None
    user = db.get(User, user_id)
    email = (
        db.query(UserEmail.email)
        .filter(UserEmail.user_id == user_id, UserEmail.verified_at.isnot(None))
        .order_by(UserEmail.verified_at.desc())
        .scalar()
    )
    issued = row.paid_at or row.created_at
    return {
        "invoice_number": f"RS-{issued:%Y}-{row.id:06d}",
        "issued_at": issued.replace(tzinfo=timezone.utc),
        "seller": {
            "name": "RESTAMP",
            "support": settings.EMAIL_SUPPORT or None,
        },
        "buyer": {
            "user_id": user_id,
            "name": user.display_name if user else None,
            "email": email,
        },
        "plan": {
            "code": plan.code if plan else None,
            "name": plan.name if plan else None,
            "description": plan.description if plan else None,
        },
        "payment": {
            "provider": row.provider,
            "provider_payment_id": row.provider_payment_id,
            "provider_order_id": row.provider_order_id,
            "paid_at": row.paid_at.replace(tzinfo=timezone.utc) if row.paid_at else None,
        },
        "amount_paise": row.amount_paise,
        "currency": row.currency,
        "note": "This invoice reflects a payment verified by the payment provider.",
    }
