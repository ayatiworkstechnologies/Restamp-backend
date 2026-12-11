"""Background worker for automatic property verification.

This module runs a periodic task that processes pending listings which have
been in PENDING state for more than 2 minutes, automatically transitioning
them to VERIFIED + AVAILABLE.

The worker is designed to:
- Run periodically (configurable interval, default 30 seconds)
- Process only eligible pending listings (submitted_at + 2 minutes in the past)
- Be idempotent and safe to run concurrently
- Survive restarts (deadline derived from persisted submitted_at)
- Use the existing verification audit trail with actor="auto"

In production (Render), this runs as part of the FastAPI app lifespan.
For local development, it runs in the same process.

The worker can be disabled by setting the environment variable
`RESTAMP_DISABLE_AUTO_VERIFY=1` (used in tests).
"""
from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from sqlalchemy import exists, func, or_
from sqlalchemy.orm import Session

from .db import SessionLocal, engine
from .models.properties import PhysicalProperty, PropertyListing, PropertyMedia
from .services import owner_listings as owner_svc

log = logging.getLogger("restamp.worker")

# Worker configuration
WORKER_INTERVAL_SECONDS = 30  # How often to check for due listings
BATCH_SIZE = 100  # Max listings to process per iteration

def _worker_disabled() -> bool:
    """Check if worker should be disabled (at runtime, not import time)."""
    return os.environ.get("RESTAMP_DISABLE_AUTO_VERIFY", "0") == "1"


async def _process_due_listings() -> int:
    """Process all pending listings that are due for automatic verification.

    Returns the number of listings that were auto-verified.
    """
    db: Session = SessionLocal()
    try:
        from datetime import timedelta
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        # Find listings where submitted_at + 2 minutes <= now
        cutoff = now - timedelta(minutes=owner_svc._AUTO_VERIFY_MINUTES)

        due_listings = (
            db.query(PropertyListing.id)
            .join(PhysicalProperty, PropertyListing.physical_property_id == PhysicalProperty.id)
            .filter(
                PropertyListing.verification_status == "PENDING",
                PropertyListing.listing_status == "AVAILABLE",
                PropertyListing.deleted_at.is_(None),
                PropertyListing.submitted_at.is_not(None),
                PropertyListing.submitted_at <= cutoff,
                PropertyListing.price_paise > 0,
                PhysicalProperty.latitude.is_not(None),
                PhysicalProperty.longitude.is_not(None),
                exists().where(PropertyMedia.property_listing_id == PropertyListing.id),
                # Photo readiness: a listing whose declared uploads are not
                # confirmed is never picked (and cannot starve the batch);
                # once confirmed, the same 2-minute wait runs from the
                # confirmation. transition_verification_automatic re-checks
                # all of this under the row lock.
                or_(
                    PropertyListing.photos_expected.is_(None),
                    PropertyListing.photos_confirmed_at <= cutoff,
                ),
            )
            .order_by(PropertyListing.submitted_at.asc(), PropertyListing.id.asc())
            .limit(BATCH_SIZE)
            .all()
        )

        if not due_listings:
            return 0

        listing_ids = [row[0] for row in due_listings]
        log.info("Auto-verifying %d due listings: %s", len(listing_ids), listing_ids)

        verified_count = 0
        for listing_id in listing_ids:
            try:
                listing = owner_svc.transition_verification_automatic(db, listing_id)
                if listing is not None:
                    verified_count += 1
            except Exception as exc:
                log.exception("Failed to auto-verify listing %d: %s", listing_id, exc)
                # Continue with other listings

        if verified_count:
            db.commit()
            log.info("Auto-verified %d listings", verified_count)
        else:
            db.rollback()

        return verified_count
    except Exception as exc:
        log.exception("Error in auto-verification worker: %s", exc)
        db.rollback()
        return 0
    finally:
        db.close()


