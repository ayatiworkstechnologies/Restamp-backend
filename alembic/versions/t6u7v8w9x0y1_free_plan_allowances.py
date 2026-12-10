"""Free-plan allowance configuration & Dealer/Owner free-usage attribution.

Revision ID: t6u7v8w9x0y1
Revises: s5t6u7v8w9x0
Create Date: 2026-12-10

ADDITIVE & REVERSIBLE:
- free_plan_allowances: runtime admin-configurable limits for OWNER (seeded 2),
  BUYER (seeded 3) and BROKER (seeded 1).
- dealer_free_pin_grants: tracks free PIN-group slots granted to each dealer so
  increasing/decreasing the free Dealer allowance applies to existing and new
  dealers without touching paid PIN subscriptions.
- property_listings.subscription_id: separates paid-plan posts from free-allowance
  posts so expired paid Owners become eligible for remaining free posts without
  counting their past paid-plan listings.
- contact_credit_accounts: widens ck_contact_free_used_range (<=3) to
  ck_contact_free_used_nonneg (>=0) so admin can raise/lower Buyer free credits.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

revision = "t6u7v8w9x0y1"
down_revision = "s5t6u7v8w9x0"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "free_plan_allowances",
        sa.Column(
            "role",
            sa.Enum("OWNER", "BUYER", "BROKER"),
            primary_key=True,
            nullable=False,
        ),
        sa.Column("allowance_limit", sa.Integer(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column(
            "updated_by_user_id",
            mysql.BIGINT(unsigned=True),
            sa.ForeignKey("users.id", ondelete="SET NULL", onupdate="CASCADE"),
            nullable=True,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(),
            server_default=sa.func.current_timestamp(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(),
            server_default=sa.func.current_timestamp(),
            nullable=False,
        ),
    )

    op.create_table(
        "dealer_free_pin_grants",
        sa.Column("id", mysql.BIGINT(unsigned=True), primary_key=True, autoincrement=True),
        sa.Column(
            "user_id",
            mysql.BIGINT(unsigned=True),
            sa.ForeignKey("users.id", ondelete="CASCADE", onupdate="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "group_id",
            mysql.BIGINT(unsigned=True),
            sa.ForeignKey("agent_location_groups.id", ondelete="RESTRICT", onupdate="CASCADE"),
            nullable=False,
        ),
        sa.Column("pincode", sa.String(6), nullable=False),
        sa.Column(
            "postcode_id",
            mysql.BIGINT(unsigned=True),
            sa.ForeignKey("postcodes.id", ondelete="RESTRICT", onupdate="CASCADE"),
            nullable=True,
        ),
        sa.Column(
            "subscription_id",
            mysql.BIGINT(unsigned=True),
            sa.ForeignKey("subscriptions.id", ondelete="SET NULL", onupdate="CASCADE"),
            nullable=True,
        ),
        sa.Column(
            "granted_at",
            sa.DateTime(),
            server_default=sa.func.current_timestamp(),
            nullable=False,
        ),
        sa.Column("revoked_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("user_id", "group_id", name="uk_dealer_free_pin_user_group"),
    )
    op.create_index(
        "idx_dealer_free_pin_user",
        "dealer_free_pin_grants",
        ["user_id", "revoked_at"],
    )

    op.add_column(
        "property_listings",
        sa.Column("subscription_id", mysql.BIGINT(unsigned=True), nullable=True),
    )
    op.create_foreign_key(
        "fk_property_listings_subscription",
        "property_listings",
        "subscriptions",
        ["subscription_id"],
        ["id"],
        ondelete="SET NULL",
        onupdate="CASCADE",
    )
    op.create_index(
        "idx_property_listings_sub", "property_listings", ["subscription_id"]
    )

    op.drop_constraint(
        "ck_contact_free_used_range", "contact_credit_accounts", type_="check"
    )
    op.create_check_constraint(
        "ck_contact_free_used_nonneg",
        "contact_credit_accounts",
        "free_unlocks_used >= 0",
    )

    conn = op.get_bind()
    conn.execute(
        sa.text(
            "INSERT INTO free_plan_allowances (role, allowance_limit, version) "
            "VALUES ('OWNER', 2, 1), ('BUYER', 3, 1), ('BROKER', 1, 1)"
        )
    )

    # Best-effort attribution of existing paid OWNER listings using recorded cycle baselines
    # (never touches listings created before any paid OWNER subscription).
    cycle_rows = conn.execute(
        sa.text(
            """
            SELECT s.id AS sub_id, s.user_id AS user_id,
                   CAST(JSON_UNQUOTE(JSON_EXTRACT(al.after_json, '$.baseline_max_listing_id')) AS UNSIGNED) AS base_id
            FROM subscriptions s
            JOIN plans p ON p.id = s.plan_id
            JOIN audit_logs al
              ON al.user_id = s.user_id
             AND al.action = 'OWNER_PLAN_CYCLE_STARTED'
             AND al.entity = CONCAT('subscription:', s.id)
            WHERE p.role = 'OWNER'
            ORDER BY s.user_id ASC, base_id ASC, s.id ASC
            """
        )
    ).fetchall()
    by_user: dict[int, list[tuple[int, int]]] = {}
    for row in cycle_rows:
        by_user.setdefault(int(row.user_id), []).append((int(row.sub_id), int(row.base_id or 0)))
    for uid, cycles in by_user.items():
        for idx, (sub_id, base_id) in enumerate(cycles):
            next_base = cycles[idx + 1][1] if idx + 1 < len(cycles) else None
            if next_base is not None:
                conn.execute(
                    sa.text(
                        "UPDATE property_listings SET subscription_id = :sid "
                        "WHERE user_id = :uid AND subscription_id IS NULL "
                        "AND id > :lo AND id <= :hi"
                    ),
                    {"sid": sub_id, "uid": uid, "lo": base_id, "hi": next_base},
                )
            else:
                conn.execute(
                    sa.text(
                        "UPDATE property_listings SET subscription_id = :sid "
                        "WHERE user_id = :uid AND subscription_id IS NULL AND id > :lo"
                    ),
                    {"sid": sub_id, "uid": uid, "lo": base_id},
                )

    # Backfill dealer_free_pin_grants for existing RESTAMP_AGENT_TRIAL grants.
    conn.execute(
        sa.text(
            """
            INSERT IGNORE INTO dealer_free_pin_grants
                (user_id, group_id, pincode, postcode_id, subscription_id, granted_at)
            SELECT DISTINCT
                bpa.broker_user_id,
                alg.id,
                alg.pincode,
                bpa.postcode_id,
                sub.id,
                bpa.granted_at
            FROM broker_postcode_access_current bpa
            JOIN agent_location_groups alg ON alg.postcode_id = bpa.postcode_id
            JOIN subscriptions sub ON sub.user_id = bpa.broker_user_id
            JOIN plans p ON p.id = sub.plan_id AND p.code = 'RESTAMP_AGENT_TRIAL'
            WHERE bpa.expires_at IS NULL
            """
        )
    )


def downgrade():
    conn = op.get_bind()
    conn.execute(
        sa.text(
            "UPDATE contact_credit_accounts SET free_unlocks_used = 3 WHERE free_unlocks_used > 3"
        )
    )
    op.drop_constraint(
        "ck_contact_free_used_nonneg", "contact_credit_accounts", type_="check"
    )
    op.create_check_constraint(
        "ck_contact_free_used_range",
        "contact_credit_accounts",
        "free_unlocks_used >= 0 AND free_unlocks_used <= 3",
    )
    op.drop_constraint(
        "fk_property_listings_subscription", "property_listings", type_="foreignkey"
    )
    op.drop_index("idx_property_listings_sub", table_name="property_listings")
    op.drop_column("property_listings", "subscription_id")
    op.drop_index("idx_dealer_free_pin_user", table_name="dealer_free_pin_grants")
    op.drop_table("dealer_free_pin_grants")
    op.drop_table("free_plan_allowances")
