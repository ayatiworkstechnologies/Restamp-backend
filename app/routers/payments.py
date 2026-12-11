"""RESTAMP online payments (Razorpay) routes.

Endpoints (see services/payments.py for the flow and the fail-closed rules):
  GET  /payments/config           the PUBLIC checkout config (provider + key id)
  POST /payments/checkout         create an order for a buyer/agent plan (auth)
  POST /payments/verify           confirm a checkout payment by signature (auth)
  POST /payments/webhook          Razorpay's signed events (public; HMAC gate)
  GET  /payments/history          the caller's own payments (auth)
  GET  /payments/{id}/invoice     invoice details for a SUCCESS payment (auth)

A subscription is activated only after a verified signature — never by a
checkout click or a frontend response alone. With the provider unconfigured
every endpoint returns 503 and nothing is simulated.
"""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from .. import schemas
from ..config import settings
from ..db import get_db
from ..security import ensure_active_user, get_current_user_id
from ..services import cca_avenue as cca_avenue_svc
from ..services import invoices as invoices_svc
from ..services import payments as payments_svc
from ..services import rate_limit as rate_limit_svc

router = APIRouter(prefix="/payments", tags=["payments"])

# Keep in sync with the body cap middleware in main.py.
_WEBHOOK_MAX_BODY_BYTES = 65_536


def _active_user(db: Session = Depends(get_db), user_id: int = Depends(get_current_user_id)) -> int:
    ensure_active_user(db, user_id)
    return user_id


class CheckoutIn(BaseModel):
    kind: Literal["buyer", "agent", "owner", "credits"]
    code: str = Field(min_length=1, max_length=50)
    localities: list[str] = Field(default_factory=list, max_length=50)
    group_ids: list[int] = Field(default_factory=list, max_length=50)
    # Dealer areas (location_master_records ids) for RESTAMP_AGENT_PIN plans.
    area_ids: list[int] = Field(default_factory=list, max_length=50)
    duration_days: Literal[30, 60] | None = Field(default=None)


class VerifyIn(BaseModel):
    razorpay_order_id: str = Field(min_length=1, max_length=100)
    razorpay_payment_id: str = Field(min_length=1, max_length=100)
    razorpay_signature: str = Field(min_length=1, max_length=256)


@router.get("/config", response_model=schemas.PaymentConfigOut)
def get_config(db: Session = Depends(get_db), user_id: int = Depends(_active_user)):
    """Whether online payments are available and the PUBLIC Razorpay key id.
    The key secret and webhook secret never leave the server."""
    return payments_svc.config_public(db, user_id)


@router.post("/checkout", response_model=schemas.PaymentCheckoutOut, response_model_exclude_none=True)
async def create_checkout(
    body: CheckoutIn,
    db: Session = Depends(get_db),
    user_id: int = Depends(_active_user),
):
    """Create a Razorpay order for a plan. The amount comes from the server's
    plan constants (never the client); agent localities are validated here.
    503 when the provider is unconfigured; 502 when the gateway fails."""
    result = await payments_svc.create_checkout(
        db,
        user_id,
        body.kind,
        body.code,
        body.localities,
        body.group_ids,
        duration_days=body.duration_days,
        area_ids=body.area_ids,
    )
    db.commit()
    return result


@router.post("/verify", response_model=schemas.PaymentVerifyOut)
async def verify_payment(
    body: VerifyIn,
    db: Session = Depends(get_db),
    user_id: int = Depends(_active_user),
):
    """Verify the checkout signature (computed with the server's secret, only
    relayed by the client), re-check the order server-to-server, then activate
    the plan. Idempotent: an already-confirmed payment returns its status."""
    result = await payments_svc.verify(
        db,
        user_id,
        body.razorpay_order_id,
        body.razorpay_payment_id,
        body.razorpay_signature,
    )
    db.commit()
    return result


@router.post("/webhook", response_model=schemas.PaymentWebhookAckOut, response_model_exclude_none=True)
async def payment_webhook(request: Request, db: Session = Depends(get_db)):
    """Razorpay event receiver. Public (Razorpay's servers have no account):
    the HMAC of the raw body against the webhook secret is the only gate, the
    64 KB cap in main.py bounds the body. Idempotent per event id."""
    body = await request.body()
    if len(body) > _WEBHOOK_MAX_BODY_BYTES:
        raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail="Request body too large")
    result = await payments_svc.handle_webhook(
        db,
        request.headers.get("x-razorpay-signature"),
        body,
        request.headers.get("x-razorpay-event-id"),
    )
    db.commit()
    return result


@router.get("/history", response_model=schemas.PaymentHistoryOut)
def payment_history(
    db: Session = Depends(get_db),
    user_id: int = Depends(_active_user),
):
    """The caller's own payments, newest first (real and simulated records)."""
    return {"items": payments_svc.history(db, user_id)}


@router.get("/{payment_id}/invoice", response_model=schemas.PaymentInvoiceOut)
def payment_invoice(
    payment_id: int,
    db: Session = Depends(get_db),
    user_id: int = Depends(_active_user),
):
    """Invoice details for one of the caller's SUCCESS payments. 409 until
    the payment succeeded; other users' payments return 404."""
    return payments_svc.invoice(db, user_id, payment_id)


