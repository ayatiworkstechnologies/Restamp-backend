"""Support Email OTP login identity, challenges, and outbox delivery.

Revision ID: l8m9n0o1p2q3
Revises: k7l8m9n0o1p2
Create Date: 2026-12-04

ADDITIVE ONLY:
- Extends ``auth_identities.provider`` enum from ('phone', 'google') to
  ('phone', 'google', 'email') so verified email login identifiers share the
  existing per-provider uniqueness guarantees and never create duplicate users.
- Allows ``email_verification_codes.user_id`` to be NULL and adds ``purpose``
  ('VERIFY' for contact-email verification, 'LOGIN' for email OTP sign-in)
  plus index ``idx_email_codes_email_purpose_created`` so pre-login email
  challenges reuse the existing hashed OTP table safely.
- Allows ``email_outbox.user_id`` to be NULL so new-user email login OTPs can
  be queued and delivered through the existing outbox worker before a ``users``
  row exists.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

revision = "l8m9n0o1p2q3"
down_revision = "k7l8m9n0o1p2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())

    auth_cols = {c["name"]: c for c in insp.get_columns("auth_identities")}
    if "provider" in auth_cols:
        op.alter_column(
            "auth_identities",
            "provider",
            existing_type=mysql.ENUM("phone", "google"),
            type_=mysql.ENUM("phone", "google", "email"),
            nullable=False,
        )

    code_cols = {c["name"]: c for c in insp.get_columns("email_verification_codes")}
    if "user_id" in code_cols and not code_cols["user_id"]["nullable"]:
        op.alter_column(
            "email_verification_codes",
            "user_id",
            existing_type=mysql.BIGINT(unsigned=True),
            nullable=True,
        )
    if "purpose" not in code_cols:
        op.add_column(
            "email_verification_codes",
            sa.Column(
                "purpose",
                sa.String(length=16),
                nullable=False,
                server_default="VERIFY",
            ),
        )
    code_indexes = {idx["name"] for idx in insp.get_indexes("email_verification_codes")}
    if "idx_email_codes_email_purpose_created" not in code_indexes:
        op.create_index(
            "idx_email_codes_email_purpose_created",
            "email_verification_codes",
            ["email", "purpose", "created_at"],
        )

    outbox_cols = {c["name"]: c for c in insp.get_columns("email_outbox")}
    if "user_id" in outbox_cols and not outbox_cols["user_id"]["nullable"]:
        op.alter_column(
            "email_outbox",
            "user_id",
            existing_type=mysql.BIGINT(unsigned=True),
            nullable=True,
        )


def downgrade() -> None:
    insp = sa.inspect(op.get_bind())
    code_indexes = {idx["name"] for idx in insp.get_indexes("email_verification_codes")}
    if "idx_email_codes_email_purpose_created" in code_indexes:
        op.drop_index("idx_email_codes_email_purpose_created", table_name="email_verification_codes")

    code_cols = {c["name"]: c for c in insp.get_columns("email_verification_codes")}
    if "purpose" in code_cols:
        op.drop_column("email_verification_codes", "purpose")
    op.execute(sa.text("DELETE FROM email_verification_codes WHERE user_id IS NULL"))
    op.alter_column(
        "email_verification_codes",
        "user_id",
        existing_type=mysql.BIGINT(unsigned=True),
        nullable=False,
    )

    op.execute(sa.text("DELETE FROM email_outbox WHERE user_id IS NULL"))
    op.alter_column(
        "email_outbox",
        "user_id",
        existing_type=mysql.BIGINT(unsigned=True),
        nullable=False,
    )

    op.execute(sa.text("DELETE FROM auth_identities WHERE provider = 'email'"))
    op.alter_column(
        "auth_identities",
        "provider",
        existing_type=mysql.ENUM("phone", "google", "email"),
        type_=mysql.ENUM("phone", "google"),
        nullable=False,
    )
