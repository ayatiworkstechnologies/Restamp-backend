"""Admin push and email notification campaign service (Module 4)."""
from __future__ import annotations

from datetime import datetime, timezone

from fastapi import HTTPException, status
from sqlalchemy import func
from sqlalchemy.orm import Session

from ..models import (
    AdminNotificationCampaign,
    AdminNotificationDelivery,
    AuditLog,
    AuthIdentity,
    EmailOutbox,
    PushDevice,
    PushOutbox,
    User,
    UserCurrentRole,
    UserEmail,
)
from . import email as email_svc
from . import email_providers, push_providers


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def _utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _normalize_target_role(role: str | None) -> str | None:
    if role is None:
        return None
    r = role.strip().upper()
    if r == "DEALER":
        r = "BROKER"
    if r not in ("OWNER", "BUYER", "BROKER"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="target_role must be OWNER, BUYER, or BROKER",
        )
    return r


def _resolve_email_for_user(db: Session, user_id: int) -> str | None:
    ue = (
        db.query(UserEmail.email)
        .filter(UserEmail.user_id == int(user_id), UserEmail.verified_at.isnot(None))
        .order_by(UserEmail.verified_at.desc())
        .scalar()
    )
    if ue:
        try:
            return email_svc.normalize_email(ue)
        except ValueError:
            pass
    has_email_identity = (
        db.query(AuthIdentity.provider_identifier)
        .filter(AuthIdentity.user_id == int(user_id), AuthIdentity.provider == "email")
        .first()
    )
    if has_email_identity and has_email_identity[0]:
        try:
            return email_svc.normalize_email(has_email_identity[0])
        except ValueError:
            pass
    return None


def _resolve_recipients(
    db: Session,
    *,
    target_type: str,
    target_role: str | None,
    user_ids: list[int] | None,
) -> list[int]:
    t = target_type.strip().upper()
    if t == "ALL":
        rows = (
            db.query(User.id)
            .filter(User.status == "active")
            .order_by(User.id)
            .all()
        )
        return [int(r[0]) for r in rows]
    if t == "ROLE":
        norm_role = _normalize_target_role(target_role)
        if not norm_role:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="target_role is required when target_type=ROLE")
        rows = (
            db.query(User.id)
            .join(UserCurrentRole, UserCurrentRole.user_id == User.id)
            .filter(User.status == "active", UserCurrentRole.role == norm_role)
            .order_by(User.id)
            .all()
        )
        return [int(r[0]) for r in rows]
    if t == "USERS":
        clean_ids = sorted({int(u) for u in (user_ids or []) if int(u) > 0})
        if not clean_ids:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="At least one recipient user_id is required")
        rows = (
            db.query(User.id)
            .filter(User.id.in_(clean_ids), User.status == "active")
            .order_by(User.id)
            .all()
        )
        found = [int(r[0]) for r in rows]
        if not found:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="No active target users found")
        return found
    raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="target_type must be ALL, ROLE, or USERS")


def _recompute_campaign_status(db: Session, campaign: AdminNotificationCampaign) -> None:
    counts = dict(
        db.query(AdminNotificationDelivery.status, func.count(AdminNotificationDelivery.id))
        .filter(AdminNotificationDelivery.campaign_id == int(campaign.id))
        .group_by(AdminNotificationDelivery.status)
        .all()
    )
    pending = int(counts.get("PENDING", 0))
    sent = int(counts.get("SENT", 0)) + int(counts.get("DELIVERED", 0))
    failed = int(counts.get("FAILED", 0))
    total = pending + sent + failed
    if total == 0:
        new_status = "FAILED"
    elif pending > 0:
        new_status = "PARTIAL" if sent > 0 else "QUEUED"
    elif failed == 0:
        new_status = "SENT"
    elif sent == 0:
        new_status = "FAILED"
    else:
        new_status = "PARTIAL"
    campaign.status = new_status
    campaign.updated_at = _now()


