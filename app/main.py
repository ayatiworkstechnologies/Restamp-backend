"""RESTAMP Phase 4 — FastAPI application entry point."""
from __future__ import annotations

import logging
import sys
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from .config import is_production, parse_cors_origins, production_local_dev_origins, settings
from .db import check_db, check_db_schema
from .routers import admin as admin_router
from .routers import account_deletion as account_deletion_router
from .routers import auth as auth_router
from .routers import broker as broker_router
from .routers import buyer as buyer_router
from .routers import email as email_router
from .routers import health as health_router
from .routers import notifications as notifications_router
from .routers import owner as owner_router
from .routers import payments as payments_router
from .routers import subscriptions as subscriptions_router
from .routers import push as push_router
from .routers import reva as reva_router
from .routers import users as users_router
from .routers import locations as locations_router
from .routers import places as places_router
from .services import storage as storage_svc
from .worker import worker_lifespan

log = logging.getLogger("restamp")

# Allowed browser origins (native apps are unaffected by CORS).
# - Production: ONLY the exact origins in RESTAMP_CORS_ORIGINS (validated at
#   startup: exact public https origins, never "*", never localhost/LAN).
#   Opt-in exception: RESTAMP_CORS_ALLOW_LOCALHOST_IN_PRODUCTION=1 adds
#   EXACTLY http://localhost:3000 and http://localhost:8081
#   (config.PRODUCTION_LOCAL_DEV_ORIGINS) — no regex, no other port or host;
#   RESTAMP_CORS_DEV_ORIGINS is ignored in production.
# - Development: RESTAMP_CORS_ORIGINS if set, else these local defaults
#   (Expo web :8081, classic :19006), plus any origins in
#   RESTAMP_CORS_DEV_ORIGINS, plus any localhost / private-LAN origin
#   matching _DEV_ORIGIN_REGEX for on-device testing.
# Credentials are allowed only for those explicitly listed/matched origins.
_DEFAULT_LOCAL_ORIGINS = [
    "http://localhost:8081",
    "http://127.0.0.1:8081",
    "http://localhost:19006",
    "http://127.0.0.1:19006",
]


_DEV_ORIGIN_REGEX = (
    r"^https?://(localhost|127\.0\.0\.1|192\.168\.\d+\.\d+|10\.\d+\.\d+\.\d+|"
    r"172\.(1[6-9]|2\d|3[01])\.\d+\.\d+|169\.254\.\d+\.\d+)(:\d+)?$"
)


def _cors_settings() -> dict:
    """CORSMiddleware origin settings for the current environment."""
    configured = parse_cors_origins(settings.CORS_ORIGINS)
    if is_production():
        # Exactly the configured origins; never a regex, never "*" (an
        # invalid list is refused at startup by validate_security_config),
        # plus — only with RESTAMP_CORS_ALLOW_LOCALHOST_IN_PRODUCTION=1 — the
        # two fixed local origins. RESTAMP_CORS_DEV_ORIGINS is ignored here.
        allow_origins = list(dict.fromkeys(
            [o for o in configured if o != "*"] + production_local_dev_origins()
        ))
        return {"allow_origins": allow_origins, "allow_origin_regex": None}
    # Non-production: start with explicit CORS_ORIGINS or built-in defaults,
    # then add any DEV_CORS_ORIGINS, then allow the regex for local LAN.
    configured = parse_cors_origins(settings.CORS_ORIGINS)
    dev_extra = parse_cors_origins(settings.DEV_CORS_ORIGINS)
    allow_origins = list(dict.fromkeys(
        (configured or _DEFAULT_LOCAL_ORIGINS) + dev_extra
    ))
    return {"allow_origins": allow_origins, "allow_origin_regex": _DEV_ORIGIN_REGEX}


