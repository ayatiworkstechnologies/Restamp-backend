#!/usr/bin/env python3
"""Safe, idempotent dual-role & free-plan reconciliation script.

DRY-RUN BY DEFAULT — reads database state only and never modifies records
unless `--apply` is explicitly supplied. Never prints emails, phones, names,
OTPs, tokens, or credentials.

Usage (dry-run, read-only):
    python scripts/reconcile_dual_roles.py --dry-run
    python scripts/reconcile_dual_roles.py            # also dry-run

Rules enforced when reconciling:
  - Never overwrite an existing paid subscription.
  - Never reset consumed credits or listing usage.
  - Never duplicate `user_roles` or `subscriptions` rows.
  - Never reactivate a previously consumed/expired/cancelled one-time free plan.
  - Preserve the user's valid active role (default to BUYER only when unset).
  - Recognize legacy `user_roles.source == "REGISTRATION"` rows safely.
  - Flag orphaned/suspended/BROKER-only/conflicting accounts for manual review.
"""
from __future__ import annotations

import argparse
import os
import sys
from dataclasses import asdict, dataclass, field
from typing import Any

from fastapi import HTTPException
from sqlalchemy.orm import Session

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.config import _is_local_database_url, settings  # noqa: E402
from app.db import SessionLocal  # noqa: E402
from app.models import (  # noqa: E402
    AuthIdentity,
    Plan,
    Subscription,
    User,
    UserCurrentRole,
    UserRole,
)
from app.services import subscriptions as sub_svc  # noqa: E402
from app.services import users_roles  # noqa: E402


@dataclass
class UserReconciliationResult:
    anon_id: str
    user_id: int
    eligible: bool = False
    missing_buyer_role: bool = False
    missing_owner_role: bool = False
    missing_buyer_free_sub: bool = False
    missing_owner_free_sub: bool = False
    blocked_by_prior_free_usage: bool = False
    has_paid_subscription: bool = False
    legacy_registration_source: bool = False
    requires_manual_review: bool = False
    review_reasons: list[str] = field(default_factory=list)
    actions_planned: list[str] = field(default_factory=list)
    actions_applied: list[str] = field(default_factory=list)


@dataclass
class ReconciliationSummary:
    total_users: int = 0
    eligible_users: int = 0
    missing_buyer_roles: int = 0
    missing_owner_roles: int = 0
    missing_buyer_free_subscriptions: int = 0
    missing_owner_free_subscriptions: int = 0
    blocked_by_prior_free_usage: int = 0
    accounts_with_paid_subscriptions: int = 0
    legacy_registration_source_only: int = 0
    accounts_requiring_manual_review: int = 0
    applied: bool = False
    details: list[UserReconciliationResult] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        return d


def _has_active_paid(db: Session, user_id: int, role: str) -> bool:
    cur = sub_svc.current(db, user_id, role)
    if cur is None:
        return False
    sub, plan = cur
    terms = sub_svc.sub_terms(sub, plan)
    if terms["price_paise"] <= 0:
        return False
    from app.models import Payment

    pay = db.get(Payment, sub.payment_id) if sub.payment_id else None
    return pay is not None and pay.provider not in sub_svc.UNPAID_PROVIDERS


def _has_active_buyer_free(db: Session, user_id: int) -> bool:
    t = sub_svc.now()
    return (
        db.query(Subscription.id)
        .join(Plan, Plan.id == Subscription.plan_id)
        .filter(
            Subscription.user_id == user_id,
            Subscription.status == "ACTIVE",
            Plan.code == sub_svc.BUYER_FREE_CODE,
            Subscription.suspended_at.is_(None),
            (Subscription.end_date.is_(None)) | (Subscription.end_date > t),
        )
        .first()
        is not None
    )


def _has_suspended_sub(db: Session, user_id: int, role: str) -> bool:
    return (
        db.query(Subscription.id)
        .join(Plan, Plan.id == Subscription.plan_id)
        .filter(
            Subscription.user_id == user_id,
            Plan.role == role,
            Subscription.status == "ACTIVE",
            Subscription.suspended_at.isnot(None),
        )
        .first()
        is not None
    )


