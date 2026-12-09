"""Add independent persistent first-login payment-prompt timestamps per user.

Revision ID: m9n0o1p2q3r4
Revises: l8m9n0o1p2q3
Create Date: 2026-12-07

ADDITIVE ONLY:
- Adds ``users.owner_payment_prompt_seen_at`` (DATETIME NULL)
- Adds ``users.dealer_payment_prompt_seen_at`` (DATETIME NULL)

Backfill (returning existing accounts only — independent per role):
- Marks ``owner_payment_prompt_seen_at`` for pre-migration accounts that already
  hold historical Owner evidence: explicit ``poster_type='OWNER'``, existing
  ``property_listings``, ``listing_drafts``, OWNER-role subscriptions, or a
  completed profile carrying OWNER in ``role_history`` / ``user_current_role``.
- Marks ``dealer_payment_prompt_seen_at`` independently for pre-migration
  accounts that already hold historical Dealer evidence: explicit
  ``poster_type='BROKER'``, ``broker_postcode_access_history``,
  ``dealer_pin_subscriptions``, BROKER-role subscriptions, or a completed
  profile carrying BROKER in ``role_history`` / ``user_current_role``.
- Never marks one role because of the other role or Buyer activity.
- Does not touch subscriptions, payments, or Email OTP tables.
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "m9n0o1p2q3r4"
down_revision = "l8m9n0o1p2q3"
branch_labels = None
depends_on = None

_COMPLETED_PROFILE = (
    "TRIM(u.display_name) <> '' "
    "AND u.display_name NOT REGEXP '^\\\\+?[0-9]{10,15}$'"
)

_OWNER_EVIDENCE = (
    "(u.poster_type = 'OWNER'"
    " OR EXISTS (SELECT 1 FROM property_listings l WHERE l.user_id = u.id)"
    " OR EXISTS (SELECT 1 FROM listing_drafts d WHERE d.user_id = u.id)"
    " OR EXISTS (SELECT 1 FROM subscriptions s JOIN plans p ON p.id = s.plan_id"
    " WHERE s.user_id = u.id AND p.role = 'OWNER')"
    f" OR (({_COMPLETED_PROFILE}) AND ("
    "   EXISTS (SELECT 1 FROM role_history rh WHERE rh.user_id = u.id AND rh.role = 'OWNER')"
    "   OR EXISTS (SELECT 1 FROM user_current_role cr WHERE cr.user_id = u.id AND cr.role = 'OWNER')"
    " )))"
)

_DEALER_EVIDENCE = (
    "(u.poster_type = 'BROKER'"
    " OR EXISTS (SELECT 1 FROM broker_postcode_access_history b WHERE b.broker_user_id = u.id)"
    " OR EXISTS (SELECT 1 FROM dealer_pin_subscriptions dps WHERE dps.user_id = u.id)"
    " OR EXISTS (SELECT 1 FROM subscriptions s JOIN plans p ON p.id = s.plan_id"
    " WHERE s.user_id = u.id AND p.role = 'BROKER')"
    f" OR (({_COMPLETED_PROFILE}) AND ("
    "   EXISTS (SELECT 1 FROM role_history rh WHERE rh.user_id = u.id AND rh.role = 'BROKER')"
    "   OR EXISTS (SELECT 1 FROM user_current_role cr WHERE cr.user_id = u.id AND cr.role = 'BROKER')"
    " )))"
)


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    user_cols = {c["name"] for c in insp.get_columns("users")}

    if "owner_payment_prompt_seen_at" not in user_cols:
        op.add_column(
            "users",
            sa.Column("owner_payment_prompt_seen_at", sa.DateTime(), nullable=True),
        )
    if "dealer_payment_prompt_seen_at" not in user_cols:
        op.add_column(
            "users",
            sa.Column("dealer_payment_prompt_seen_at", sa.DateTime(), nullable=True),
        )

    op.execute(
        "UPDATE users u "
        "SET u.owner_payment_prompt_seen_at = COALESCE(u.created_at, CURRENT_TIMESTAMP) "
        f"WHERE u.owner_payment_prompt_seen_at IS NULL AND {_OWNER_EVIDENCE}"
    )
    op.execute(
        "UPDATE users u "
        "SET u.dealer_payment_prompt_seen_at = COALESCE(u.created_at, CURRENT_TIMESTAMP) "
        f"WHERE u.dealer_payment_prompt_seen_at IS NULL AND {_DEALER_EVIDENCE}"
    )


def downgrade() -> None:
    insp = sa.inspect(op.get_bind())
    user_cols = {c["name"] for c in insp.get_columns("users")}

    if "dealer_payment_prompt_seen_at" in user_cols:
        op.drop_column("users", "dealer_payment_prompt_seen_at")
    if "owner_payment_prompt_seen_at" in user_cols:
        op.drop_column("users", "owner_payment_prompt_seen_at")