def _ensure_users_email_column() -> None:
    # From origin/main (0957b31): additive, idempotent guard for the nullable
    # users.email column (migration m3n4o5p6q7r8_user_email) on databases
    # that were not migrated by Alembic. Never drops or rewrites data.
    from sqlalchemy import inspect, text
    from .db import engine

    try:
        cols = {c["name"] for c in inspect(engine).get_columns("users")}
        if "email" in cols:
            return
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE users ADD COLUMN email VARCHAR(255) NULL"))
        log.warning("Added missing users.email column (migration m3n4o5p6q7r8).")
    except Exception as exc:  # never block startup on this guard
        log.error("Could not ensure users.email column: %s", exc.__class__.__name__)


def _reconcile_location_master() -> None:
    from .db import SessionLocal
    from .services import location_master as lm

    problem = lm.storage_problem()
    if problem:
        log.warning("Agent location master workbook disabled: %s", problem)
        return
    db = SessionLocal()
    try:
        with lm.master_lock(db):
            result = lm.reconcile(db)
        level = logging.ERROR if result.get("status") == "blocked" else logging.INFO
        log.log(level, "Agent location master: %s", result)
    except Exception as exc:  # never block startup on this
        log.error("Agent location master reconcile failed: %s", exc.__class__.__name__)
    finally:
        db.close()


def _configure_app_logging() -> None:
    """Ensure `restamp.*` logs (including worker start and email retry warnings)
    appear in Uvicorn terminal output instead of being filtered at WARNING."""
    pkg_logger = logging.getLogger("restamp")
    if pkg_logger.level == logging.NOTSET:
        pkg_logger.setLevel(logging.INFO)
    if (
        "pytest" not in sys.modules
        and not pkg_logger.handlers
        and not logging.getLogger().handlers
    ):
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(levelname)s:     %(name)s - %(message)s"))
        pkg_logger.addHandler(handler)
        pkg_logger.propagate = False


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Phase 1 hardening: fail fast in production when the JWT secret is
    # missing/weak or dev auth modes are enabled. Messages are
    # non-sensitive (setting names only, never values).
    from .config import (
        DOTENV_OVERRIDDEN_EMAIL_KEYS,
        demo_otp_enabled,
        fixed_otp_in_production,
        is_production,
        validate_security_config,
    )
    from .services import email_providers

    _configure_app_logging()
    if DOTENV_OVERRIDDEN_EMAIL_KEYS:
        log.warning(
            "Local dev `.env` email configuration replaced conflicting inherited shell variables: %s "
            "(set RESTAMP_RESPECT_SHELL_EMAIL_ENV=1 to keep shell overrides; never applied in production).",
            ", ".join(DOTENV_OVERRIDDEN_EMAIL_KEYS),
        )
    active_email = email_providers.get_provider()
    log.info(
        "Active email provider: configured=%s resolved=%s enabled=%s",
        (settings.EMAIL_PROVIDER or "disabled").strip().lower(),
        getattr(active_email, "name", "unknown"),
        bool(getattr(active_email, "enabled", False)),
    )

    try:
        validate_security_config()
    except RuntimeError as exc:
        log.error("Insecure production configuration: %s", exc)
        raise
    # Phone OTP: no SMS provider is integrated, and the fixed testing OTP
    # (app/services/otp.py TEST_OTP) is environment-gated to local/staging.
    # Production therefore has no working phone-OTP login unless an explicit
    # opt-in (RESTAMP_PRODUCTION_FIXED_OTP=1 or RESTAMP_DEMO_OTP_ENABLED=1) is
    # configured. Without either, POST /auth/otp/request returns 503 and verify
    # rejects every code.
    if is_production() and not fixed_otp_in_production() and not demo_otp_enabled():
        log.warning(
            "Phone OTP login is unavailable in production (no SMS provider "
            "is integrated): POST /auth/otp/request returns 503 and every "
            "code is rejected."
        )
    if is_production() and settings.DOCS_ENABLED:
        log.warning("RESTAMP_DOCS_ENABLED=1: /docs, /redoc and /openapi.json are public in production.")
    if not is_production() and not settings.JWT_SECRET:
        log.warning("JWT secret is empty in local development.")
    elif settings.JWT_SECRET == "restamp-local-dev-secret-change-me":
        log.warning("Using default local JWT secret; override RESTAMP_JWT_SECRET outside local dev.")
    if settings.DATABASE_URL == "mysql+pymysql://user:pass@localhost/restamp":
        log.warning("Using built-in default DATABASE_URL; set RESTAMP_DATABASE_URL explicitly.")
    # Fail fast when the database is unreachable at startup (no traffic
    # served without a database; readiness stays red until it returns).
    if not check_db():
        log.error("Database unreachable at startup.")
        raise RuntimeError("Database unreachable at startup.")

    # Additive schema guard from origin/main: add the nullable users.email
    # column when a database is missing it (idempotent; never drops data).
    _ensure_users_email_column()

    # Fail fast when the database schema is behind this codebase's migrations
    # (added after the contact/enquiry 500s): a missing migration used to
    # surface only as HTTP 500 on the endpoints whose ORM models read newer
    # columns while everything else worked. One read-only alembic_version
    # SELECT; the deploy refuses to serve with the remedy in the logs.
    if not check_db_schema():
        log.error("Database schema is not at the expected migration head.")
        raise RuntimeError("Database schema is out of date at startup.")

    # Agent Location Master: bring the workbook and database to the same
    # version (rebuild after an interrupted publish; quarantine and block on
    # an unexplained workbook). Never fatal: agents keep the published data.
    _reconcile_location_master()

    # Start background worker for automatic property verification
    async with worker_lifespan():
        yield

    # Engine disposal/pool cleanup on shutdown.
    from .db import engine

    engine.dispose()


