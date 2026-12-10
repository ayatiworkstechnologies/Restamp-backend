"""Add entity_id, ip_address, request_id and indexes to audit_logs.

Revision ID: w9x0y1z2a3b4
Revises: v8w9x0y1z2a3
Create Date: 2026-12-10
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

revision = "w9x0y1z2a3b4"
down_revision = "v8w9x0y1z2a3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("audit_logs", sa.Column("entity_id", mysql.BIGINT(unsigned=True), nullable=True))
    op.add_column("audit_logs", sa.Column("ip_address", sa.String(64), nullable=True))
    op.add_column("audit_logs", sa.Column("request_id", sa.String(64), nullable=True))
    op.create_index("idx_audit_logs_action_created", "audit_logs", ["action", "created_at"])
    op.create_index("idx_audit_logs_entity", "audit_logs", ["entity", "entity_id"])
    op.create_index("idx_audit_logs_created", "audit_logs", ["created_at"])


def downgrade() -> None:
    op.drop_index("idx_audit_logs_created", table_name="audit_logs")
    op.drop_index("idx_audit_logs_entity", table_name="audit_logs")
    op.drop_index("idx_audit_logs_action_created", table_name="audit_logs")
    op.drop_column("audit_logs", "request_id")
    op.drop_column("audit_logs", "ip_address")
    op.drop_column("audit_logs", "entity_id")