async def _worker_loop(stop_event: asyncio.Event) -> None:
    """Main worker loop that runs periodically."""
    log.info("Auto-verification worker started (interval=%ds)", WORKER_INTERVAL_SECONDS)
    while not stop_event.is_set():
        try:
            await _process_due_listings()
        except Exception as exc:
            log.exception("Worker iteration failed: %s", exc)
        try:
            # Wait for the interval or until stop_event is set
            await asyncio.wait_for(stop_event.wait(), timeout=WORKER_INTERVAL_SECONDS)
        except asyncio.TimeoutError:
            # Normal timeout, continue loop
            pass
    log.info("Auto-verification worker stopped")


# --- Email outbox delivery (notification system Phase 3) -----------------------------
# Runs beside the verification loop in the same process (no extra
# infrastructure). services/email.process_outbox claims rows with
# FOR UPDATE SKIP LOCKED and a PROCESSING lease, so several Uvicorn
# processes may run this loop at once without ever sending a row twice, and
# rows of a worker that died are picked up again after the lease. The blocking
# provider call runs in a thread so the event loop keeps serving requests.
EMAIL_INTERVAL_SECONDS = 15
_email_wake_loop: asyncio.AbstractEventLoop | None = None
_email_wake_event: asyncio.Event | None = None


def _email_worker_disabled() -> bool:
    """Runtime check (tests set RESTAMP_DISABLE_EMAIL_WORKER=1)."""
    return os.environ.get("RESTAMP_DISABLE_EMAIL_WORKER", "0") == "1"


def wake_email_worker() -> None:
    """Wake the running email outbox loop immediately after queuing urgent OTP mail."""
    if _email_worker_disabled():
        return
    loop = _email_wake_loop
    evt = _email_wake_event
    if loop is not None and evt is not None and not loop.is_closed():
        try:
            loop.call_soon_threadsafe(evt.set)
        except Exception:
            pass


