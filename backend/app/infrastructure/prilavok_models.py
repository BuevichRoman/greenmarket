"""Database-first mappings for the isolated Prilavok catalog."""

from datetime import datetime
from decimal import Decimal

from sqlalchemy import JSON, ForeignKeyConstraint, Numeric, String, text
from sqlalchemy.dialects.mysql import BIGINT, CHAR, DATETIME, ENUM, INTEGER, VARCHAR
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.database import Base


class PrilavokSubmission(Base):
    __tablename__ = "PrilavokSubmission"

    id: Mapped[int] = mapped_column(BIGINT(unsigned=True), primary_key=True, autoincrement=True)
    seller_id: Mapped[int] = mapped_column(BIGINT(unsigned=True))
    submission_id: Mapped[str] = mapped_column(CHAR(36, charset="ascii", collation="ascii_bin"))
    telegram_user_id: Mapped[int] = mapped_column(BIGINT(unsigned=True))
    fingerprint: Mapped[str] = mapped_column(CHAR(64, charset="ascii", collation="ascii_bin"))
    status: Mapped[str] = mapped_column(ENUM("pending", "saved"), server_default="pending")
    # MySQL DATETIME values are read as naive UTC.
    created_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), server_default=text("(UTC_TIMESTAMP(6))"))
    last_attempt_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), server_default=text("(UTC_TIMESTAMP(6))"))
    saved_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=6))


class PrilavokOffer(Base):
    __tablename__ = "PrilavokOffer"
    __table_args__ = (
        ForeignKeyConstraint(
            ("submission_id", "seller_id"),
            ("PrilavokSubmission.id", "PrilavokSubmission.seller_id"),
            ondelete="RESTRICT",
        ),
    )

    offer_id: Mapped[int] = mapped_column(BIGINT(unsigned=True), primary_key=True, autoincrement=True)
    # This FK stores the database row ID. The submission's public ID is a UUID.
    submission_id: Mapped[int] = mapped_column(BIGINT(unsigned=True))
    seller_id: Mapped[int] = mapped_column(BIGINT(unsigned=True))
    draft_item_id: Mapped[str] = mapped_column(VARCHAR(64, charset="ascii", collation="ascii_bin"))
    product_id: Mapped[int | None] = mapped_column(BIGINT(unsigned=True))
    name: Mapped[str] = mapped_column(String(200))
    price: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    currency: Mapped[str | None] = mapped_column(CHAR(3, charset="ascii", collation="ascii_bin"))
    stock: Mapped[Decimal | None] = mapped_column(Numeric(12, 3))
    unit: Mapped[str | None] = mapped_column(String(30))
    variety: Mapped[str | None] = mapped_column(String(200))
    category_label: Mapped[str | None] = mapped_column(String(200))
    photo_key: Mapped[str | None] = mapped_column(String(500))
    version: Mapped[int] = mapped_column(INTEGER(unsigned=True), server_default="1")
    availability_status: Mapped[str | None] = mapped_column(ENUM("AVAILABLE", "OUT_OF_STOCK", "TEMPORARILY_UNAVAILABLE"))
    stock_unit: Mapped[str | None] = mapped_column(ENUM("kg", "g", "pcs", "pack"))
    edited_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=6))
    archived_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=6))
    # NULL projects an existing single photo. An empty array records an empty edited gallery.
    gallery: Mapped[list[dict] | None] = mapped_column(JSON(none_as_null=True))


class PrilavokCatalogState(Base):
    # Access code writes the participation columns directly.
    __tablename__ = "PrilavokSellerMarket"

    seller_id: Mapped[int] = mapped_column(BIGINT(unsigned=True), primary_key=True)
    catalog_status: Mapped[str] = mapped_column(ENUM("ACTIVE", "PAUSED", "ARCHIVED"), server_default="ACTIVE")
    catalog_version: Mapped[int] = mapped_column(INTEGER(unsigned=True), server_default="1")


class PrilavokCatalogOperation(Base):
    __tablename__ = "PrilavokCatalogOperation"

    id: Mapped[int] = mapped_column(BIGINT(unsigned=True), primary_key=True, autoincrement=True)
    seller_id: Mapped[int] = mapped_column(BIGINT(unsigned=True))
    offer_id: Mapped[int | None] = mapped_column(BIGINT(unsigned=True))
    idempotency_key: Mapped[str] = mapped_column(VARCHAR(128, charset="ascii", collation="ascii_bin"))
    fingerprint: Mapped[str] = mapped_column(CHAR(64, charset="ascii", collation="ascii_bin"))
    actor_id: Mapped[int] = mapped_column(BIGINT(unsigned=True))
    recorded_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6))
    product_name_snapshot: Mapped[str | None] = mapped_column(String(200))
    events: Mapped[list[dict]] = mapped_column(JSON)