def _has_prior_owner_free_block(db: Session, user_id: int) -> tuple[bool, str | None]:
    plan = db.query(Plan).filter(Plan.code == sub_svc.OWNER_FREE_CODE).first()
    if plan is None:
        return False, None
    prior = (
        db.query(Subscription.status, Subscription.suspended_at)
        .filter(Subscription.user_id == user_id, Subscription.plan_id == plan.id)
        .order_by(Subscription.id.desc())
        .first()
    )
    if prior is not None:
        if prior.status == "ACTIVE" and prior.suspended_at is None:
            return False, None
        status_label = (
            "SUSPENDED"
            if prior.status == "ACTIVE" and prior.suspended_at is not None
            else str(prior.status)
        )
        return True, status_label
    free_limit = sub_svc.owner_free_limit(db)
    if free_limit > 0 and sub_svc.free_owner_listing_count(db, user_id) >= free_limit:
        return True, "ALLOWANCE_EXHAUSTED"
    return False, None


def inspect_and_reconcile_user(
    db: Session,
    user: User,
    anon_id: str,
    *,
    apply: bool = False,
) -> UserReconciliationResult:
    res = UserReconciliationResult(anon_id=anon_id, user_id=int(user.id))

    if user.status != "active":
        res.requires_manual_review = True
        res.review_reasons.append(f"user_status:{user.status}")
        return res

    ident_count = db.query(AuthIdentity.id).filter(AuthIdentity.user_id == user.id).count()
    if ident_count == 0:
        res.requires_manual_review = True
        res.review_reasons.append("orphaned_no_auth_identities")
        return res

    if user.poster_type == "BROKER":
        res.requires_manual_review = True
        res.review_reasons.append("broker_poster_type")
        return res

    res.eligible = True
    buyer_paid = _has_active_paid(db, user.id, "BUYER")
    owner_paid = _has_active_paid(db, user.id, "OWNER")
    res.has_paid_subscription = buyer_paid or owner_paid

    raw_roles = (
        db.query(UserRole.role, UserRole.source)
        .filter(UserRole.user_id == user.id)
        .all()
    )
    has_legacy_reg = any(src == "REGISTRATION" for _, src in raw_roles)
    has_non_legacy = any(src != "REGISTRATION" for _, src in raw_roles)
    res.legacy_registration_source = has_legacy_reg and not has_non_legacy

    avail = users_roles.get_available_roles(db, user.id)
    if "BUYER" not in avail:
        res.missing_buyer_role = True
        res.actions_planned.append("grant_role:BUYER")
    if "OWNER" not in avail:
        res.missing_owner_role = True
        res.actions_planned.append("grant_role:OWNER")

    if _has_suspended_sub(db, user.id, "BUYER"):
        res.requires_manual_review = True
        res.review_reasons.append("suspended_buyer_subscription")
    if _has_suspended_sub(db, user.id, "OWNER"):
        res.requires_manual_review = True
        res.review_reasons.append("suspended_owner_subscription")

    buyer_cur = sub_svc.current(db, user.id, "BUYER")
    buyer_has_free = _has_active_buyer_free(db, user.id)
    if buyer_cur is None and not buyer_has_free and not buyer_paid and not _has_suspended_sub(db, user.id, "BUYER"):
        res.missing_buyer_free_sub = True
        res.actions_planned.append(f"activate_free:{sub_svc.BUYER_FREE_CODE}")

    owner_cur = sub_svc.current(db, user.id, "OWNER")
    if owner_cur is None and not owner_paid and not _has_suspended_sub(db, user.id, "OWNER"):
        blocked, block_reason = _has_prior_owner_free_block(db, user.id)
        if blocked:
            res.blocked_by_prior_free_usage = True
            res.review_reasons.append(f"owner_free_blocked:{block_reason}")
        else:
            res.missing_owner_free_sub = True
            res.actions_planned.append(f"activate_free:{sub_svc.OWNER_FREE_CODE}")

    cur_role_row = db.get(UserCurrentRole, user.id)
    if cur_role_row is None or cur_role_row.role not in ("BUYER", "OWNER", "BROKER"):
        res.actions_planned.append("set_default_current_role:BUYER")

    if not apply:
        return res

    # Apply mode (only invoked when explicitly requested; never alters paid subs or active valid roles)
    if res.missing_buyer_role:
        users_roles.grant_role(db, user.id, "BUYER", source="RECONCILE_BACKFILL")
        res.actions_applied.append("grant_role:BUYER")
    if res.missing_owner_role:
        users_roles.grant_role(db, user.id, "OWNER", source="RECONCILE_BACKFILL")
        res.actions_applied.append("grant_role:OWNER")
    if user.poster_type is None:
        user.poster_type = "OWNER"
        db.flush()

    if res.missing_buyer_free_sub:
        sp = db.begin_nested()
        try:
            sub_svc.activate_free_plan(db, user.id, "BUYER", switch_current_role=False)
            sp.commit()
            res.actions_applied.append(f"activate_free:{sub_svc.BUYER_FREE_CODE}")
        except HTTPException as exc:
            sp.rollback()
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            res.requires_manual_review = True
            res.review_reasons.append(f"buyer_activate_skipped:{detail.get('code', exc.status_code)}")

    if res.missing_owner_free_sub:
        sp = db.begin_nested()
        try:
            sub_svc.activate_free_plan(db, user.id, "OWNER", switch_current_role=False)
            sp.commit()
            res.actions_applied.append(f"activate_free:{sub_svc.OWNER_FREE_CODE}")
        except HTTPException as exc:
            sp.rollback()
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            res.requires_manual_review = True
            res.review_reasons.append(f"owner_activate_skipped:{detail.get('code', exc.status_code)}")

    cur_role_row = db.get(UserCurrentRole, user.id)
    if cur_role_row is None or cur_role_row.role not in ("BUYER", "OWNER", "BROKER"):
        users_roles.set_current_role(db, user.id, "BUYER")
        res.actions_applied.append("set_default_current_role:BUYER")

    return res


