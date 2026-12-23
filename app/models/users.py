from __future__ import annotations
from sqlalchemy import Boolean, Column, Index, String, DateTime, Text, Enum, ForeignKey, text
from sqlalchemy.dialects import mysql
from sqlalchemy.orm import declarative_base
from sqlalchemy.sql import func
Base = declarative_base()
__all__ = ["User", "UserLocation", "Base"]
class User(Base):
    __tablename__ = "users"
    id = Column(mysql.BIGINT(unsigned=True), primary_key=True, autoincrement=True, nullable=False)
    display_name = Column(String(255), nullable=False)
    avatar_url = Column(String(500), nullable=True)
    email = Column(String(255), nullable=True)
    status = Column(Enum("active","suspended","closed"), nullable=False, server_default="active")
    # Exclusive poster capability (NULL = Buyer only). Never set by a mode
    # switch; see services/capabilities.py and migration r8s9t0u1v2w3.
    poster_type = Column(Enum("OWNER","BROKER"), nullable=True)
    owner_payment_prompt_seen_at = Column(DateTime, nullable=True)
    dealer_payment_prompt_seen_at = Column(DateTime, nullable=True)
    deleted_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, server_default=func.current_timestamp(), nullable=False)
    updated_at = Column(mysql.TIMESTAMP(), server_default=text('CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP'), nullable=False)
    
    __table_args__ = (
        Index('idx_users_status', 'status'),
        Index('idx_users_created_at', 'created_at'),
        Index('idx_users_updated_at', 'updated_at'),
    )


class UserLocation(Base):
    """Saved current/preferred location for a user (personalization only, never search gating)."""

    __tablename__ = "user_locations"

    id = Column(mysql.BIGINT(unsigned=True), primary_key=True, autoincrement=True, nullable=False)
    user_id = Column(
        mysql.BIGINT(unsigned=True),
        ForeignKey("users.id", ondelete="CASCADE", onupdate="CASCADE"),
        nullable=False,
        unique=True,
    )
    latitude = Column(mysql.DECIMAL(10, 7), nullable=True)
    longitude = Column(mysql.DECIMAL(10, 7), nullable=True)
    formatted_address = Column(String(500), nullable=True)
    house_or_building = Column(String(150), nullable=True)
    street = Column(String(255), nullable=True)
    locality = Column(String(255), nullable=True)
    sub_locality = Column(String(255), nullable=True)
    city = Column(String(150), nullable=True)
    district = Column(String(150), nullable=True)
    state = Column(String(100), nullable=True)
    postal_code = Column(String(10), nullable=True)
    country = Column(String(100), nullable=False, default="India", server_default="India")
    location_source = Column(
        Enum("GPS", "MANUAL", name="user_location_source"),
        nullable=False,
        default="MANUAL",
        server_default="MANUAL",
    )
    permission_status = Column(
        Enum("GRANTED", "DENIED", "UNAVAILABLE", "SKIPPED", "UNKNOWN", name="user_location_permission_status"),
        nullable=False,
        default="UNKNOWN",
        server_default="UNKNOWN",
    )
    is_verified = Column(Boolean, nullable=False, default=False, server_default="0")
    created_at = Column(DateTime, server_default=func.current_timestamp(), nullable=False)
    updated_at = Column(
        DateTime,
        server_default=func.current_timestamp(),
        onupdate=func.current_timestamp(),
        nullable=False,
    )

    __table_args__ = (
        Index("idx_user_locations_city_state", "city", "state"),
        Index("idx_user_locations_district_state", "district", "state"),
    )
