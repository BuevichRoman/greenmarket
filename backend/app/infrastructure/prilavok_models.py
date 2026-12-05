"""Database-first mappings for the isolated catalog in migration 023."""

from datetime import datetime
from decimal import Decimal

from sqlalchemy import ForeignKeyConstraint, Numeric, String, text
from sqlalchemy.dialects.mysql import BIGINT, CHAR, DATETIME, ENUM, VARCHAR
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
