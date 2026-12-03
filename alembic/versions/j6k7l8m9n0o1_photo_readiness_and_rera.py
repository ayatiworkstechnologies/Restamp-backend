"""Photo-upload readiness, per-photo upload keys, and optional RERA registration.

Revision ID: j6k7l8m9n0o1
Revises: i5j6k7l8m9n0

property_listings
  photos_expected     SMALLINT UNSIGNED NULL  photos the client declared it will
                                              upload for this listing
  photos_confirmed_at DATETIME NULL           when the server confirmed every
                                              declared photo is stored
  rera_status         ENUM('YES','NO') NULL   owner's explicit answer
  rera_number         VARCHAR(64) NULL        only when rera_status = 'YES'

property_media
  client_upload_id    VARCHAR(64) NULL        client key of one photo upload, so
                                              a retried upload never stores the
                                              same photo twice
  uk_property_media_client_upload (property_listing_id, client_upload_id)

Additive only. Every existing row gets NULL:
- photos_expected NULL marks a legacy listing (or an old client). Those keep the
  existing auto-verification rules (>= 1 accessible photo), so no verified or
  pending listing changes state because of this migration.
- rera_status NULL means "not answered" (historical listings).
- client_upload_id NULL never collides (MySQL unique indexes allow many NULLs).
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

revision = "j6k7l8m9n0o1"
down_revision = "i5j6k7l8m9n0"
branch_labels = None
depends_on = None

_LISTING_COLUMNS = (
    ("photos_expected", lambda: sa.Column("photos_expected", mysql.SMALLINT(unsigned=True), nullable=True)),
    ("photos_confirmed_at", lambda: sa.Column("photos_confirmed_at", sa.DateTime(), nullable=True)),
    ("rera_status", lambda: sa.Column("rera_status", sa.Enum("YES", "NO", name="rera_status"), nullable=True)),
    ("rera_number", lambda: sa.Column("rera_number", sa.String(length=64), nullable=True)),
)
_MEDIA_UK = "uk_property_media_client_upload"


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    cols = {c["name"] for c in insp.get_columns("property_listings")}
    for name, build in _LISTING_COLUMNS:
        if name not in cols:
            op.add_column("property_listings", build())

    media_cols = {c["name"] for c in insp.get_columns("property_media")}
    if "client_upload_id" not in media_cols:
        op.add_column("property_media", sa.Column("client_upload_id", sa.String(length=64), nullable=True))
    uks = {u["name"] for u in insp.get_unique_constraints("property_media")}
    idx = {i["name"] for i in insp.get_indexes("property_media")}
    if _MEDIA_UK not in uks and _MEDIA_UK not in idx:
        op.create_unique_constraint(_MEDIA_UK, "property_media", ["property_listing_id", "client_upload_id"])


def downgrade() -> None:
    insp = sa.inspect(op.get_bind())
    uks = {u["name"] for u in insp.get_unique_constraints("property_media")}
    idx = {i["name"] for i in insp.get_indexes("property_media")}
    if _MEDIA_UK in uks or _MEDIA_UK in idx:
        # The FK on property_listing_id needs an index. InnoDB drops its
        # implicit FK index once this composite key (leading column
        # property_listing_id) exists, so give the FK a plain index back
        # before dropping the composite one (MySQL error 1553 otherwise).
        covering = [
            i for i in insp.get_indexes("property_media")
            if i["name"] != _MEDIA_UK and (i.get("column_names") or [None])[0] == "property_listing_id"
        ]
        if not covering:
            op.create_index("property_listing_id", "property_media", ["property_listing_id"])
        op.drop_constraint(_MEDIA_UK, "property_media", type_="unique")
    media_cols = {c["name"] for c in insp.get_columns("property_media")}
    if "client_upload_id" in media_cols:
        op.drop_column("property_media", "client_upload_id")

    cols = {c["name"] for c in insp.get_columns("property_listings")}
    for name, _ in reversed(_LISTING_COLUMNS):
        if name in cols:
            op.drop_column("property_listings", name)
