"""RESTAMP admin API (backend for the Admin website; no frontend here).

Authentication is the normal JWT (OTP / Google login). Admin rights come only
from an admin_accounts row, checked server-side on EVERY request together
with one permission of that admin's role (deps.require_admin_permission,
matrix in services/admin_rbac.py). Role switching (POST /users/me/role) can
never create admin rights, and there is no public admin registration; the
first admin is created out of band by an operator (see the final report /
docs), later admins via POST /admin/staff (settings.manage_team).

Endpoints (permission in brackets; "admin" = any admin):
  GET  /admin/me                          [admin]  own role + permissions
  GET  /admin/roles                       [admin]  role/permission matrix
  GET  /admin/dashboard                   [properties.view]
  GET  /admin/analytics                   [reports.view]
  GET  /admin/listings                    [properties.view]
  GET  /admin/listings/{id}               [properties.view]
  POST /admin/listings/{id}/verify        [properties.approve]  PENDING -> VERIFIED
  POST /admin/listings/{id}/reject        [properties.reject]   PENDING -> REJECTED (reason required)
  GET  /admin/users                       [users.view]
  GET  /admin/users/{id}                  [users.view]
  POST /admin/users/{id}/suspend          [users.suspend]  (reason required)
  POST /admin/users/{id}/reactivate       [users.suspend]
  GET  /admin/enquiries                   [enquiries.view]  read-only
  GET  /admin/enquiries/{id}              [enquiries.view]  thread, never lead notes
  GET  /admin/subscriptions               [reports.view]  read-only; flags SIMULATED payments
  GET  /admin/payments                    [reports.view]  read-only; flags SIMULATED payments
  GET  /admin/plans, /admin/plan-history  [reports.view]
  POST /admin/plans, PATCH /admin/plans/{id}, POST /admin/plans/{id}/status  [settings.configure_platform]
  POST /admin/users/{id}/subscription     [users.suspend]  assign / change plan (audited)
  POST /admin/subscriptions/{id}/extend|suspend|reactivate|cancel  [users.suspend]
  GET  /admin/audit-logs                  [settings.view_audit_logs]
  GET  /admin/email-deliveries            [settings.view_audit_logs]  read-only delivery records
  GET  /admin/staff                       [settings.manage_team]
  POST /admin/staff                       [settings.manage_team]
  PATCH /admin/staff/{user_id}            [settings.manage_team]
  DELETE /admin/staff/{user_id}           [settings.manage_team]
  (TEMPORARILY DISABLED — Chennai area seeding paused: the five
   agent-locality endpoints below answer 404 unless RESTAMP_AREA_SEEDING_ENABLED=1
   in a non-production process.)
  GET  /admin/agent-localities            [users.view]  catalog + enabled state
  PATCH /admin/agent-localities/{id}      [settings.configure_platform]  enable/disable
  GET  /admin/agents/{user_id}/localities [users.view]  coverage + plan allowance
  POST /admin/agents/{user_id}/localities [settings.configure_platform]  assign (plan limit)
  DELETE /admin/agents/{user_id}/localities/{locality_id}
                                          [settings.configure_platform]  revoke one
  Agent Location Master (services/location_master.py; no bulk import):
  GET  /admin/location-master[?q=&zone=&pincode=] [users.view]   original records
  GET  /admin/location-master/groups      [users.view]   PIN groups incl. inactive
  GET  /admin/location-master/status      [users.view]
  POST /admin/location-master             [settings.configure_platform]  add one locality
  PATCH /admin/location-master/groups/{id} [settings.configure_platform] primary name / zone
  POST /admin/location-master/groups/{id}/activate|deactivate [settings.configure_platform]
Writes commit only on success; every write is audited (services/admin.py).
GET /admin/ping and POST /admin/grants live in users.py (unchanged paths).
"""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy.orm import Session

from .. import schemas
from ..config import area_seeding_enabled
from ..db import get_db
from ..deps import require_admin, require_admin_permission
from ..services import admin as admin_svc
from ..services import admin_auth as admin_auth_svc
from ..services import admin_notifications as admin_notif_svc
from ..services import capabilities as capabilities_svc
from ..services import free_allowances as free_allowances_svc
from ..services import invoices as invoices_svc
from ..services import payment_refunds as refund_svc
from ..services import contact_credits as credit_svc
from ..services import subscriptions as sub_svc
from ..services import agent_plans as agent_plan_svc
from ..services import agent_pricing as agent_pricing_svc
from ..services import email as email_svc
from ..services import email_providers as email_prov_svc
from ..services import localities as locality_svc
from ..services import push as push_svc

router = APIRouter(prefix="/admin", tags=["admin"])

VerificationStatus = Literal["PENDING", "VERIFIED", "REJECTED"]
ListingStatus = Literal["AVAILABLE", "SOLD", "RENTED", "LEASED", "CLOSED", "EXPIRED"]
PropType = Literal["APARTMENT", "VILLA", "HOUSE", "COMMERCIAL", "PLOT", "AGRICULTURAL_LAND"]
PostedAs = Literal["OWNER", "MEDIATOR"]
UserRole = Literal["BUYER", "OWNER", "BROKER"]
AccountStatus = Literal["active", "suspended", "closed"]
EnquiryStatus = Literal["NEW", "CONTACTED", "CLOSED"]


# --- dedicated admin authentication ---------------------------------------------------

@router.post("/auth/login", response_model=schemas.AdminLoginOut)
def admin_login(
    body: schemas.AdminLoginIn,
    request: Request,
    db: Session = Depends(get_db),
):
    """Dedicated password login for admin accounts (separate from customer OTP/Google)."""
    return admin_auth_svc.authenticate_admin(
        db, username=(body.email or body.username or ""), password=body.password, request=request
    )


@router.post("/auth/change-password", status_code=204)
def admin_change_password(
    body: schemas.AdminChangePasswordIn,
    db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin),
):
    """Rotate the signed-in admin's own password (invalidates prior tokens)."""
    admin_auth_svc.change_own_password(
        db,
        admin_id=admin_id,
        current_password=body.current_password,
        new_password=body.new_password,
    )
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- identity -------------------------------------------------------------------------

@router.get("/me", response_model=schemas.AdminMeOut)
def admin_me(db: Session = Depends(get_db), admin_id: int = Depends(require_admin)):
    return admin_svc.admin_profile(db, admin_id)


@router.get("/roles", response_model=schemas.AdminRolesResponse)
def admin_roles(_admin: int = Depends(require_admin)):
    return schemas.AdminRolesResponse(items=admin_svc.roles_matrix())


# --- dashboard / analytics ---------------------------------------------------------------

