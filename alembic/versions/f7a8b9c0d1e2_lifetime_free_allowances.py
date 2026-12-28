"""Enforce lifetime (no-expiry) free allowances without overwriting Admin config.

Revision ID: f7a8b9c0d1e2
Revises: d6e7f8a9b0c1
Create Date: 2026-12-28

Data-only, idempotent, forward-only migration:
- Sets RESTAMP_BUYER_FREE duration_days = NULL and initializes lead_limit = 3
  only when NULL (preserves any existing Admin-configured limit).
- Sets RESTAMP_OWNER_FREE duration_days = NULL and initializes listing_limit = 3
  only when NULL (preserves any existing Admin-configured limit).
- Inserts missing free_plan_allowances fallback rows for BUYER = 3 and OWNER = 3
  via INSERT IGNORE (never overwrites existing Admin-configured values).
- Clears end_date and snapshot_duration_days on ACTIVE RESTAMP_BUYER_FREE and
  RESTAMP_OWNER_FREE subscription rows so legacy expiry stamps cannot expire
  lifetime free allowances.

NEVER modifies:
- existing Admin-configured allowance values or plan limits
- contact_credit_accounts consumption history
- property_listings
- paid subscriptions or payment records
- CANCELLED or suspended subscriptions
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "f7a8b9c0d1e2"
down_revision = "d6e7f8a9b0c1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1. Canonical free plans: lifetime (NULL duration). Preserve any existing
    #    Admin-configured lead_limit / listing_limit; only initialize NULLs to 3.
    op.execute(
        sa.text(
            "UPDATE plans "
            "SET duration_days = NULL, lead_limit = COALESCE(lead_limit, 3) "
            "WHERE code = 'RESTAMP_BUYER_FREE'"
        )
    )
    op.execute(
        sa.text(
            "UPDATE plans "
            "SET duration_days = NULL, listing_limit = COALESCE(listing_limit, 3) "
            "WHERE code = 'RESTAMP_OWNER_FREE'"
        )
    )

    # 2. Global free-plan allowance fallback rows: seed missing rows to 3 only.
    #    Never overwrite existing Admin-configured allowance_limit values.
    op.execute(
        sa.text(
            "INSERT IGNORE INTO free_plan_allowances (role, allowance_limit, version) "
            "VALUES ('BUYER', 3, 1), ('OWNER', 3, 1)"
        )
    )

    # 3. Remove artificial expiry stamps from ACTIVE legacy Buyer and Owner
    #    free subscriptions. Leaves CANCELLED/suspended/EXPIRED history, paid
    #    subscriptions, contact_credit_accounts, and property_listings untouched.
    op.execute(
        sa.text(
            "UPDATE subscriptions s "
            "JOIN plans p ON p.id = s.plan_id "
            "SET s.end_date = NULL, s.snapshot_duration_days = NULL "
            "WHERE p.code IN ('RESTAMP_BUYER_FREE', 'RESTAMP_OWNER_FREE') "
            "  AND s.status = 'ACTIVE' "
            "  AND (s.end_date IS NOT NULL OR s.snapshot_duration_days IS NOT NULL)"
        )
    )


def downgrade() -> None:
    # Intentionally a no-op: restoring a 15-day expiry or removing fallback
    # rows would conflict with the confirmed lifetime policy.
    pass
