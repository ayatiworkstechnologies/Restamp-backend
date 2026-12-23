"""RESTAMP user-facing subscriptions.

  GET  /subscriptions/plans?role=   public: active, visible plans (admin-managed catalogue)
  GET  /subscriptions/me            the caller's current plan per role, limits and usage
  GET  /subscriptions/payments      the caller's own payment records (read-only; paid only
                                    for a real verified gateway payment)
  POST /subscriptions/bypass        TEMPORARY payment bypass: activate a plan for the
                                    caller without payment (provider BYPASS, never paid).
                                    The plan's role must equal the caller's current role
                                    (read from the DB). Idempotent. Off with RESTAMP_PAYMENT_BYPASS=0.
  POST /subscriptions/bypass/dealer-pins  same bypass for Dealer plans (area_ids +
                                    30/60 days; server-priced; BROKER role; idempotent).
Users can never change another user's plan here; admin changes live in /admin.
"""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session

from .. import schemas
from ..db import get_db
from ..security import ensure_active_user, get_current_user_id
from ..services import agent_plans as agent_plan_svc
from ..services import subscriptions as sub_svc

router = APIRouter(prefix="/subscriptions", tags=["subscriptions"])


@router.get("/plans", response_model=schemas.SubscriptionPlansResponse)
def public_plans(
    db: Session = Depends(get_db),
    role: Literal["BUYER", "OWNER", "BROKER"] | None = Query(default=None),
):
    return schemas.SubscriptionPlansResponse(items=sub_svc.list_plans(db, role=role, public=True))


@router.get("/me", response_model=schemas.MySubscriptionsOut)
def my_subscriptions(db: Session = Depends(get_db), user_id: int = Depends(get_current_user_id)):
    ensure_active_user(db, user_id)
    return sub_svc.my_subscriptions(db, user_id)


class FreePlanActivateIn(BaseModel):
    role: Literal["BUYER", "OWNER"]
    plan_code: str | None = None


@router.post("/free/activate", response_model=schemas.UserSubscriptionOut)
def activate_free_plan(
    body: FreePlanActivateIn,
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id),
):
    """Server-authoritative free plan activation for BUYER or OWNER.
    Never calls a payment gateway and never creates a paid order or invoice."""
    ensure_active_user(db, user_id)
    result = sub_svc.activate_free_plan(db, user_id, body.role, plan_code=body.plan_code)
    db.commit()
    return result


@router.post("/bypass", response_model=schemas.UserSubscriptionOut)
def bypass_activate(
    body: schemas.PaymentBypassIn,
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id),
):
    """Permanently removed: only verified CCAvenue payments activate paid plans."""
    ensure_active_user(db, user_id)
    from fastapi import HTTPException, status

    raise HTTPException(
        status_code=status.HTTP_410_GONE,
        detail={
            "code": "PAYMENT_GATEWAY_REQUIRED",
            "message": "Payment bypass has been permanently removed. Pay via CCAvenue checkout.",
        },
    )


@router.post("/bypass/dealer-pins", response_model=schemas.DealerPinBypassOut)
def bypass_dealer_pins(
    body: schemas.DealerPinBypassIn,
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id),
):
    """Permanently removed: only verified CCAvenue payments activate Dealer PIN areas."""
    ensure_active_user(db, user_id)
    from fastapi import HTTPException, status

    raise HTTPException(
        status_code=status.HTTP_410_GONE,
        detail={
            "code": "PAYMENT_GATEWAY_REQUIRED",
            "message": "Dealer PIN bypass has been permanently removed. Pay via CCAvenue checkout.",
        },
    )


@router.get("/payments", response_model=schemas.MyPaymentsResponse)
def my_payments(
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=100),
):
    ensure_active_user(db, user_id)
    items, total = sub_svc.my_payments(db, user_id, page, page_size)
    return schemas.MyPaymentsResponse(items=items, page=page, page_size=page_size, total=total)