async def _email_loop(stop_event: asyncio.Event) -> None:
    global _email_wake_loop, _email_wake_event
    from .services import email as email_svc

    wake_event = asyncio.Event()
    _email_wake_loop = asyncio.get_running_loop()
    _email_wake_event = wake_event
    log.info("Email outbox worker started (interval=%ds)", EMAIL_INTERVAL_SECONDS)
    try:
        while not stop_event.is_set():
            wake_event.clear()
            try:
                await asyncio.to_thread(email_svc.process_outbox)
            except Exception as exc:
                log.error("Email outbox iteration failed: %s", type(exc).__name__)
            stop_task = asyncio.create_task(stop_event.wait())
            wake_task = asyncio.create_task(wake_event.wait())
            try:
                done, pending = await asyncio.wait(
                    {stop_task, wake_task},
                    timeout=EMAIL_INTERVAL_SECONDS,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for t in pending:
                    t.cancel()
            except Exception:
                stop_task.cancel()
                wake_task.cancel()
    finally:
        _email_wake_loop = None
        _email_wake_event = None
    log.info("Email outbox worker stopped")


# --- Push outbox delivery (notification system Phase 4) ------------------------------
# Same contract as the email loop: services/push.process_outbox claims rows
# with FOR UPDATE SKIP LOCKED and a PROCESSING lease, so several Uvicorn
# processes may run this loop at once without ever sending a row twice. With
# the default disabled provider the loop does nothing and no push endpoint is
# contacted.
PUSH_INTERVAL_SECONDS = 15
_push_wake_loop: asyncio.AbstractEventLoop | None = None
_push_wake_event: asyncio.Event | None = None


def _push_worker_disabled() -> bool:
    """Runtime check (tests set RESTAMP_DISABLE_PUSH_WORKER=1)."""
    return os.environ.get("RESTAMP_DISABLE_PUSH_WORKER", "0") == "1"


def wake_push_worker() -> None:
    """Wake the running push outbox loop immediately after queuing admin broadcasts."""
    if _push_worker_disabled():
        return
    loop = _push_wake_loop
    evt = _push_wake_event
    if loop is not None and evt is not None and not loop.is_closed():
        try:
            loop.call_soon_threadsafe(evt.set)
        except Exception:
            pass


async def _push_loop(stop_event: asyncio.Event) -> None:
    global _push_wake_loop, _push_wake_event
    from .services import push as push_svc

    wake_event = asyncio.Event()
    _push_wake_loop = asyncio.get_running_loop()
    _push_wake_event = wake_event
    log.info("Push outbox worker started (interval=%ds)", PUSH_INTERVAL_SECONDS)
    try:
        while not stop_event.is_set():
            wake_event.clear()
            try:
                await asyncio.to_thread(push_svc.process_outbox)
                # Expo receipts: a ticket is not delivery (services/push.poll_receipts).
                await asyncio.to_thread(push_svc.poll_receipts)
            except Exception as exc:
                log.error("Push outbox iteration failed: %s", type(exc).__name__)
            stop_task = asyncio.create_task(stop_event.wait())
            wake_task = asyncio.create_task(wake_event.wait())
            try:
                done, pending = await asyncio.wait(
                    {stop_task, wake_task},
                    timeout=PUSH_INTERVAL_SECONDS,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for t in pending:
                    t.cancel()
            except Exception:
                stop_task.cancel()
                wake_task.cancel()
    finally:
        _push_wake_loop = None
        _push_wake_event = None
    log.info("Push outbox worker stopped")


# --- Smart reminders (notification system Phase 4) -----------------------------------
# services/reminders.run_scan scans due CONFIRMED visits (T-24h / T-1h) and
# unanswered enquiries (2h/24h/72h) and queues reminder notifications whose
# email/push twins are delivered by the loops above.
REMINDERS_INTERVAL_SECONDS = 60


def _reminders_worker_disabled() -> bool:
    """Runtime check (tests set RESTAMP_DISABLE_REMINDER_WORKER=1)."""
    return os.environ.get("RESTAMP_DISABLE_REMINDER_WORKER", "0") == "1"


async def _reminders_loop(stop_event: asyncio.Event) -> None:
    from .services import reminders as reminders_svc

    log.info("Reminders worker started (interval=%ds)", REMINDERS_INTERVAL_SECONDS)
    while not stop_event.is_set():
        try:
            await asyncio.to_thread(reminders_svc.run_scan)
        except Exception as exc:
            log.error("Reminders iteration failed: %s", type(exc).__name__)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=REMINDERS_INTERVAL_SECONDS)
        except asyncio.TimeoutError:
            pass
    log.info("Reminders worker stopped")


# --- M8: bounded cleanup of expired rate-limit windows ---------------------------
RATE_LIMIT_CLEANUP_INTERVAL_SECONDS = 3600


def _rate_limit_cleanup_disabled() -> bool:
    """Runtime check (RESTAMP_DISABLE_RATE_LIMIT_CLEANUP=1 turns it off)."""
    return os.environ.get("RESTAMP_DISABLE_RATE_LIMIT_CLEANUP", "0") == "1"


def _rate_limit_cleanup_once() -> int:
    from .db import engine
    from .services import rate_limit as rl_svc

    with engine.connect() as conn:
        return rl_svc.cleanup_expired_windows(conn)


async def _rate_limit_cleanup_loop(stop_event: asyncio.Event) -> None:
    """Hourly, bounded, never per request. Waits ONE interval before the first
    run (so short-lived processes such as the test client never run it). A
    failure is logged by type only and never affects rate limiting itself:
    stale rows are merely kept until the next run."""
    log.info("Rate-limit cleanup worker started (interval=%ds)", RATE_LIMIT_CLEANUP_INTERVAL_SECONDS)
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=RATE_LIMIT_CLEANUP_INTERVAL_SECONDS)
            break  # stopping
        except asyncio.TimeoutError:
            pass
        try:
            await asyncio.to_thread(_rate_limit_cleanup_once)
        except Exception as exc:
            log.error("Rate-limit cleanup failed: %s", type(exc).__name__)
    log.info("Rate-limit cleanup worker stopped")


# --- CCAvenue reconciliation: settle INITIATED payments (15 min .. 5 days) ---


