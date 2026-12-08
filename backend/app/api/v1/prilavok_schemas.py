import re
import unicodedata
from decimal import Decimal
from typing import Annotated

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StringConstraints, ValidationInfo, field_validator
from pydantic_core import PydanticCustomError

from app.application.prilavok_access import MAX_ID
from app.core.config import PrilavokCurrency

RecordId = Annotated[int, Field(ge=1, le=MAX_ID)]
SubmissionId = Annotated[str, StringConstraints(
    pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$",
)]
DraftItemId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,64}$")]
PhotoField = Annotated[str, StringConstraints(pattern=r"^photo_([1-9]|[1-4][0-9]|50)$")]


def clean_text(value: str) -> str:
    normalized = unicodedata.normalize("NFC", value).strip()
    try:
        normalized.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("Invalid Unicode text") from exc
    return normalized


def clean_amount(value, *, digits: int, scale: int) -> Decimal | None:
    if value is None:
        return None
    if not isinstance(value, str) or re.fullmatch(rf"[0-9]{{1,{digits}}}(\.[0-9]{{1,{scale}}})?", value) is None:
        raise PydanticCustomError("invalid_decimal", "Invalid decimal string")
    return Decimal(value).quantize(Decimal(1).scaleb(-scale))


def clean_price(value) -> Decimal | None:
    return clean_amount(value, digits=10, scale=2)


def clean_offer_name(value):
    if isinstance(value, str):
        value = clean_text(value)
    if value is None or value == "":
        raise PydanticCustomError("required", "Name is required")
    return value


def clean_optional_offer_text(value):
    return (clean_text(value) or None) if isinstance(value, str) else value


Price = Annotated[Decimal | None, BeforeValidator(clean_price, json_schema_input_type=str | None)]


class ManifestItem(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    draft_item_id: DraftItemId
    name: str = Field(max_length=200)
    product_id: RecordId | None = None
    price: Price = None
    currency: PrilavokCurrency | None = Field(default=None, validate_default=True)
    stock: Decimal | None = None
    unit: str | None = Field(default=None, max_length=30)
    variety: str | None = Field(default=None, max_length=200)
    category_label: str | None = Field(default=None, max_length=200)
    photo_field: PhotoField | None = None

    @field_validator("name", mode="before")
    @classmethod
    def clean_name(cls, value):
        return clean_offer_name(value)

    @field_validator("unit", "variety", "category_label", mode="before")
    @classmethod
    def clean_optional_text(cls, value):
        return clean_optional_offer_text(value)

    @field_validator("stock", mode="before")
    @classmethod
    def clean_stock(cls, value):
        return clean_amount(value, digits=9, scale=3)

    @field_validator("currency")
    @classmethod
    def clean_currency(cls, value, info: ValidationInfo):
        if info.data.get("price") is not None:
            if value is None:
                raise PydanticCustomError("required", "Currency is required when price is set")
            return value
        return None


class SubmissionManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    submission_id: SubmissionId
    items: list[ManifestItem] = Field(min_length=1, max_length=50)


class OfferItem(BaseModel):
    offer_id: RecordId
    product_id: RecordId | None
    name: str
    price: str | None
    currency: PrilavokCurrency | None
    stock: str | None
    unit: str | None
    variety: str | None
    category_label: str | None
    photo_url: str | None


class OfferPage(BaseModel):
    items: list[OfferItem]
    next_after: RecordId | None


class OfferPricePatch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    price: Price
    currency: PrilavokCurrency | None = None

    @field_validator("currency")
    @classmethod
    def check_currency(cls, value, info: ValidationInfo):
        if "price" in info.data and (info.data["price"] is None) != (value is None):
            raise ValueError("An explicit currency must match whether the price is known")
        return value


class OfferPrice(BaseModel):
    offer_id: RecordId
    price: str | None
    currency: PrilavokCurrency | None


class ProductSuggestion(BaseModel):
    product_id: RecordId
    name: str
    product_group_id: RecordId
    product_group_name: str


class ProductSuggestions(BaseModel):
    items: list[ProductSuggestion]


class SavedItem(BaseModel):
    draft_item_id: DraftItemId
    offer_id: RecordId


class SubmissionResult(BaseModel):
    submission_id: SubmissionId
    items: list[SavedItem]
