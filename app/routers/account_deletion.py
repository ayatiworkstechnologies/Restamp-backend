"""Account deletion endpoints (authenticated in-app & public website flows)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from .. import schemas
from ..db import get_db
from ..security import get_current_user
from ..services import account_deletion as deletion_svc

router = APIRouter(tags=["account-deletion"])


@router.get("/account-deletion/policy", response_model=schemas.AccountDeletionPolicyOut)
def account_deletion_policy():
    """Public deletion & data retention disclosures (no authentication required)."""
    return deletion_svc.get_policy_summary()


@router.post("/auth/delete-account/request", response_model=schemas.AuthenticatedDeleteRequestOut)
def request_authenticated_account_deletion(
    body: schemas.AuthenticatedDeleteRequestIn,
    request: Request,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    """Initiate authenticated account deletion by issuing a 6-digit email OTP."""
    return deletion_svc.request_authenticated_deletion(
        db,
        user,
        channel=body.channel,
        request=request,
    )


@router.post("/auth/delete-account/confirm", response_model=schemas.AccountDeletionCompleteOut)
def confirm_authenticated_account_deletion(
    body: schemas.AuthenticatedDeleteConfirmIn,
    request: Request,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    """Verify OTP + explicit confirmation and permanently delete/anonymize the account."""
    return deletion_svc.confirm_authenticated_deletion(
        db,
        user,
        code=body.code,
        confirmation_text=body.confirmation_text,
        request_ref=body.request_ref,
        request=request,
    )


@router.post("/account-deletion/request", response_model=schemas.ExternalDeleteRequestOut)
def request_external_account_deletion(
    body: schemas.ExternalDeleteRequestIn,
    request: Request,
    db: Session = Depends(get_db),
):
    """Public web endpoint for requesting account deletion without logging in first."""
    return deletion_svc.request_external_deletion(
        db,
        channel=body.channel,
        identifier=body.identifier,
        request=request,
    )


@router.post("/account-deletion/confirm", response_model=schemas.AccountDeletionCompleteOut)
def confirm_external_account_deletion(
    body: schemas.ExternalDeleteConfirmIn,
    request: Request,
    db: Session = Depends(get_db),
):
    """Public web endpoint to verify the OTP + confirmation and delete/anonymize the account."""
    return deletion_svc.confirm_external_deletion(
        db,
        channel=body.channel,
        identifier=body.identifier,
        code=body.code,
        confirmation_text=body.confirmation_text,
        request_ref=body.request_ref,
        request=request,
    )


@router.get("/account-deletion/status/{request_ref}", response_model=schemas.AccountDeletionStatusOut)
def get_account_deletion_status(
    request_ref: str,
    request: Request,
    db: Session = Depends(get_db),
):
    """Privacy-safe deletion request status lookup (never exposes PII)."""
    return deletion_svc.get_deletion_request_status(
        db,
        request_ref=request_ref,
        request=request,
    )