@router.get("/dashboard", response_model=schemas.AdminDashboardOut)
def admin_dashboard(db: Session = Depends(get_db), _admin: int = Depends(require_admin_permission("properties.view"))):
    return admin_svc.dashboard(db)


@router.get("/analytics", response_model=schemas.AdminAnalyticsOut)
def admin_analytics(
    db: Session = Depends(get_db),
    _admin: int = Depends(require_admin_permission("reports.view")),
    months: int = Query(default=6, ge=1, le=24),
):
    return admin_svc.analytics(db, months)


# --- listings -----------------------------------------------------------------------

@router.get("/listings", response_model=schemas.AdminListingsResponse)
def admin_list_listings(
    db: Session = Depends(get_db),
    _admin: int = Depends(require_admin_permission("properties.view")),
    verification_status: VerificationStatus | None = Query(default=None),
    listing_status: ListingStatus | None = Query(default=None),
    property_type: PropType | None = Query(default=None),
    posted_as: PostedAs | None = Query(default=None),
    owner_user_id: int | None = Query(default=None, ge=1),
    q: str | None = Query(default=None, max_length=255),
    include_removed: bool = Query(default=False),
    sort: Literal["newest", "submitted_oldest"] = Query(default="newest"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
):
    items, total = admin_svc.list_listings(
        db, page, page_size, verification_status=verification_status, listing_status=listing_status,
        property_type=property_type, posted_as=posted_as, owner_user_id=owner_user_id, q=q,
        include_removed=include_removed, sort=sort,
    )
    return schemas.AdminListingsResponse(items=items, page=page, page_size=page_size, total=total)


@router.get("/listings/{listing_id}", response_model=schemas.AdminListingDetailOut)
def admin_get_listing(
    listing_id: int, db: Session = Depends(get_db),
    _admin: int = Depends(require_admin_permission("properties.view")),
):
    return admin_svc.get_listing(db, listing_id)


@router.post("/listings/{listing_id}/verify", response_model=schemas.AdminListingDetailOut)
def admin_verify_listing(
    listing_id: int,
    body: schemas.AdminVerifyIn | None = None,
    db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("properties.approve")),
):
    """PENDING -> VERIFIED (buyer-visible while AVAILABLE). Idempotent when
    already VERIFIED; 422 from REJECTED or for removed listings."""
    admin_svc.decide_listing(db, admin_id, listing_id, "VERIFIED", notes=body.notes if body else None)
    db.commit()
    return admin_svc.get_listing(db, listing_id)


@router.post("/listings/{listing_id}/reject", response_model=schemas.AdminListingDetailOut)
def admin_reject_listing(
    listing_id: int,
    body: schemas.AdminRejectIn,
    db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("properties.reject")),
):
    """PENDING -> REJECTED with a required reason (owner may resubmit through
    the existing owner flow). Idempotent when already REJECTED; 422 from
    VERIFIED or for removed listings."""
    admin_svc.decide_listing(db, admin_id, listing_id, "REJECTED", reason=body.reason, category=body.category)
    db.commit()
    return admin_svc.get_listing(db, listing_id)


# --- media moderation ------------------------------------------------------------------


@router.get("/media", response_model=schemas.AdminMediaListOut)
def admin_list_media(
    db: Session = Depends(get_db),
    _admin: int = Depends(require_admin_permission("properties.view")),
    moderation_status: Literal["PENDING", "APPROVED", "REJECTED"] | None = Query(default="PENDING"),
    listing_id: int | None = Query(default=None, ge=1),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
):
    items, total = admin_svc.list_media(
        db, page, page_size, moderation_status=moderation_status, listing_id=listing_id
    )
    return schemas.AdminMediaListOut(items=items, page=page, page_size=page_size, total=total)


@router.get("/media/{media_id}", response_model=schemas.AdminMediaOut)
def admin_get_media(
    media_id: int,
    db: Session = Depends(get_db),
    _admin: int = Depends(require_admin_permission("properties.view")),
):
    return admin_svc.get_media(db, media_id)


@router.post("/media/{media_id}/approve", response_model=schemas.AdminMediaOut)
def admin_approve_media(
    media_id: int,
    db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("properties.approve")),
):
    out = admin_svc.decide_media(db, admin_id, media_id, "APPROVED")
    db.commit()
    return out


@router.post("/media/{media_id}/reject", response_model=schemas.AdminMediaOut)
def admin_reject_media(
    media_id: int,
    body: schemas.AdminMediaRejectIn,
    db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("properties.reject")),
):
    out = admin_svc.decide_media(db, admin_id, media_id, "REJECTED", reason=body.reason)
    db.commit()
    return out


# --- users ----------------------------------------------------------------------------

@router.get("/users", response_model=schemas.AdminUsersResponse)
def admin_list_users(
    db: Session = Depends(get_db),
    _admin: int = Depends(require_admin_permission("users.view")),
    role: UserRole | None = Query(default=None),
    account_status: AccountStatus | None = Query(default=None, alias="status"),
    is_admin: bool | None = Query(default=None),
    q: str | None = Query(default=None, max_length=255),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
):
    items, total = admin_svc.list_users(
        db, page, page_size, role=role, account_status=account_status, admins_only=is_admin, q=q)
    return schemas.AdminUsersResponse(items=items, page=page, page_size=page_size, total=total)


@router.get("/users/{user_id}", response_model=schemas.AdminUserDetailOut)
def admin_get_user(
    user_id: int, db: Session = Depends(get_db),
    _admin: int = Depends(require_admin_permission("users.view")),
):
    return admin_svc.get_user(db, user_id)


@router.post("/users/{user_id}/suspend", response_model=schemas.AdminUserDetailOut)
def admin_suspend_user(
    user_id: int,
    body: schemas.AdminSuspendIn,
    db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("users.suspend")),
):
    """Suspended accounts are refused at login and on every authenticated
    request (security.ensure_active_user). Idempotent; not for yourself;
    another admin's account needs settings.manage_team."""
    admin_svc.set_user_status(db, admin_id, user_id, "suspended", body.reason)
    db.commit()
    return admin_svc.get_user(db, user_id)


@router.post("/users/{user_id}/reactivate", response_model=schemas.AdminUserDetailOut)
def admin_reactivate_user(
    user_id: int,
    body: schemas.AdminReactivateIn | None = None,
    db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("users.suspend")),
):
    admin_svc.set_user_status(db, admin_id, user_id, "active", body.reason if body else None)
    db.commit()
    return admin_svc.get_user(db, user_id)


# --- enquiries (read-only) ----------------------------------------------------------