_MAX_LOGGED_VALIDATION_ERRORS = 20


def _validation_error_summary(exc: RequestValidationError) -> str:
    """'body.property_age_band:value_error; ...' from field locations and
    error types only (bounded). Location parts that are not plain str/int, or
    are long, are masked so user-controlled keys cannot flood the log."""
    parts = []
    errors = exc.errors()
    for err in errors[:_MAX_LOGGED_VALIDATION_ERRORS]:
        loc = ".".join(
            str(p) if isinstance(p, (str, int)) and len(str(p)) <= 64 else "?"
            for p in err.get("loc", ())
        )
        parts.append(f"{loc}:{str(err.get('type', 'unknown'))[:64]}")
    if len(errors) > _MAX_LOGGED_VALIDATION_ERRORS:
        parts.append(f"+{len(errors) - _MAX_LOGGED_VALIDATION_ERRORS} more")
    return "; ".join(parts)


def create_app() -> FastAPI:
    # Interactive API docs/openapi: always on in local development; in
    # production only with the explicit RESTAMP_DOCS_ENABLED=1 opt-in (they
    # enumerate the whole route surface publicly, but grant no access: every
    # endpoint keeps its own authentication and authorization).
    _doc_kwargs: dict = (
        {"docs_url": None, "redoc_url": None, "openapi_url": None}
        if is_production() and not settings.DOCS_ENABLED
        else {}
    )
    app = FastAPI(
        title=settings.APP_NAME,
        version="4.0.0",
        lifespan=lifespan,
        **_doc_kwargs,
    )
    app.add_middleware(
        CORSMiddleware,
        **_cors_settings(),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Credentials are granted only together with an allowed origin.
    # Starlette's CORSMiddleware adds "Access-Control-Allow-Credentials" to
    # every response that carries an Origin header, even when the origin is
    # refused (no Access-Control-Allow-Origin); browsers ignore it then, but
    # it is dropped here so a refused origin is never told credentials are
    # allowed. Registered after CORSMiddleware, so it wraps it.
    @app.middleware("http")
    async def _credentials_only_for_allowed_origins(request: Request, call_next):
        response = await call_next(request)
        if "access-control-allow-origin" not in response.headers:
            if "access-control-allow-credentials" in response.headers:
                del response.headers["access-control-allow-credentials"]
        return response

    @app.exception_handler(HTTPException)
    async def http_error(_: Request, exc: HTTPException):
        # Safe error responses: status + message only, never internals/secrets.
        # Headers (e.g. Retry-After from the Reva rate limiter) pass through.
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": exc.detail},
            headers=getattr(exc, "headers", None),
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        # The client still gets only the static message; the log names the
        # failing fields so a 422 can be diagnosed. Only each error's location
        # and type are logged, never its "input"/"ctx" (submitted values such
        # as phone numbers, OTPs, tokens or passwords), never headers, and the
        # path without its query string (which can carry tokens).
        log.warning(
            "Request validation failed: %s %s errors=%s",
            request.method,
            request.url.path,
            _validation_error_summary(exc),
        )
        return JSONResponse(status_code=422, content={"detail": "Invalid request"})

    @app.exception_handler(Exception)
    async def unhandled(_: Request, exc: Exception):  # noqa: BLE001
        log.exception("Unhandled error")
        return JSONResponse(status_code=500, content={"detail": "Internal error"})

    # Uploaded images are served as-is (client-declared MIME): the nosniff
    # header stops browsers from re-sniffing content types on the /media
    # static mount (downloaded, JSON error, or otherwise).
    @app.middleware("http")
    async def _media_nosniff(request: Request, call_next):
        response = await call_next(request)
        try:
            path = request.url.path
            if path == settings.MEDIA_URL_PREFIX or path.startswith(
                settings.MEDIA_URL_PREFIX + "/"
            ):
                response.headers.setdefault("X-Content-Type-Options", "nosniff")
        except Exception:
            log.exception("media nosniff middleware error")
        return response

    # Public AI endpoints get a transport-level body cap BEFORE any parsing:
    # chat JSON stays tiny, audio uploads match the 8 MB application cap
    # (plus multipart overhead), and the payment webhook body is tiny. Limits
    # are read at request time (tests patch settings; the value is not
    # latched at startup). A missing Content-Length (chunked upload) cannot
    # be cheaply measured here; the endpoint-level checks still bound it.
    @app.middleware("http")
    async def _endpoint_body_caps(request: Request, call_next):
        path = request.url.path
        limits = (
            ("/chat", settings.CHAT_MAX_BODY_BYTES),
            ("/transcribe", settings.TRANSCRIBE_MAX_BODY_BYTES),
            ("/payments/webhook", 65_536),
            ("/payments/cca-avenue/webhook", 65_536),
            ("/payments/cca-avenue/callback", 65_536),
        )
        for prefix, limit in limits:
            if path == prefix or path.startswith(prefix + "/"):
                length = request.headers.get("content-length")
                try:
                    if length is not None and int(length) > limit:
                        return JSONResponse(
                            status_code=413,
                            content={"detail": "Request body too large"},
                        )
                except ValueError:
                    pass
                break
        return await call_next(request)

    app.include_router(health_router.router)
    app.include_router(auth_router.router)
    app.include_router(account_deletion_router.router)
    app.include_router(users_router.router)
    app.include_router(buyer_router.router)
    app.include_router(owner_router.router)
    app.include_router(broker_router.router)
    app.include_router(admin_router.router)
    app.include_router(reva_router.router)
    app.include_router(notifications_router.router)
    app.include_router(email_router.router)
    app.include_router(push_router.router)
    app.include_router(payments_router.router)
    app.include_router(subscriptions_router.router)
    app.include_router(locations_router.router)
    app.include_router(places_router.router)

    # Servable uploaded listing photos (local-dev storage; see storage.py).
    # Never a source directory — RESTAMP_MEDIA_ROOT lives outside the repo.
    # Mounted dir is <root>/listings so /media/<id>/<file> resolves exactly
    # to the stored layout.
    app.mount(
        settings.MEDIA_URL_PREFIX,
        StaticFiles(directory=str(storage_svc.ensure_listings_dir())),
        name="media",
    )
    return app


app = create_app()