@router.get("/{payment_id}/invoice/download")
def payment_invoice_download(
    payment_id: int,
    db: Session = Depends(get_db),
    user_id: int = Depends(_active_user),
):
    """Download immutable PDF invoice for one of the caller's SUCCESS payments."""
    filename, pdf_bytes = invoices_svc.render_user_payment_invoice_pdf(db, user_id, payment_id)
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


class CCAvenueCheckoutIn(CheckoutIn):
    return_url: str | None = Field(default=None, max_length=512)


@router.post("/cca-avenue/checkout", response_model=schemas.CCAvenueCheckoutOut, response_model_exclude_none=True)
async def cca_avenue_checkout(
    body: CCAvenueCheckoutIn,
    db: Session = Depends(get_db),
    user_id: int = Depends(_active_user),
):
    """Create a CCAvenue INITIATED payment and encrypted checkout payload."""
    result = await cca_avenue_svc.create_checkout(
        db,
        user_id,
        body.kind,
        body.code,
        body.localities,
        body.group_ids,
        duration_days=body.duration_days,
        area_ids=body.area_ids,
        return_url=body.return_url,
    )
    db.commit()
    return result


async def _cca_avenue_browser_return(request: Request, db: Session):
    """Shared receiver for CCAvenue's redirect_url and cancel_url POSTs.

    Always ends in a 303 to an allowlisted return URL when one is configured:
    a customer coming back from the bank must never see a raw 4xx/5xx page.
    Outcomes come only from the S2S check (see cca_avenue.handle_browser_callback).
    """
    body = await request.body()
    if len(body) > _WEBHOOK_MAX_BODY_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="Request body too large",
        )
    # Separate, generous limit (CGNAT). Over the limit we still redirect the
    # customer, but defer the S2S call to the status poll / reconciliation.
    rate_limited = False
    try:
        rate_limit_svc.webhook_limit(
            db, "cca_avenue_callback", request, rpm=settings.CCAVENUE_CALLBACK_RPM_PER_IP
        )
    except HTTPException as exc:
        if exc.status_code != status.HTTP_429_TOO_MANY_REQUESTS:
            raise
        rate_limited = True
    try:
        result = await cca_avenue_svc.handle_browser_callback(
            db,
            body,
            request.headers.get("content-type"),
            skip_s2s=rate_limited,
        )
    except HTTPException:
        db.rollback()
        fallback = cca_avenue_svc.callback_fallback_redirect("error")
        if fallback:
            return RedirectResponse(url=fallback, status_code=status.HTTP_303_SEE_OTHER)
        raise
    db.commit()
    if result.get("redirect_url"):
        return RedirectResponse(url=result["redirect_url"], status_code=status.HTTP_303_SEE_OTHER)
    return {
        "payment_id": result["payment_id"],
        "order_id": result["order_id"],
        "status": result["status"],
    }


@router.post("/cca-avenue/callback", response_model=schemas.CCAvenueCallbackOut)
async def cca_avenue_callback(request: Request, db: Session = Depends(get_db)):
    """CCAvenue redirect_url receiver (unauthenticated browser POST)."""
    return await _cca_avenue_browser_return(request, db)


@router.post("/cca-avenue/cancel", response_model=schemas.CCAvenueCallbackOut)
async def cca_avenue_cancel(request: Request, db: Session = Depends(get_db)):
    """CCAvenue cancel_url receiver. Same S2S verification as the callback:
    a "cancel" POST never marks a payment failed by itself."""
    return await _cca_avenue_browser_return(request, db)


@router.get("/cca-avenue/status", response_model=schemas.CCAvenueStatusOut)
async def cca_avenue_status(
    ref: str | None = Query(default=None, min_length=1, max_length=1024),
    order_id: str | None = Query(default=None, min_length=1, max_length=64),
    db: Session = Depends(get_db),
    user_id: int = Depends(_active_user),
):
    """Authenticated payment status lookup for website/Android after callback or reopen."""
    result = await cca_avenue_svc.get_payment_status(db, user_id, ref=ref, order_id=order_id)
    db.commit()
    return result


@router.post("/cca-avenue/verify", response_model=schemas.PaymentVerifyOut)
async def cca_avenue_verify(
    body: schemas.CCAvenueVerifyIn,
    db: Session = Depends(get_db),
    user_id: int = Depends(_active_user),
):
    """Verify a CCAvenue payment via mandatory S2S orderStatusTracker and activate."""
    result = await cca_avenue_svc.verify(db, user_id, body.enc_resp)
    db.commit()
    return result


@router.post("/cca-avenue/webhook", response_model=schemas.PaymentWebhookAckOut, response_model_exclude_none=True)
async def cca_avenue_webhook(request: Request, db: Session = Depends(get_db)):
    """CCAvenue Dynamic Event Notification receiver. Always confirms via S2S."""
    body = await request.body()
    if len(body) > _WEBHOOK_MAX_BODY_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="Request body too large",
        )
    rate_limit_svc.webhook_limit(db, "cca_avenue_webhook", request)
    result = await cca_avenue_svc.handle_webhook(
        db,
        body,
        request.headers.get("content-type"),
    )
    db.commit()
    return result