@router.get("/enquiries", response_model=schemas.AdminEnquiriesResponse)
def admin_list_enquiries(
    db: Session = Depends(get_db),
    _admin: int = Depends(require_admin_permission("enquiries.view")),
    enquiry_status: EnquiryStatus | None = Query(default=None, alias="status"),
    property_listing_id: int | None = Query(default=None, ge=1),
    buyer_user_id: int | None = Query(default=None, ge=1),
    owner_user_id: int | None = Query(default=None, ge=1),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
):
    items, total = admin_svc.list_enquiries(
        db, page, page_size, enquiry_status=enquiry_status, property_listing_id=property_listing_id,
        buyer_user_id=buyer_user_id, owner_user_id=owner_user_id)
    return schemas.AdminEnquiriesResponse(items=items, page=page, page_size=page_size, total=total)


# --- billing (read-only; no payment gateway exists) ----------------------------------

@router.get("/subscriptions", response_model=schemas.AdminSubscriptionsResponse)
def admin_list_subscriptions(
    db: Session = Depends(get_db),
    _admin: int = Depends(require_admin_permission("reports.view")),
    sub_status: Literal["ACTIVE", "EXPIRED", "CANCELLED", "SUSPENDED"] | None = Query(default=None, alias="status"),
    user_id: int | None = Query(default=None, ge=1),
    role: UserRole | None = Query(default=None),
    plan_code: str | None = Query(default=None, max_length=50),
    q: str | None = Query(default=None, max_length=255),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
):
    items, total = admin_svc.list_subscriptions(db, page, page_size, sub_status=sub_status, user_id=user_id,
                                                plan_role=role, plan_code=plan_code, q=q)
    return schemas.AdminSubscriptionsResponse(items=items, page=page, page_size=page_size, total=total)


# --- subscription management (services/subscriptions.py) -------------------------------

@router.get("/plans", response_model=schemas.SubscriptionPlansResponse)
def admin_list_plans(
    db: Session = Depends(get_db),
    _admin: int = Depends(require_admin_permission("reports.view")),
    role: UserRole | None = Query(default=None),
    include_archived: bool = Query(default=False),
):
    return schemas.SubscriptionPlansResponse(items=sub_svc.list_plans(db, role=role, include_archived=include_archived))


@router.post("/plans", response_model=schemas.SubscriptionPlanOut, status_code=201)
def admin_create_plan(
    body: schemas.SubscriptionPlanCreate,
    db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("settings.configure_platform")),
):
    out = sub_svc.create_plan(db, admin_id, body.model_dump())
    db.commit()
    return out


@router.patch("/plans/{plan_id}", response_model=schemas.SubscriptionPlanOut)
def admin_update_plan(
    plan_id: int,
    body: schemas.SubscriptionPlanUpdate,
    db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("settings.configure_platform")),
):
    data = body.model_dump(exclude_unset=True)
    note = data.pop("change_note", None)
    publish = data.pop("publish", None)
    out = sub_svc.update_plan(db, admin_id, plan_id, data, note, publish=publish)
    db.commit()
    return out


@router.post("/plans/{plan_id}/publish", response_model=schemas.SubscriptionPlanOut)
def admin_publish_plan(
    plan_id: int,
    body: schemas.SubscriptionPlanPublishIn | None = None,
    db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("settings.configure_platform")),
):
    out = sub_svc.publish_plan(db, admin_id, plan_id, body.change_note if body else None)
    db.commit()
    return out


@router.post("/plans/{plan_id}/discard-draft", response_model=schemas.SubscriptionPlanOut)
def admin_discard_plan_draft(
    plan_id: int,
    db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("settings.configure_platform")),
):
    out = sub_svc.discard_plan_draft(db, admin_id, plan_id)
    db.commit()
    return out


@router.post("/plans/{plan_id}/status", response_model=schemas.SubscriptionPlanOut)
def admin_set_plan_status(
    plan_id: int,
    body: schemas.SubscriptionPlanStatusIn,
    db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("settings.configure_platform")),
):
    out = sub_svc.set_plan_status(db, admin_id, plan_id, body.status)
    db.commit()
    return out


@router.get("/plan-history", response_model=schemas.PlanHistoryResponse)
def admin_plan_history(
    db: Session = Depends(get_db),
    _admin: int = Depends(require_admin_permission("reports.view")),
    plan_id: int | None = Query(default=None, ge=1),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=100),
):
    items, total = sub_svc.plan_history(db, plan_id, page, page_size)
    return schemas.PlanHistoryResponse(items=items, page=page, page_size=page_size, total=total)


@router.post("/users/{user_id}/subscription", response_model=schemas.UserSubscriptionOut)
def admin_assign_subscription(
    user_id: int,
    body: schemas.AdminAssignSubscriptionIn,
    db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("users.suspend")),
):
    """Assign / change (upgrade, downgrade) a user's plan. Ends the user's current
    plan of that role (history kept), records an ADMIN (unpaid) payment row, audits."""
    out = sub_svc.admin_assign(db, admin_id, user_id, body.plan_code, body.reason, body.validity_days)
    db.commit()
    return out


@router.post("/users/{user_id}/poster-type", response_model=schemas.PosterTypeConvertOut)
def admin_convert_poster_type(
    user_id: int,
    body: schemas.PosterTypeConvertIn,
    db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("users.suspend")),
):
    """Owner <-> Dealer conversion (admin-only, audited, reason required).
    409 while a subscription of the current poster type is active; never
    cancels, refunds or transfers anything; listings stay with the user."""
    target = "BROKER" if body.poster_type == "DEALER" else body.poster_type
    out = capabilities_svc.convert_poster_type(db, admin_id, user_id, target, body.reason)
    db.commit()
    return out


@router.post("/subscriptions/{sub_id}/extend", response_model=schemas.UserSubscriptionOut)
def admin_extend_subscription(
    sub_id: int,
    body: schemas.AdminExtendSubscriptionIn,
    db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("users.suspend")),
):
    out = sub_svc.admin_extend(db, admin_id, sub_id, body.days, body.reason)
    db.commit()
    return out


@router.post("/subscriptions/{sub_id}/{action}", response_model=schemas.UserSubscriptionOut)
def admin_change_subscription_state(
    sub_id: int,
    action: Literal["suspend", "reactivate", "cancel"],
    body: schemas.AdminSubscriptionReasonIn | None = None,
    db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("users.suspend")),
):
    out = sub_svc.admin_set_state(db, admin_id, sub_id, action, (body.reason if body else None) or "")
    db.commit()
    return out


@router.get("/free-allowances", response_model=schemas.AdminFreeAllowancesOut)
def admin_get_free_allowances(
    db: Session = Depends(get_db),
    _admin: int = Depends(require_admin_permission("reports.view")),
):
    return free_allowances_svc.list_allowances(db)


