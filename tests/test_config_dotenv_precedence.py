"""Tests for local-development `.env` email safeguard, production env precedence,
worker logging visibility, and OTP retry backoff timing.
"""
from __future__ import annotations

import logging
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app import config as config_module
from app import main as main_module
from app.models import EmailOutbox
from app.services import email as email_svc
from app.services import email_providers
from app.services.email_providers import MemoryProvider
from tests.conftest import register_phone


def test_dev_email_safeguard_overrides_stale_resend_shell_vars():
    env = {
        "RESTAMP_ENV": "development",
        "RESTAMP_DATABASE_URL": "mysql+pymysql://explicit-shell@localhost/db",
        "RESTAMP_EMAIL_PROVIDER": "resend",
        "RESTAMP_RESEND_API_KEY": "re_stale_old_key",
        "RESTAMP_EMAIL_FROM": "old.gmail@example.com",
    }
    dotenv_values = {
        "RESTAMP_ENV": "development",
        "RESTAMP_DATABASE_URL": "mysql+pymysql://dotenv@localhost/db",
        "RESTAMP_EMAIL_PROVIDER": "smtp",
        "RESTAMP_EMAIL_FROM": "emailsmtp@ayatiworks.com",
        "RESTAMP_SMTP_HOST": "mail.ayatiworks.com",
        "RESTAMP_SMTP_PORT": "465",
        "RESTAMP_SMTP_SECURITY": "ssl",
    }
    # Fill unset keys like _load_local_dotenv does, then apply safeguard
    for k, v in dotenv_values.items():
        if k not in env:
            env[k] = v

    overridden = config_module._apply_local_dev_email_safeguard(dotenv_values, env)
    assert set(overridden) == {
        "RESTAMP_EMAIL_PROVIDER",
        "RESTAMP_EMAIL_FROM",
        "RESTAMP_RESEND_API_KEY",
    }
    assert env["RESTAMP_EMAIL_PROVIDER"] == "smtp"
    assert env["RESTAMP_EMAIL_FROM"] == "emailsmtp@ayatiworks.com"
    assert env["RESTAMP_SMTP_HOST"] == "mail.ayatiworks.com"
    assert "RESTAMP_RESEND_API_KEY" not in env
    # Non-email shell env vars still keep shell precedence
    assert env["RESTAMP_DATABASE_URL"] == "mysql+pymysql://explicit-shell@localhost/db"


def test_production_and_opt_out_always_preserve_process_env_precedence():
    for prod_env in ("production", "prod", "staging", ""):
        env = {
            "RESTAMP_ENV": prod_env,
            "RESTAMP_EMAIL_PROVIDER": "resend",
            "RESTAMP_RESEND_API_KEY": "re_prod_secret",
            "RESTAMP_EMAIL_FROM": "prod@restamp.in",
        }
        dotenv_values = {
            "RESTAMP_ENV": "development",
            "RESTAMP_EMAIL_PROVIDER": "smtp",
            "RESTAMP_EMAIL_FROM": "emailsmtp@ayatiworks.com",
            "RESTAMP_SMTP_HOST": "mail.ayatiworks.com",
        }
        overridden = config_module._apply_local_dev_email_safeguard(dotenv_values, env)
        assert overridden == ()
        assert env["RESTAMP_EMAIL_PROVIDER"] == "resend"
        assert env["RESTAMP_RESEND_API_KEY"] == "re_prod_secret"

    # Explicit opt-out in dev keeps shell overrides
    dev_opt_out = {
        "RESTAMP_ENV": "development",
        "RESTAMP_RESEND_API_KEY": "re_dev_key",
        "RESTAMP_EMAIL_PROVIDER": "resend",
        "RESTAMP_RESPECT_SHELL_EMAIL_ENV": "1",
    }
    overridden = config_module._apply_local_dev_email_safeguard(
        {"RESTAMP_ENV": "development", "RESTAMP_EMAIL_PROVIDER": "smtp"},
        dev_opt_out,
    )
    assert overridden == ()
    assert dev_opt_out["RESTAMP_EMAIL_PROVIDER"] == "resend"


def test_real_subprocess_app_config_with_stale_shell_resend_vars():
    """Spawn clean non-pytest Python process with stale resend exports to mirror Uvicorn child startup."""
    repo = Path(__file__).resolve().parents[1]
    env = {
        "PATH": "",
        "RESTAMP_EMAIL_PROVIDER": "resend",
        "RESTAMP_RESEND_API_KEY": "re_stale_shell_token",
        "RESTAMP_EMAIL_FROM": "stale.sender@gmail.com",
    }
    code = (
        "from app.config import settings, DOTENV_OVERRIDDEN_EMAIL_KEYS\n"
        "from app.services import email_providers\n"
        "p = email_providers.get_provider()\n"
        "print(settings.EMAIL_PROVIDER, p.name, p.enabled, ','.join(DOTENV_OVERRIDDEN_EMAIL_KEYS))\n"
    )
    res = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    parts = res.stdout.strip().split()
    assert parts[0] == "smtp"
    assert parts[1] == "smtp"
    assert parts[2] == "True"
    assert "RESTAMP_EMAIL_PROVIDER" in parts[3]
    assert "RESTAMP_RESEND_API_KEY" in parts[3]


def test_otp_emails_use_short_backoff_within_ttl(client, caplog):
    c, session = client
    provider = MemoryProvider()
    provider.fail_with = "retry"
    email_providers.set_provider_for_tests(provider)
    try:
        assert c.post("/auth/email/otp/request", json={"email": "backoff.otp@example.com"}).status_code == 200
        row = (
            session.query(EmailOutbox)
            .filter(EmailOutbox.to_email == "backoff.otp@example.com", EmailOutbox.template == "EMAIL_LOGIN_OTP")
            .one()
        )
        before = datetime.now(timezone.utc).replace(tzinfo=None)
        with caplog.at_level(logging.WARNING, logger="restamp.email"):
            res = email_svc.process_outbox(session_factory=lambda: type(
                "_S", (), {"__getattr__": lambda s, n: getattr(session, n), "close": lambda s: None}
            )())
        assert res["retry"] == 1
        session.expire_all()
        updated = session.get(EmailOutbox, row.id)
        delay_secs = (updated.next_attempt_at - before).total_seconds()
        assert 5 <= delay_secs <= 20  # 10s OTP backoff, not 60s
        assert "retrying in 10s" in caplog.text
        assert "backoff.otp@example.com" not in caplog.text
    finally:
        email_providers.set_provider_for_tests(None)


def test_app_logging_helper_sets_restamp_info_without_breaking_pytest():
    main_module._configure_app_logging()
    assert logging.getLogger("restamp").level == logging.INFO