def run_reconciliation(db: Session, *, apply: bool = False) -> ReconciliationSummary:
    summary = ReconciliationSummary(applied=apply)
    users = db.query(User).order_by(User.id.asc()).all()
    summary.total_users = len(users)
    for idx, user in enumerate(users, 1):
        anon_id = f"U{idx}"
        item = inspect_and_reconcile_user(db, user, anon_id, apply=apply)
        summary.details.append(item)
        if item.eligible:
            summary.eligible_users += 1
        if item.missing_buyer_role:
            summary.missing_buyer_roles += 1
        if item.missing_owner_role:
            summary.missing_owner_roles += 1
        if item.missing_buyer_free_sub:
            summary.missing_buyer_free_subscriptions += 1
        if item.missing_owner_free_sub:
            summary.missing_owner_free_subscriptions += 1
        if item.blocked_by_prior_free_usage:
            summary.blocked_by_prior_free_usage += 1
        if item.has_paid_subscription:
            summary.accounts_with_paid_subscriptions += 1
        if item.legacy_registration_source:
            summary.legacy_registration_source_only += 1
        if item.requires_manual_review:
            summary.accounts_requiring_manual_review += 1
    return summary


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Dry-run reconciliation for dual-role & free subscriptions.")
    ap.add_argument("--dry-run", action="store_true", default=True, help="Report only; make zero DB changes (default).")
    ap.add_argument("--apply", action="store_true", help="Apply missing roles and eligible free plans (NOT allowed without explicit approval).")
    ap.add_argument("--allow-production", action="store_true", help="Explicit guard required before --apply on a non-local DB.")
    args = ap.parse_args(argv)

    do_apply = bool(args.apply)
    if do_apply and not _is_local_database_url(settings.DATABASE_URL) and not args.allow_production:
        print("Refusing --apply on non-local database without --allow-production.")
        return 2

    db = SessionLocal()
    try:
        summary = run_reconciliation(db, apply=do_apply)
        if do_apply:
            db.commit()
        print(f"MODE: {'APPLY' if do_apply else 'DRY-RUN (read-only)'}")
        print(f"total_users: {summary.total_users}")
        print(f"eligible_users: {summary.eligible_users}")
        print(f"missing_buyer_roles: {summary.missing_buyer_roles}")
        print(f"missing_owner_roles: {summary.missing_owner_roles}")
        print(f"missing_buyer_free_subscriptions: {summary.missing_buyer_free_subscriptions}")
        print(f"missing_owner_free_subscriptions: {summary.missing_owner_free_subscriptions}")
        print(f"blocked_by_prior_free_usage: {summary.blocked_by_prior_free_usage}")
        print(f"accounts_with_paid_subscriptions: {summary.accounts_with_paid_subscriptions}")
        print(f"legacy_registration_source_only: {summary.legacy_registration_source_only}")
        print(f"accounts_requiring_manual_review: {summary.accounts_requiring_manual_review}")
        for d in summary.details:
            if d.actions_planned or d.requires_manual_review or d.blocked_by_prior_free_usage or d.legacy_registration_source:
                print(
                    f"  {d.anon_id}: eligible={d.eligible} paid={d.has_paid_subscription} "
                    f"legacy_reg={d.legacy_registration_source} review={d.requires_manual_review} "
                    f"planned={d.actions_planned} reasons={d.review_reasons}"
                )
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