@router.put("/free-allowances", response_model=schemas.AdminFreeAllowancesOut)
def admin_update_free_allowances(
    body: schemas.AdminFreeAllowancesUpdateIn,
    db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("settings.configure_platform")),
):
    updates: dict[str, int] = {}
    if body.owner_free_posts is not None:
        updates["OWNER"] = body.owner_free_posts
    if body.buyer_free_credits is not None:
        updates["BUYER"] = body.buyer_free_credits
    if body.dealer_free_pin_slots is not None:
        updates["BROKER"] = body.dealer_free_pin_slots
    out = free_allowances_svc.update_allowances(db, admin_id, updates, reason=body.reason)
    db.commit()
    return out


# --- Invoice template & invoice management (Module 3) ---------------------------


@router.get("/invoice-template", response_model=schemas.AdminInvoiceTemplateStateOut)
def admin_get_invoice_template(
    db: Session = Depends(get_db),
    _admin: int = Depends(require_admin_permission("reports.view")),
):
    return invoices_svc.get_template_state(db)


@router.put("/invoice-template", response_model=schemas.AdminInvoiceTemplateStateOut)
def admin_save_invoice_template(
    body: schemas.AdminInvoiceTemplateIn,
    db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("settings.configure_platform")),
):
    payload = body.model_dump()
    publish = bool(payload.pop("publish", False))
    out = invoices_svc.save_template(db, payload, admin_id, publish=publish)
    db.commit()
    return out


@router.post("/invoice-template/publish", response_model=schemas.AdminInvoiceTemplateStateOut)
def admin_publish_invoice_template(
    db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("settings.configure_platform")),
):
    out = invoices_svc.publish_template_draft(db, admin_id)
    db.commit()
    return out


@router.get("/invoices", response_model=schemas.AdminInvoiceListOut)
def admin_list_invoices(
    user_id: int | None = Query(default=None, ge=1),
    customer_name: str | None = Query(default=None, max_length=160),
    transaction_id: str | None = Query(default=None, max_length=120),
    q: str | None = Query(default=None, max_length=160),
    provider: str | None = Query(default=None, max_length=30),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),
    _admin: int = Depends(require_admin_permission("reports.view")),
):
    return invoices_svc.search_invoices(
        db,
        user_id=user_id,
        customer_name=customer_name,
        transaction_id=transaction_id,
        q=q,
        provider=provider,
        page=page,
        page_size=page_size,
    )


@router.get("/invoices/{invoice_id}", response_model=schemas.AdminInvoiceOut)
def admin_get_invoice(
    invoice_id: int,
    db: Session = Depends(get_db),
    _admin: int = Depends(require_admin_permission("reports.view")),
):
    return invoices_svc.get_invoice_detail(db, invoice_id)


@router.get("/invoices/{invoice_id}/download")
def admin_download_invoice(
    invoice_id: int,
    db: Session = Depends(get_db),
    _admin: int = Depends(require_admin_permission("reports.view")),
):
    filename, pdf_bytes = invoices_svc.render_invoice_pdf_bytes(db, invoice_id)
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/invoices/{invoice_id}/deliver", response_model=schemas.AdminInvoiceDeliveryOut)
def admin_deliver_invoice(
    invoice_id: int,
    body: schemas.AdminInvoiceDeliveryIn | None = None,
    db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("settings.configure_platform")),
):
    out = invoices_svc.deliver_invoice(
        db,
        invoice_id,
        admin_id,
        recipient_email=body.recipient_email if body else None,
    )
    db.commit()
    return out


# --- Push & Email notification management (Module 4) ----------------------------


@router.get("/notifications", response_model=schemas.AdminNotificationListOut)
def admin_list_notifications(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),
    _admin: int = Depends(require_admin_permission("notifications.view")),
):
    return admin_notif_svc.list_campaigns(db, page=page, page_size=page_size)


@router.post("/notifications", response_model=schemas.AdminNotificationCampaignOut, status_code=status.HTTP_201_CREATED)
def admin_create_notification(
    body: schemas.AdminNotificationCreateIn,
    db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("notifications.send")),
):
    out = admin_notif_svc.create_campaign(
        db,
        admin_id,
        title=body.title,
        message=body.message,
        kind=body.kind,
        target_type=body.target_type,
        target_role=body.target_role,
        user_ids=body.user_ids,
        send_push=body.send_push,
        send_email=body.send_email,
        link=body.link,
    )
    db.commit()
    return out


@router.get("/notifications/{campaign_id}", response_model=schemas.AdminNotificationCampaignOut)
def admin_get_notification(
    campaign_id: int,
    db: Session = Depends(get_db),
    _admin: int = Depends(require_admin_permission("notifications.view")),
):
    return admin_notif_svc.get_campaign(db, campaign_id)


@router.get("/notifications/{campaign_id}/deliveries", response_model=schemas.AdminNotificationDeliveryListOut)
def admin_list_notification_deliveries(
    campaign_id: int,
    channel: Literal["PUSH", "EMAIL"] | None = Query(default=None),
    status_filter: Literal["PENDING", "SENT", "DELIVERED", "FAILED"] | None = Query(default=None, alias="status"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=100),
    db: Session = Depends(get_db),
    _admin: int = Depends(require_admin_permission("notifications.view")),
):
    return admin_notif_svc.list_deliveries(
        db,
        campaign_id,
        channel=channel,
        status_filter=status_filter,
        page=page,
        page_size=page_size,
    )


@router.post("/notifications/{campaign_id}/retry", response_model=schemas.AdminNotificationRetryOut)
def admin_retry_notification_failures(
    campaign_id: int,
    body: schemas.AdminNotificationRetryIn | None = None,
    db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("notifications.send")),
):
    out = admin_notif_svc.retry_failed(
        db,
        admin_id,
        campaign_id,
        channel=body.channel if body else None,
    )
    db.commit()
    return out


@router.get("/contact-credits/pack", response_model=schemas.ContactCreditPackOut)
def admin_get_contact_credit_pack(
    db: Session = Depends(get_db),
    _admin: int = Depends(require_admin_permission("reports.view")),
):
    return credit_svc.pack_info(db)


@router.put("/contact-credits/pack", response_model=schemas.ContactCreditPackOut)
def admin_set_contact_credit_pack(
    body: schemas.ContactCreditPackIn,
    db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("settings.configure_platform")),
):
    """Set the 25-credit pack's price (paise) and whether it is on sale.
    Versioned (plan_versions) and audited. The credit count is fixed at 25."""
    out = credit_svc.set_pack_price(db, admin_id, body.price_paise, body.active, body.note)
    db.commit()
    return out


