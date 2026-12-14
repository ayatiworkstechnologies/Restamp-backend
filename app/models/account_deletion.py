"""Account deletion request lifecycle model (migration a3b4c5d6e7f8).

Tracks authenticated (IN_APP) and public (WEBSITE) deletion requests from
OTP initiation (`PENDING_VERIFICATION`) through atomic transactional
processing (`PROCESSING`) to `COMPLETED` or `FAILED`.

Privacy invariant:
- Never stores plaintext emails, phone numbers, OTPs, or bearer tokens.
- `target_hash` is a keyed HMAC-SHA256 digest used solely to enforce
  rate limits/cooldowns without exposing or retaining contact identifiers.
"""
from __future__ import annotations

from sqlalchemy import Column, DateTime, Enum, ForeignKey, Index, Integer, String
from sqlalchemy.dialects import mysql

from .users import Base


class AccountDeletionRequest(Base):
    __tablename__ = "account_deletion_requests"

    id = Column(mysql.BIGINT(unsigned=True), primary_key=True, autoincrement=True)
    request_ref = Column(String(40), nullable=False, unique=True)
    user_id = Column(
        mysql.BIGINT(unsigned=True),
        ForeignKey("users.id", ondelete="SET NULL", onupdate="CASCADE"),
        nullable=True,
    )
    source = Column(Enum("IN_APP", "WEBSITE"), nullable=False)
    channel = Column(Enum("EMAIL_OTP", "PHONE_OTP"), nullable=False)
    target_hash = Column(String(64), nullable=False)
    status = Column(
        Enum("PENDING_VERIFICATION", "PROCESSING", "COMPLETED", "FAILED"),
        nullable=False,
        server_default="PENDING_VERIFICATION",
    )
    failure_reason = Column(String(255), nullable=True)
    confirmed_at = Column(DateTime, nullable=True)
    completed_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False)
    updated_at = Column(DateTime, nullable=False)

    __table_args__ = (
        Index("idx_acct_del_user_id", "user_id"),
        Index("idx_acct_del_target_status", "target_hash", "status"),
        Index("idx_acct_del_created", "created_at"),
    )


class MediaCleanupTask(Base):
    """Durable, PII-free retry queue for remote/disk property media deletion.

    Inserted atomically inside the account-deletion DB transaction and
    processed immediately post-commit with exponential-backoff retries on
    transient Cloudinary / storage failures.
    """
    __tablename__ = "media_cleanup_tasks"

    id = Column(mysql.BIGINT(unsigned=True), primary_key=True, autoincrement=True)
    public_id = Column(String(255), nullable=False)
    status = Column(
        Enum("PENDING", "PROCESSING", "COMPLETED", "FAILED"),
        nullable=False,
        server_default="PENDING",
    )
    attempts = Column(mysql.INTEGER(unsigned=True), nullable=False, server_default="0")
    last_error = Column(String(255), nullable=True)
    next_attempt_at = Column(DateTime, nullable=False)
    completed_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False)
    updated_at = Column(DateTime, nullable=False)

    __table_args__ = (
        Index("idx_media_cleanup_due", "status", "next_attempt_at"),
    )