def _stats_for_campaigns(db: Session, campaign_ids: list[int]) -> dict[int, dict]:
    base = {
        cid: {
            "push_total": 0, "push_pending": 0, "push_sent": 0, "push_delivered": 0, "push_failed": 0,
            "email_total": 0, "email_pending": 0, "email_sent": 0, "email_failed": 0,
        }
        for cid in campaign_ids
    }
    if not campaign_ids:
        return base
    rows = (
        db.query(
            AdminNotificationDelivery.campaign_id,
            AdminNotificationDelivery.channel,
            AdminNotificationDelivery.status,
            func.count(AdminNotificationDelivery.id),
        )
        .filter(AdminNotificationDelivery.campaign_id.in_(campaign_ids))
        .group_by(
            AdminNotificationDelivery.campaign_id,
            AdminNotificationDelivery.channel,
            AdminNotificationDelivery.status,
        )
        .all()
    )
    for cid, ch, st, cnt in rows:
        d = base.get(int(cid))
        if d is None:
            continue
        c = int(cnt)
        if ch == "PUSH":
            d["push_total"] += c
            if st == "PENDING":
                d["push_pending"] += c
            elif st == "SENT":
                d["push_sent"] += c
            elif st == "DELIVERED":
                d["push_delivered"] += c
            elif st == "FAILED":
                d["push_failed"] += c
        else:
            d["email_total"] += c
            if st == "PENDING":
                d["email_pending"] += c
            elif st in ("SENT", "DELIVERED"):
                d["email_sent"] += c
            elif st == "FAILED":
                d["email_failed"] += c
    return base


def _campaign_out(c: AdminNotificationCampaign, stats: dict) -> dict:
    return {
        "id": int(c.id),
        "title": c.title,
        "message": c.message,
        "kind": c.kind,
        "target_type": c.target_type,
        "target_role": c.target_role,
        "target_user_ids": list(c.target_user_ids or []),
        "send_push": bool(c.send_push),
        "send_email": bool(c.send_email),
        "link": c.link,
        "status": c.status,
        "total_recipients": int(c.total_recipients or 0),
        "created_by_admin_id": int(c.created_by_admin_id) if c.created_by_admin_id is not None else None,
        "created_at": _utc(c.created_at),
        "updated_at": _utc(c.updated_at),
        "stats": stats,
    }


def _enqueue_push_for_recipient(
    db: Session,
    campaign: AdminNotificationCampaign,
    delivery: AdminNotificationDelivery,
    *,
    attempt_num: int,
    now: datetime,
) -> bool:
    if not push_providers.get_provider().enabled:
        delivery.status = "FAILED"
        delivery.error_reason = "push_provider_disabled"
        delivery.last_attempt_at = now
        delivery.updated_at = now
        return False
    device_count = int(
        db.query(func.count(PushDevice.id))
        .filter(PushDevice.user_id == int(delivery.user_id), PushDevice.status == "ACTIVE")
        .scalar()
        or 0
    )
    if device_count == 0:
        delivery.status = "FAILED"
        delivery.error_reason = "no_active_device"
        delivery.last_attempt_at = now
        delivery.updated_at = now
        return False

    outbox = PushOutbox(
        user_id=int(delivery.user_id),
        notification_id=None,
        category="ACCOUNT",
        template="ADMIN_BROADCAST",
        title=campaign.title[:160],
        body=campaign.message[:500],
        payload={"campaign_id": int(campaign.id), "delivery_id": int(delivery.id), "link": campaign.link},
        dedupe_key=f"admin_notif:{int(campaign.id)}:push:u{int(delivery.user_id)}:a{attempt_num}"[:191],
        status="PENDING",
        attempts=0,
        next_attempt_at=now,
        created_at=now,
    )
    db.add(outbox)
    db.flush()

    delivery.recipient_ref = f"{device_count} active device(s)"
    delivery.push_outbox_id = int(outbox.id)
    delivery.status = "PENDING"
    delivery.error_reason = None
    delivery.last_attempt_at = now
    delivery.updated_at = now
    return True