@router.get("/payments/reviews", response_model=schemas.AdminPaymentReviewsResponse)
def admin_list_payment_reviews(
    db: Session = Depends(get_db),
    _admin: int = Depends(require_admin_permission("reports.view")),
    review_status: Literal["PENDING", "RESOLVED"] | None = Query(default="PENDING"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
):
    """Verified payments flagged for manual review (no plan was granted), with
    their refund state. Read-only."""
    items, total = refund_svc.list_reviews(db, review_status, page, page_size)
    return schemas.AdminPaymentReviewsResponse(items=items, page=page, page_size=page_size, total=total)


@router.post("/payments/{payment_id}/refund", response_model=schemas.PaymentRefundOut)
async def admin_refund_payment(
    payment_id: int,
    body: schemas.PaymentRefundIn,
    db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("settings.configure_platform")),
):
    """Refund a manual-review payment in full through Razorpay (audited).
    409 when it is not awaiting review or a refund is already requested;
    502 (recorded as FAILED, retryable) when the gateway fails. PROCESSED is
    set only from the gateway's answer or its signed webhook."""
    out = await refund_svc.request_refund(db, admin_id, payment_id, body.reason)
    db.commit()
    if out["status"] == "FAILED":
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY,
                            detail={"code": "REFUND_GATEWAY_FAILED", "failure_code": out["failure_code"],
                                    "refund_id": out["id"]})
    return out


@router.get("/payments", response_model=schemas.AdminPaymentsResponse)
def admin_list_payments(
    db: Session = Depends(get_db),
    _admin: int = Depends(require_admin_permission("reports.view")),
    payment_status: Literal["INITIATED", "SUCCESS", "FAILED"] | None = Query(default=None, alias="status"),
    user_id: int | None = Query(default=None, ge=1),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
):
    items, total = admin_svc.list_payments(db, page, page_size, payment_status=payment_status, user_id=user_id)
    return schemas.AdminPaymentsResponse(items=items, page=page, page_size=page_size, total=total)


@router.get("/enquiries/{enquiry_id}", response_model=schemas.AdminEnquiryDetailOut)
def admin_get_enquiry(
    enquiry_id: int, db: Session = Depends(get_db),
    _admin: int = Depends(require_admin_permission("enquiries.view")),
):
    return admin_svc.get_enquiry(db, enquiry_id)


# --- audit log --------------------------------------------------------------------

@router.get("/audit-logs", response_model=schemas.AdminAuditLogsResponse)
def admin_audit_logs(
    db: Session = Depends(get_db),
    _admin: int = Depends(require_admin_permission("settings.view_audit_logs")),
    action: str | None = Query(default=None, max_length=100),
    entity: str | None = Query(default=None, max_length=50),
    entity_prefix: str | None = Query(default=None, max_length=50),
    actor_user_id: int | None = Query(default=None, ge=1),
    q: str | None = Query(default=None, max_length=100),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
):
    items, total = admin_svc.list_audit_logs(
        db,
        page,
        page_size,
        action=action,
        entity=entity,
        actor_user_id=actor_user_id,
        q=q,
        entity_prefix=entity_prefix,
    )
    return schemas.AdminAuditLogsResponse(items=items, page=page, page_size=page_size, total=total)


# --- email delivery (Phase 3) -----------------------------------------------------------

@router.get("/email-deliveries", response_model=schemas.AdminEmailDeliveriesResponse)
def admin_email_deliveries(
    db: Session = Depends(get_db),
    _admin: int = Depends(require_admin_permission("settings.view_audit_logs")),
    status_filter: schemas.EmailOutboxStatus | None = Query(default=None, alias="status"),
    category: schemas.EmailCategory | None = Query(default=None),
    user_id: int | None = Query(default=None, ge=1),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
):
    """Read-only delivery records: status, category, recipient account (id +
    masked address), created/sent/failed times, attempts and failure kind.
    Never an email body, a verification code or provider credentials."""
    items, total = email_svc.admin_list(
        db, page, page_size, status_filter=status_filter, category=category, user_id=user_id)
    return schemas.AdminEmailDeliveriesResponse(items=items, page=page, page_size=page_size, total=total)


@router.post("/email-test", response_model=schemas.AdminEmailTestOut)
def admin_email_test(
    admin_id: int = Depends(require_admin_permission("settings.configure_platform")),
    db: Session = Depends(get_db),
):
    """Protected SMTP live verification: tests TLS/auth and sends one branded
    test email strictly to the configured RESTAMP_SMTP_TEST_RECIPIENT."""
    try:
        out = email_prov_svc.send_test_email()
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except email_prov_svc.EmailSendError as exc:
        if exc.kind == "config":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="SMTP delivery is not configured or SMTP authentication/configuration failed.",
            )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"SMTP relay failed ({exc.kind}). Check server email logs.",
        )
    admin_svc.record_audit(
        db,
        admin_id,
        "ADMIN_SMTP_TEST",
        "email_provider",
        None,
        {"status": out["status"], "recipient": out["recipient"], "security": out["security"]},
    )
    db.commit()
    return schemas.AdminEmailTestOut(**out)


# --- push delivery (Phase 4) ------------------------------------------------------------

@router.get("/push-deliveries", response_model=schemas.AdminPushDeliveriesResponse)
def admin_push_deliveries(
    db: Session = Depends(get_db),
    _admin: int = Depends(require_admin_permission("settings.view_audit_logs")),
    status_filter: schemas.PushOutboxStatus | None = Query(default=None, alias="status"),
    category: schemas.PushCategory | None = Query(default=None),
    user_id: int | None = Query(default=None, ge=1),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
):
    """Read-only delivery records: status, category, recipient account (id;
    a device token NEVER leaves the server — not even masked in this list),
    created/sent/failed times, attempts and the failure kind. Never a message
    body or provider credentials."""
    items, total = push_svc.admin_list(
        db, page, page_size, status_filter=status_filter, category=category, user_id=user_id)
    return schemas.AdminPushDeliveriesResponse(items=items, page=page, page_size=page_size, total=total)


# --- staff --------------------------------------------------------------------------

@router.get("/staff", response_model=schemas.AdminStaffResponse)
def admin_list_staff(db: Session = Depends(get_db), _admin: int = Depends(require_admin_permission("settings.manage_team"))):
    items = admin_svc.list_staff(db)
    return schemas.AdminStaffResponse(items=items, total=len(items))


@router.post("/staff", response_model=schemas.AdminStaffRow, status_code=201)
def admin_grant_staff(
    body: schemas.AdminStaffGrantIn,
    db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("settings.manage_team")),
):
    """Make an existing, active user an admin with an explicit role. 409 when
    already an admin. Optionally provision dedicated admin login credentials."""
    row = admin_svc.grant_staff(db, admin_id, body.user_id, body.admin_role)
    if (body.username is None) != (body.password is None):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Provide both username and password, or omit both.",
        )
    if body.username is not None and body.password is not None:
        admin_auth_svc.set_admin_credentials(
            db,
            actor_admin_id=admin_id,
            target_user_id=body.user_id,
            username=body.username,
            password=body.password,
            audit_action="ADMIN_STAFF_CREDENTIALS_SET",
        )
    db.commit()
    return row


