from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

from app.api.v1.prilavok_schemas import (
    OfferItem,
    Price,
    RecordId,
    clean_amount,
    clean_offer_name,
    clean_optional_offer_text,
)
from app.core.config import PrilavokCurrency

CatalogStatus = Literal["ACTIVE", "PAUSED", "ARCHIVED"]
Availability = Literal["AVAILABLE", "OUT_OF_STOCK", "TEMPORARILY_UNAVAILABLE"]
StockUnit = Literal["kg", "g", "pcs", "pack"]
Version = Annotated[int, Field(ge=1, le=2**32 - 1)]
IdempotencyKey = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_:.~-]{1,128}$")]
PhotoId = Annotated[str, StringConstraints(pattern=r"^(legacy|[0-9a-f]{64})$")]


class MutationKey(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    idempotency_key: IdempotencyKey


class VersionedMutation(MutationKey):
    expected_version: Version


class SetCatalogStatus(VersionedMutation):
    status: CatalogStatus


class EditableOffer(MutationKey):
    name: str | None = Field(default=None, max_length=200)
    price: Price = None
    currency: PrilavokCurrency | None = None
    stock: Decimal | None = None
    stock_unit: StockUnit | None = None
    availability_status: Availability | None = None
    unit: str | None = Field(default=None, max_length=30)
    variety: str | None = Field(default=None, max_length=200)
    category_label: str | None = Field(default=None, max_length=200)

    @field_validator("name", mode="before")
    @classmethod
    def validate_name(cls, value):
        return clean_offer_name(value)

    @field_validator("unit", "variety", "category_label", mode="before")
    @classmethod
    def normalize_text(cls, value):
        return clean_optional_offer_text(value)

    @field_validator("stock", mode="before")
    @classmethod
    def parse_stock(cls, value):
        return clean_amount(value, digits=9, scale=3)

    @field_validator("availability_status")
    @classmethod
    def require_availability_value(cls, value):
        if value is None:
            raise ValueError("Availability status cannot be null")
        return value


class OfferCreate(EditableOffer):
    name: str = Field(max_length=200)

    @model_validator(mode="after")
    def check_currency(self):
        if (self.price is None) != (self.currency is None):
            raise ValueError("Price and currency must both be specified or both absent")
        return self


class EditOffer(EditableOffer, VersionedMutation):
    @model_validator(mode="after")
    def check_changes(self):
        fields = self.model_fields_set - {"idempotency_key", "expected_version"}
        if not fields:
            raise ValueError("At least one changed field is required")
        if "currency" in fields and "price" not in fields:
            raise ValueError("Currency requires a price")
        if "currency" in fields and (self.price is None) != (self.currency is None):
            raise ValueError("An explicit currency must match whether the price is known")
        return self


class EditPhotos(VersionedMutation):
    order: list[PhotoId] | None = Field(default=None, max_length=50)
    primary: PhotoId | None = None
    remove: PhotoId | None = None

    @model_validator(mode="after")
    def require_one_operation(self):
        operations = self.model_fields_set - {"idempotency_key", "expected_version"}
        if len(operations) != 1 or getattr(self, next(iter(operations))) is None:
            raise ValueError("Exactly one gallery operation is required")
        return self


class OfferPhoto(BaseModel):
    photo_id: PhotoId
    url: str
    sort_order: int
    is_primary: bool
    created_at: datetime


class ManagedOffer(OfferItem):
    version: Version
    availability_status: Availability
    stock_unit: StockUnit | None
    created_at: datetime
    updated_at: datetime
    photos: list[OfferPhoto]


class ManagedCatalog(BaseModel):
    seller_id: RecordId
    name: str
    market_name: str | None
    currency: PrilavokCurrency | None
    status: CatalogStatus
    version: Version
    items: list[ManagedOffer]
    next_after: RecordId | None


class OfferMutationResult(BaseModel):
    offer_id: RecordId


class StatusMutationResult(BaseModel):
    ok: Literal[True] = True


class CatalogHistoryEvent(BaseModel):
    event_id: str
    idempotency_key: str
    offer_id: RecordId | None
    event_type: Literal[
        "PRODUCT_CREATED", "PRODUCT_UPDATED", "PRODUCT_DELETED", "PRICE_CHANGED",
        "STOCK_CHANGED", "AVAILABILITY_CHANGED", "CATALOG_STATUS_CHANGED",
    ]
    old_value: str | dict | None
    new_value: str | dict | None
    timestamp: datetime
    actor_id: RecordId
    product_name_snapshot: str | None


class CatalogHistory(BaseModel):
    items: list[CatalogHistoryEvent]