def _enqueue_email_for_recipient(
    db: Session,
    campaign: AdminNotificationCampaign,
    delivery: AdminNotificationDelivery,
    *,
    attempt_num: int,
    now: datetime,
) -> bool:
    addr = _resolve_email_for_user(db, int(delivery.user_id))
    delivery.recipient_ref = email_svc.mask_email(addr) if addr else None
    if not email_providers.get_provider().enabled:
        delivery.status = "FAILED"
        delivery.error_reason = "email_provider_disabled"
        delivery.last_attempt_at = now
        delivery.updated_at = now
        return False
    if not addr:
        delivery.status = "FAILED"
        delivery.error_reason = "no_verified_email"
        delivery.last_attempt_at = now
        delivery.updated_at = now
        return False

    outbox = EmailOutbox(
        user_id=int(delivery.user_id),
        notification_id=None,
        category="ACCOUNT",
        template="ADMIN_BROADCAST",
        to_email=addr[:254],
        payload={
            "campaign_id": int(campaign.id),
            "delivery_id": int(delivery.id),
            "title": campaign.title,
            "message": campaign.message,
            "link": campaign.link,
        },
        dedupe_key=f"admin_notif:{int(campaign.id)}:email:u{int(delivery.user_id)}:a{attempt_num}"[:191],
        status="PENDING",
        attempts=0,
        next_attempt_at=now,
        created_at=now,
    )
    db.add(outbox)
    db.flush()

    delivery.email_outbox_id = int(outbox.id)
    delivery.status = "PENDING"
    delivery.error_reason = None
    delivery.last_attempt_at = now
    delivery.updated_at = now
    return True


def create_campaign(
    db: Session,
    admin_id: int,
    *,
    title: str,
    message: str,
    kind: str = "ANNOUNCEMENT",
    target_type: str,
    target_role: str | None = None,
    user_ids: list[int] | None = None,
    send_push: bool = False,
    send_email: bool = False,
    link: str | None = None,
) -> dict:
    if not send_push and not send_email:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="At least one channel (Push or Email) must be enabled.",
        )
    clean_title = (title or "").strip()
    clean_message = (message or "").strip()
    if not clean_title or not clean_message:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Title and message are required.")

    clean_kind = (kind or "ANNOUNCEMENT").strip().upper()
    if clean_kind not in ("ANNOUNCEMENT", "OFFER", "ALERT"):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="kind must be ANNOUNCEMENT, OFFER, or ALERT")

    norm_type = target_type.strip().upper()
    norm_role = _normalize_target_role(target_role) if norm_type == "ROLE" else None
    recipient_ids = _resolve_recipients(db, target_type=norm_type, target_role=norm_role, user_ids=user_ids)

    now = _now()
    campaign = AdminNotificationCampaign(
        title=clean_title[:160],
        message=clean_message[:1000],
        kind=clean_kind,
        target_type=norm_type,
        target_role=norm_role,
        target_user_ids=recipient_ids if norm_type == "USERS" else None,
        send_push=bool(send_push),
        send_email=bool(send_email),
        link=(link or "").strip()[:255] or None,
        status="QUEUED",
        total_recipients=len(recipient_ids),
        created_by_admin_id=admin_id,
        created_at=now,
        updated_at=now,
    )
    db.add(campaign)
    db.flush()

    queued_email = False
    queued_push = False
    for uid in recipient_ids:
        if send_push:
            dp = AdminNotificationDelivery(
                campaign_id=int(campaign.id),
                user_id=uid,
                channel="PUSH",
                status="PENDING",
                attempts=1,
                created_at=now,
                updated_at=now,
            )
            db.add(dp)
            db.flush()
            if _enqueue_push_for_recipient(db, campaign, dp, attempt_num=1, now=now):
                queued_push = True
        if send_email:
            de = AdminNotificationDelivery(
                campaign_id=int(campaign.id),
                user_id=uid,
                channel="EMAIL",
                status="PENDING",
                attempts=1,
                created_at=now,
                updated_at=now,
            )
            db.add(de)
            db.flush()
            if _enqueue_email_for_recipient(db, campaign, de, attempt_num=1, now=now):
                queued_email = True

    _recompute_campaign_status(db, campaign)
    stats = _stats_for_campaigns(db, [int(campaign.id)]).get(int(campaign.id), {})
    db.add(
        AuditLog(
            user_id=admin_id,
            action="ADMIN_NOTIFICATION_CREATED",
            entity=f"admin_notification_campaign:{campaign.id}",
            before_json=None,
            after_json={
                "campaign_id": int(campaign.id),
                "target_type": norm_type,
                "target_role": norm_role,
                "send_push": bool(send_push),
                "send_email": bool(send_email),
                "total_recipients": len(recipient_ids),
            },
            created_at=now,
        )
    )
    db.flush()

    if queued_email:
        try:
            from ..worker import wake_email_worker
            wake_email_worker()
        except Exception:
            pass
    if queued_push:
        try:
            from ..worker import wake_push_worker
            wake_push_worker()
        except Exception:
            pass

    return _campaign_out(campaign, stats)