@router.post("/staff/{user_id}/credentials", status_code=204)
def admin_set_staff_credentials(
    user_id: int,
    body: schemas.AdminStaffCredentialsIn,
    db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("settings.manage_team")),
):
    """Provision or reset dedicated login credentials for an existing admin staff account."""
    admin_auth_svc.set_admin_credentials(
        db,
        actor_admin_id=admin_id,
        target_user_id=user_id,
        username=body.username,
        password=body.password,
        audit_action="ADMIN_STAFF_CREDENTIALS_SET",
    )
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.patch("/staff/{user_id}", response_model=schemas.AdminStaffRow)
def admin_change_staff_role(
    user_id: int,
    body: schemas.AdminStaffRoleIn,
    db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("settings.manage_team")),
):
    row = admin_svc.change_staff_role(db, admin_id, user_id, body.admin_role)
    db.commit()
    return row


@router.delete("/staff/{user_id}", status_code=204)
def admin_revoke_staff(
    user_id: int,
    db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("settings.manage_team")),
):
    admin_svc.revoke_staff(db, admin_id, user_id)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- agent localities (catalog + per-agent coverage) ---------------------------------
# Disabling a locality only stops NEW selection: agents who already cover it
# keep it until their plan expires. Assignments always respect the agent's
# purchased plan limit; no payment, subscription or expiry is ever changed.
# TEMPORARILY DISABLED — Chennai area seeding paused: every endpoint below
# answers 404 unless the area-seeding flag is on (never in production).


def _area_seeding_on() -> None:
    if not area_seeding_enabled():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")


@router.get(
    "/agent-localities", response_model=schemas.AdminAgentLocalitiesResponse,
    dependencies=[Depends(_area_seeding_on)],
)
def admin_list_agent_localities(
    db: Session = Depends(get_db),
    _admin: int = Depends(require_admin_permission("users.view")),
    q: str | None = Query(default=None, max_length=255),
    enabled: bool | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
):
    items, total = locality_svc.list_catalog(db, q=q, enabled=enabled, page=page, page_size=page_size)
    return schemas.AdminAgentLocalitiesResponse(items=items, page=page, page_size=page_size, total=total)


@router.patch(
    "/agent-localities/{locality_id}", response_model=schemas.AdminAgentLocalityOut,
    dependencies=[Depends(_area_seeding_on)],
)
def admin_set_agent_locality(
    locality_id: int,
    body: schemas.AdminAgentLocalityUpdateIn,
    db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("settings.configure_platform")),
):
    """Enable/disable a locality for new agent selection (audited on change)."""
    out = locality_svc.set_agent_enabled(db, admin_id, locality_id, body.agent_enabled, body.reason)
    db.commit()
    return out


@router.get(
    "/agents/{user_id}/localities", response_model=schemas.AdminAgentCoverageOut,
    dependencies=[Depends(_area_seeding_on)],
)
def admin_get_agent_localities(
    user_id: int,
    db: Session = Depends(get_db),
    _admin: int = Depends(require_admin_permission("users.view")),
):
    return agent_plan_svc.admin_coverage(db, user_id)


@router.post(
    "/agents/{user_id}/localities", response_model=schemas.AdminAgentAssignOut,
    dependencies=[Depends(_area_seeding_on)],
)
def admin_assign_agent_localities(
    user_id: int,
    body: schemas.AdminAgentAssignIn,
    db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("settings.configure_platform")),
):
    """Assign localities under the agent's ACTIVE plan and its limit (409
    without a plan, 422 over the limit / nothing usable). Audited."""
    result = agent_plan_svc.add_localities(db, user_id, body.localities, actor_id=admin_id)
    db.commit()
    out = agent_plan_svc.admin_coverage(db, user_id)
    out.update({k: result[k] for k in ("added_localities", "unmatched_localities", "unavailable_localities")})
    return out


@router.delete(
    "/agents/{user_id}/localities/{locality_id}", status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(_area_seeding_on)],
)
def admin_revoke_agent_locality(
    user_id: int,
    locality_id: int,
    db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("settings.configure_platform")),
):
    """Remove one place from an agent's coverage. History is kept (REVOKED);
    the plan, payment and expiry are untouched. Audited."""
    agent_plan_svc.revoke_locality(db, admin_id, user_id, locality_id, None)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---- Agent Location Master (individual additions only; bulk import is
# deliberately not offered) ---------------------------------------------------
from pydantic import BaseModel, Field  # noqa: E402
from fastapi import Header  # noqa: E402

from ..services import location_master as location_master_svc  # noqa: E402


class LocationMasterAddIn(BaseModel):
    locality_name: str = Field(..., max_length=255)
    pincode: str = Field(..., max_length=20)
    zone: str | None = Field(default=None, max_length=40)
    state: str | None = Field(default="Tamil Nadu", max_length=100)
    district: str | None = Field(default="Chennai", max_length=100)
    city: str | None = Field(default=None, max_length=100)


@router.get("/location-master")
def admin_list_location_master(
    db: Session = Depends(get_db),
    _admin: int = Depends(require_admin_permission("users.view")),
    q: str | None = Query(default=None, max_length=255),
    zone: Literal["North Chennai", "Central Chennai", "South Chennai"] | None = Query(default=None),
    district: str | None = Query(default=None, max_length=100),
    verification_status: Literal["UNVERIFIED", "VERIFIED", "REJECTED"] | None = Query(default=None),
    pincode: str | None = Query(default=None, max_length=6, pattern=r"^\d{1,6}$"),
    include_archived: bool = Query(default=False),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
):
    """Individual locality records (Sheet 1), searchable by name, PIN, zone, district."""
    return location_master_svc.list_records(
        db,
        q=q,
        zone=zone,
        pincode=pincode,
        page=page,
        page_size=page_size,
        include_archived=include_archived,
        district=district,
        verification_status=verification_status,
    )


@router.get("/location-master/groups")
def admin_list_location_groups(
    db: Session = Depends(get_db),
    _admin: int = Depends(require_admin_permission("users.view")),
    q: str | None = Query(default=None, max_length=255),
    zone: Literal["North Chennai", "Central Chennai", "South Chennai"] | None = Query(default=None),
    district: str | None = Query(default=None, max_length=100),
):
    """All agent location groups (including unverified/inactive) for Admin review."""
    return location_master_svc.list_groups(db, q=q, zone=zone, district=district, admin=True)


@router.get("/location-master/status")
def admin_location_master_status(
    db: Session = Depends(get_db),
    _admin: int = Depends(require_admin_permission("users.view")),
):
    """Committed / published versions, pending publications, block state."""
    return location_master_svc.status_summary(db)


@router.post("/location-master", status_code=status.HTTP_201_CREATED)
def admin_add_location(
    body: LocationMasterAddIn,
    response: Response,
    db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("settings.configure_platform")),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=64),
):
    """Add ONE locality: appended to the original master, its PIN-code group
    updated (or created), the workbook republished. Success is returned only
    after the workbook is published; a replayed Idempotency-Key returns the
    original result (200)."""
    result = location_master_svc.add_locality(
        db,
        admin_id,
        body.locality_name,
        body.pincode,
        body.zone,
        idempotency_key,
        state=body.state,
        district=body.district,
        city=body.city,
    )
    if result.get("replayed"):
        response.status_code = status.HTTP_200_OK
    return result