def _ccavenue_reconcile_disabled() -> bool:
    """Runtime check (RESTAMP_DISABLE_CCAVENUE_RECONCILE=1 turns it off)."""
    return os.environ.get("RESTAMP_DISABLE_CCAVENUE_RECONCILE", "0") == "1"


async def ccavenue_reconcile_once() -> dict:
    """One reconciliation batch in its own session (also used by the script)."""
    from .services import cca_avenue as cca_svc

    db = SessionLocal()
    try:
        return await cca_svc.reconcile_initiated_payments(db)
    finally:
        db.close()


async def _ccavenue_reconcile_loop(stop_event: asyncio.Event) -> None:
    from .config import settings

    interval = max(60, int(settings.CCAVENUE_RECONCILE_INTERVAL_SECONDS or 600))
    log.info("CCAvenue reconciliation worker started (interval=%ds)", interval)
    while not stop_event.is_set():
        try:
            await ccavenue_reconcile_once()
        except Exception as exc:
            log.error("CCAvenue reconciliation iteration failed: %s", type(exc).__name__)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
        except asyncio.TimeoutError:
            pass
    log.info("CCAvenue reconciliation worker stopped")


def multi_worker_configured() -> bool:
    """True when WEB_CONCURRENCY asks Uvicorn for more than one worker.

    Uvicorn reads WEB_CONCURRENCY as its default --workers. Every worker
    process runs every background loop below, so more than one worker means
    duplicate auto-verification passes, emails, pushes and reminders. An
    explicit --workers flag cannot be seen from inside the process; the
    deployment template pins --workers 1 (deploy/systemd).
    """
    raw = os.environ.get("WEB_CONCURRENCY", "").strip()
    return raw.isdigit() and int(raw) > 1


def warn_if_multi_worker() -> None:
    """Startup warning only (never refuses): behaviour is unchanged."""
    if multi_worker_configured():
        log.warning(
            "WEB_CONCURRENCY > 1: background loops run once per worker process "
            "(duplicate emails/pushes/reminders). Run a single Uvicorn worker."
        )


@asynccontextmanager
async def worker_lifespan():
    """Lifespan context manager for the background worker.

    Usage in main.py:
        @asynccontextmanager
        async def lifespan(app):
            async with worker_lifespan():
                yield
    """
    stop_event = asyncio.Event()
    tasks = []
    warn_if_multi_worker()
    if _worker_disabled():
        log.info("Auto-verification worker disabled (RESTAMP_DISABLE_AUTO_VERIFY=1)")
    else:
        tasks.append(asyncio.create_task(_worker_loop(stop_event)))
    if _email_worker_disabled():
        log.info("Email outbox worker disabled (RESTAMP_DISABLE_EMAIL_WORKER=1)")
    else:
        tasks.append(asyncio.create_task(_email_loop(stop_event)))
    if _push_worker_disabled():
        log.info("Push outbox worker disabled (RESTAMP_DISABLE_PUSH_WORKER=1)")
    else:
        tasks.append(asyncio.create_task(_push_loop(stop_event)))
    if _reminders_worker_disabled():
        log.info("Reminders worker disabled (RESTAMP_DISABLE_REMINDER_WORKER=1)")
    else:
        tasks.append(asyncio.create_task(_reminders_loop(stop_event)))
    if _rate_limit_cleanup_disabled():
        log.info("Rate-limit cleanup worker disabled (RESTAMP_DISABLE_RATE_LIMIT_CLEANUP=1)")
    else:
        tasks.append(asyncio.create_task(_rate_limit_cleanup_loop(stop_event)))
    if _ccavenue_reconcile_disabled():
        log.info("CCAvenue reconciliation worker disabled (RESTAMP_DISABLE_CCAVENUE_RECONCILE=1)")
    else:
        tasks.append(asyncio.create_task(_ccavenue_reconcile_loop(stop_event)))
    try:
        yield
    finally:
        stop_event.set()
        for task in tasks:
            await task


def run_worker_once() -> int:
    """Synchronous helper for testing or manual invocation.

    Runs one iteration of the worker and returns the number of listings verified.
    """
    import asyncio
    return asyncio.run(_process_due_listings())