def list_campaigns(db: Session, page: int = 1, page_size: int = 20) -> dict:
    q = db.query(AdminNotificationCampaign)
    total = int(q.count())
    rows = (
        q.order_by(AdminNotificationCampaign.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    stats = _stats_for_campaigns(db, [int(r.id) for r in rows])
    return {
        "items": [_campaign_out(r, stats.get(int(r.id), {})) for r in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


def get_campaign(db: Session, campaign_id: int) -> dict:
    row = db.get(AdminNotificationCampaign, int(campaign_id))
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Notification campaign not found")
    stats = _stats_for_campaigns(db, [int(row.id)]).get(int(row.id), {})
    return _campaign_out(row, stats)


def list_deliveries(
    db: Session,
    campaign_id: int,
    *,
    channel: str | None = None,
    status_filter: str | None = None,
    page: int = 1,
    page_size: int = 50,
) -> dict:
    campaign = db.get(AdminNotificationCampaign, int(campaign_id))
    if campaign is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Notification campaign not found")
    q = (
        db.query(AdminNotificationDelivery, User.display_name)
        .join(User, AdminNotificationDelivery.user_id == User.id)
        .filter(AdminNotificationDelivery.campaign_id == int(campaign_id))
    )
    if channel:
        q = q.filter(AdminNotificationDelivery.channel == channel.strip().upper())
    if status_filter:
        q = q.filter(AdminNotificationDelivery.status == status_filter.strip().upper())
    total = int(q.count())
    rows = (
        q.order_by(AdminNotificationDelivery.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    return {
        "campaign_id": int(campaign_id),
        "items": [
            {
                "id": int(d.id),
                "campaign_id": int(d.campaign_id),
                "user_id": int(d.user_id),
                "user_name": uname,
                "channel": d.channel,
                "recipient_ref": d.recipient_ref,
                "status": d.status,
                "attempts": int(d.attempts or 0),
                "provider_ref": d.provider_ref,
                "error_reason": d.error_reason,
                "last_attempt_at": _utc(d.last_attempt_at),
                "sent_at": _utc(d.sent_at),
                "delivered_at": _utc(d.delivered_at),
                "created_at": _utc(d.created_at),
            }
            for d, uname in rows
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


def retry_failed(
    db: Session,
    admin_id: int,
    campaign_id: int,
    *,
    channel: str | None = None,
) -> dict:
    campaign = (
        db.query(AdminNotificationCampaign)
        .filter(AdminNotificationCampaign.id == int(campaign_id))
        .with_for_update()
        .first()
    )
    if campaign is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Notification campaign not found")

    q = (
        db.query(AdminNotificationDelivery)
        .filter(
            AdminNotificationDelivery.campaign_id == int(campaign_id),
            AdminNotificationDelivery.status == "FAILED",
        )
        .with_for_update()
    )
    if channel:
        ch = channel.strip().upper()
        if ch not in ("PUSH", "EMAIL"):
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="channel must be PUSH or EMAIL")
        q = q.filter(AdminNotificationDelivery.channel == ch)

    failed_rows = q.order_by(AdminNotificationDelivery.id).all()
    if not failed_rows:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="No failed deliveries to retry.")

    now = _now()
    queued_email = False
    queued_push = False
    queued_count = 0
    still_failed_count = 0

    for d in failed_rows:
        d.attempts = int(d.attempts or 0) + 1
        user = db.get(User, int(d.user_id))
        if user is None or user.status != "active":
            d.status = "FAILED"
            d.error_reason = "account_inactive"
            d.last_attempt_at = now
            d.updated_at = now
            still_failed_count += 1
            continue
        if d.channel == "PUSH":
            ok = _enqueue_push_for_recipient(db, campaign, d, attempt_num=int(d.attempts), now=now)
            if ok:
                queued_push = True
                queued_count += 1
            else:
                still_failed_count += 1
        else:
            ok = _enqueue_email_for_recipient(db, campaign, d, attempt_num=int(d.attempts), now=now)
            if ok:
                queued_email = True
                queued_count += 1
            else:
                still_failed_count += 1

    _recompute_campaign_status(db, campaign)
    db.add(
        AuditLog(
            user_id=admin_id,
            action="ADMIN_NOTIFICATION_RETRIED",
            entity=f"admin_notification_campaign:{campaign.id}",
            before_json=None,
            after_json={
                "campaign_id": int(campaign.id),
                "channel": channel,
                "attempted": len(failed_rows),
                "queued": queued_count,
                "still_failed": still_failed_count,
            },
            created_at=now,
        )
    )
    db.flush()

    if queued_email:
        try:
            from ..worker import wake_email_worker
            wake_email_worker()
        except Exception:
            pass
    if queued_push:
        try:
            from ..worker import wake_push_worker
            wake_push_worker()
        except Exception:
            pass

    stats = _stats_for_campaigns(db, [int(campaign.id)]).get(int(campaign.id), {})
    return {
        "campaign": _campaign_out(campaign, stats),
        "attempted": len(failed_rows),
        "queued": queued_count,
        "still_failed": still_failed_count,
    }


def sync_from_email_outbox(db: Session, outbox_id: int, values: dict) -> None:
    final_status = values.get("status")
    if final_status not in ("SENT", "FAILED"):
        return
    delivery = (
        db.query(AdminNotificationDelivery)
        .filter(AdminNotificationDelivery.email_outbox_id == int(outbox_id))
        .first()
    )
    if delivery is None:
        return
    now = _now()
    if final_status == "SENT":
        delivery.status = "SENT"
        delivery.provider_ref = values.get("provider_message_id")
        delivery.sent_at = values.get("sent_at") or now
        delivery.error_reason = None
    else:
        delivery.status = "FAILED"
        delivery.error_reason = str(values.get("last_error") or "email_failed")[:120]
    delivery.updated_at = now
    campaign = db.get(AdminNotificationCampaign, int(delivery.campaign_id))
    if campaign is not None:
        _recompute_campaign_status(db, campaign)


def sync_from_push_outbox(db: Session, outbox_id: int, values: dict) -> None:
    final_status = values.get("status")
    if final_status not in ("SENT", "FAILED"):
        return
    delivery = (
        db.query(AdminNotificationDelivery)
        .filter(AdminNotificationDelivery.push_outbox_id == int(outbox_id))
        .first()
    )
    if delivery is None:
        return
    now = _now()
    if final_status == "SENT":
        delivery.status = "SENT"
        delivery.provider_ref = values.get("provider_message_id")
        delivery.sent_at = values.get("sent_at") or now
        delivery.error_reason = None
    else:
        delivery.status = "FAILED"
        delivery.error_reason = str(values.get("last_error") or "push_failed")[:120]
    delivery.updated_at = now
    campaign = db.get(AdminNotificationCampaign, int(delivery.campaign_id))
    if campaign is not None:
        _recompute_campaign_status(db, campaign)


def sync_push_receipt_outcome(db: Session, outbox_id: int, outcome: str, *, error: str | None = None, stamp: datetime | None = None) -> None:
    delivery = (
        db.query(AdminNotificationDelivery)
        .filter(AdminNotificationDelivery.push_outbox_id == int(outbox_id))
        .first()
    )
    if delivery is None:
        return
    now = stamp or _now()
    if outcome == "DELIVERED":
        delivery.status = "DELIVERED"
        delivery.delivered_at = now
        delivery.error_reason = None
    elif outcome == "FAILED" and delivery.status not in ("DELIVERED",):
        delivery.status = "FAILED"
        delivery.error_reason = str(error or "receipt_failed")[:120]
    delivery.updated_at = now
    campaign = db.get(AdminNotificationCampaign, int(delivery.campaign_id))
    if campaign is not None:
        _recompute_campaign_status(db, campaign)