class LocationImportRowIn(BaseModel):
    locality_name: str = Field(..., max_length=255)
    pincode: str = Field(..., max_length=20)
    district: str = Field(..., max_length=100)
    city: str | None = Field(default=None, max_length=100)
    state: str | None = Field(default="Tamil Nadu", max_length=100)
    zone: str | None = Field(default=None, max_length=40)
    latitude: float | None = None
    longitude: float | None = None


class LocationImportIn(BaseModel):
    rows: list[LocationImportRowIn] = Field(..., min_length=1, max_length=500)


@router.post("/location-master/import-preview")
def admin_preview_location_import(
    body: LocationImportIn,
    db: Session = Depends(get_db),
    _admin: int = Depends(require_admin_permission("settings.configure_platform")),
):
    """Preview candidate Tamil Nadu locations without writing to DB."""
    return location_master_svc.preview_import(db, [r.model_dump() for r in body.rows])


@router.post("/location-master/import", status_code=status.HTTP_201_CREATED)
def admin_import_locations(
    body: LocationImportIn,
    db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("settings.configure_platform")),
):
    """Import valid rows as UNVERIFIED and unpublished for Admin review."""
    return location_master_svc.import_records(db, admin_id, [r.model_dump() for r in body.rows])


class LocationVerifyIn(BaseModel):
    approved: bool = True


@router.post("/location-master/{record_id}/verify")
def admin_verify_location_record(
    record_id: int,
    body: LocationVerifyIn,
    db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("settings.configure_platform")),
):
    """Approve or reject an imported/unverified location record."""
    return location_master_svc.verify_record(db, admin_id, record_id, approved=body.approved)


class LocationGroupCoordinatesIn(BaseModel):
    latitude: float = Field(..., ge=-90, le=90)
    longitude: float = Field(..., ge=-180, le=180)
    coordinate_source: Literal["VERIFIED_ADMIN", "GEOCODED_CENTROID", "APPROXIMATE"] = "VERIFIED_ADMIN"


@router.patch("/location-master/groups/{group_id}/coordinates")
def admin_update_location_group_coordinates(
    group_id: int,
    body: LocationGroupCoordinatesIn,
    db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("settings.configure_platform")),
):
    """Add or update verified coordinates on a Dealer PIN group (markers only)."""
    return location_master_svc.set_group_coordinates(
        db,
        admin_id,
        group_id,
        latitude=body.latitude,
        longitude=body.longitude,
        coordinate_source=body.coordinate_source,
    )


@router.post("/location-master/publish")
def admin_publish_location_master(
    db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("settings.configure_platform")),
):
    """Publish verified location groups to the live workbook and dealer catalogue."""
    return location_master_svc.publish_approved(db, admin_id)


class LocationMasterUpdateIn(BaseModel):
    locality_name: str | None = Field(default=None, max_length=255)
    pincode: str | None = Field(default=None, max_length=20)
    zone: str | None = Field(default=None, max_length=40)


@router.patch("/location-master/{record_id}")
def admin_update_location_record(
    record_id: int,
    body: LocationMasterUpdateIn,
    db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("settings.configure_platform")),
):
    """Edit a locality record's name, PIN code (moving between groups), and/or
    region. Preserves existing agent grants, audits and republishes."""
    return location_master_svc.update_locality(
        db,
        admin_id,
        record_id,
        locality_name=body.locality_name,
        pincode=body.pincode,
        zone=body.zone,
    )


@router.delete("/location-master/{record_id}")
def admin_archive_location_record(
    record_id: int,
    db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("settings.configure_platform")),
):
    """Soft-archive a locality record and recalculate its PIN group. Preserves
    existing agent grants, audits and republishes."""
    return location_master_svc.archive_locality(db, admin_id, record_id)


class LocationGroupUpdateIn(BaseModel):
    primary_name: str | None = Field(default=None, max_length=255)
    zone: str | None = Field(default=None, max_length=40)


@router.patch("/location-master/groups/{group_id}")
def admin_update_location_group(
    group_id: int,
    body: LocationGroupUpdateIn,
    db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("settings.configure_platform")),
):
    """Edit a PIN group's primary name and/or zone (the PIN code and the
    original locality records never change). Audited and republished only
    when something actually changes; a repeat returns changed=false."""
    return location_master_svc.update_group(db, admin_id, group_id, primary_name=body.primary_name, zone=body.zone)


@router.post("/location-master/groups/{group_id}/activate")
def admin_activate_location_group(
    group_id: int,
    db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("settings.configure_platform")),
):
    """Offer the group to agents again. Idempotent (no audit on a repeat)."""
    return location_master_svc.set_group_active(db, admin_id, group_id, True)


@router.post("/location-master/groups/{group_id}/deactivate")
def admin_deactivate_location_group(
    group_id: int,
    db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("settings.configure_platform")),
):
    """Hide the group from agent options and NEW plan / trial grants. Existing
    agent coverage, subscriptions and records are kept. Idempotent."""
    return location_master_svc.set_group_active(db, admin_id, group_id, False)


class AgentPinPricingUpdateIn(BaseModel):
    price_per_pin_paise: int = Field(..., ge=100, le=10_000_000)
    note: str | None = Field(default=None, max_length=500)
    publish: bool = True


class AgentPinPricingPublishIn(BaseModel):
    note: str | None = Field(default=None, max_length=500)


@router.get("/agent-pricing")
def admin_get_agent_pricing(
    db: Session = Depends(get_db),
    _admin: int = Depends(require_admin_permission("reports.view")),
):
    """View current published and draft per-PIN prices (30-day and 60-day)."""
    return {"currency": "INR", "items": agent_pricing_svc.list_pricing(db, include_draft=True)}


@router.put("/agent-pricing/{duration_days}")
@router.patch("/agent-pricing/{duration_days}")
def admin_update_agent_pricing(
    duration_days: int,
    body: AgentPinPricingUpdateIn,
    db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("settings.configure_platform")),
):
    """Save draft or publish per-PIN price for 30 or 60 days."""
    out = agent_pricing_svc.update_price(
        db,
        admin_id,
        duration_days,
        body.price_per_pin_paise,
        note=body.note,
        publish=body.publish,
    )
    db.commit()
    return out


@router.post("/agent-pricing/{duration_days}/publish")
def admin_publish_agent_pricing(
    duration_days: int,
    body: AgentPinPricingPublishIn | None = None,
    db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("settings.configure_platform")),
):
    """Publish staged draft per-PIN price for 30 or 60 days."""
    out = agent_pricing_svc.publish_price(
        db,
        admin_id,
        duration_days,
        note=body.note if body else None,
    )
    db.commit()
    return out


@router.post("/agent-pricing/{duration_days}/discard-draft")
def admin_discard_agent_pricing_draft(
    duration_days: int,
    db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("settings.configure_platform")),
):
    """Discard staged draft per-PIN price for 30 or 60 days."""
    out = agent_pricing_svc.discard_draft(db, admin_id, duration_days)
    db.commit()
    return out


# ------------------------------------------- dealer district coverage ---
# Admin chooses states and districts ONLY; every verified, published PIN in a
# live district is included automatically (services/dealer_coverage.py).
# There is intentionally no endpoint that selects or deselects a PIN.
from ..services import dealer_coverage as coverage_svc  # noqa: E402


class CoverageDistrictIn(BaseModel):
    state_id: int = Field(ge=1)
    district: str = Field(min_length=1, max_length=100)


class CoverageSelectionIn(BaseModel):
    state_ids: list[int] = Field(default_factory=list, max_length=100)
    districts: list[CoverageDistrictIn] = Field(default_factory=list, max_length=coverage_svc.MAX_SELECTION)


@router.get("/dealer-coverage")
def admin_dealer_coverage(
    db: Session = Depends(get_db),
    _admin: int = Depends(require_admin_permission("users.view")),
):
    """Selected (draft) and live states/districts with automatic PIN counts."""
    return coverage_svc.overview(db)


@router.get("/dealer-coverage/states")
def admin_dealer_coverage_states(
    db: Session = Depends(get_db),
    _admin: int = Depends(require_admin_permission("users.view")),
    q: str | None = Query(default=None, max_length=100),
):
    return {"items": coverage_svc.admin_states(db, q)}


@router.get("/dealer-coverage/states/{state_id}/districts")
def admin_dealer_coverage_districts(
    state_id: int,
    db: Session = Depends(get_db),
    _admin: int = Depends(require_admin_permission("users.view")),
    q: str | None = Query(default=None, max_length=100),
):
    """Districts of ONE state with eligible PIN, verified locality, pending
    and rejected record counts (all computed from the backend catalogue)."""
    return coverage_svc.admin_districts(db, state_id, q)


@router.get("/dealer-coverage/districts")
def admin_dealer_coverage_districts_multi(
    db: Session = Depends(get_db),
    _admin: int = Depends(require_admin_permission("users.view")),
    state_ids: str = Query(min_length=1, max_length=600, pattern=r"^\d+(,\d+)*$"),
    q: str | None = Query(default=None, max_length=100),
):
    """Districts of every selected state in ONE list, each with its parent state."""
    return coverage_svc.admin_districts_multi(db, [int(x) for x in state_ids.split(",")], q)


@router.get("/dealer-coverage/states/{state_id}/areas")
def admin_dealer_coverage_areas(
    state_id: int,
    district: str = Query(min_length=1, max_length=100),
    db: Session = Depends(get_db),
    _admin: int = Depends(require_admin_permission("users.view")),
):
    """Areas of one district: ELIGIBLE, PENDING, REJECTED, UNPUBLISHED, INACTIVE_PIN."""
    return coverage_svc.admin_areas(db, state_id, district)


@router.put("/dealer-coverage/selection")
def admin_save_dealer_coverage(
    body: CoverageSelectionIn,
    db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("settings.configure_platform")),
):
    """Save the draft selection (states + districts). Not live until publish."""
    out = coverage_svc.save_selection(db, admin_id, body.state_ids, [d.model_dump() for d in body.districts])
    db.commit()
    return out


@router.post("/dealer-coverage/publish")
def admin_publish_dealer_coverage(
    db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("settings.configure_platform")),
):
    out = coverage_svc.publish(db, admin_id)
    db.commit()
    return out


@router.post("/dealer-coverage/states/{state_id}/activate")
def admin_activate_coverage_state(
    state_id: int, db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("settings.configure_platform")),
):
    out = coverage_svc.set_state_active(db, admin_id, state_id, True)
    db.commit()
    return out


@router.post("/dealer-coverage/states/{state_id}/deactivate")
def admin_deactivate_coverage_state(
    state_id: int, db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("settings.configure_platform")),
):
    """Immediate: blocks NEW purchases in every district of the state.
    Existing Dealer subscriptions stay valid until their own expiry."""
    out = coverage_svc.set_state_active(db, admin_id, state_id, False)
    db.commit()
    return out


@router.post("/dealer-coverage/districts/{district_id}/activate")
def admin_activate_coverage_district(
    district_id: int, db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("settings.configure_platform")),
):
    out = coverage_svc.set_district_active(db, admin_id, district_id, True)
    db.commit()
    return out


@router.post("/dealer-coverage/districts/{district_id}/deactivate")
def admin_deactivate_coverage_district(
    district_id: int, db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("settings.configure_platform")),
):
    """Immediate: no NEW purchase in this district; bought PINs run to expiry."""
    out = coverage_svc.set_district_active(db, admin_id, district_id, False)
    db.commit()
    return out


class DistrictMasterRowIn(BaseModel):
    state: str = Field(min_length=1, max_length=100)
    district: str = Field(min_length=1, max_length=100)
    lgd_code: str | None = Field(default=None, max_length=20)


class DistrictMasterImportIn(BaseModel):
    rows: list[DistrictMasterRowIn] = Field(min_length=1, max_length=1000)


@router.post("/dealer-coverage/district-master")
def admin_import_district_master(
    body: DistrictMasterImportIn,
    db: Session = Depends(get_db),
    admin_id: int = Depends(require_admin_permission("settings.configure_platform")),
):
    """Add districts to the India district master from an authoritative list
    (additive; existing districts skipped; unknown states reported)."""
    out = coverage_svc.import_district_master(db, [r.model_dump() for r in body.rows], source="ADMIN")
    from ..models import AuditLog
    from datetime import datetime, timezone

    db.add(AuditLog(user_id=admin_id, action="DISTRICT_MASTER_IMPORT", entity="district_master",
                    before_json=None, after_json={"added": out["added"], "errors": len(out["errors"])},
                    created_at=datetime.now(timezone.utc).replace(tzinfo=None)))
    db.commit()
    return out
