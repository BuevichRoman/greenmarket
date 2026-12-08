import json
import re
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from time import monotonic
from typing import Annotated

from anyio import fail_after, to_thread
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import ValidationError
from python_multipart import MultipartParser
from python_multipart.exceptions import MultipartParseError
from python_multipart.multipart import parse_options_header
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers, UploadFile
from starlette.requests import ClientDisconnect

from app.api.v1.prilavok_access import Cursor, PageLimit, PrilavokActor, PrilavokRoute, RouteId, require_prilavok_seller
from app.api.v1.prilavok_schemas import (
    OfferItem,
    OfferPage,
    OfferPrice,
    OfferPricePatch,
    ProductSuggestion,
    ProductSuggestions,
    SavedItem,
    SubmissionManifest,
    SubmissionResult,
)
from app.application.prilavok_access import PrilavokAccessError, PrilavokSeller, not_found
from app.application.prilavok_submission import (
    PrilavokSubmissionService,
    SubmissionItem,
    SubmissionPhoto,
    invalid_submission,
    temporary_failure,
)
from app.core.config import settings
from app.infrastructure.database import SessionLocal, get_session
from app.infrastructure.repositories.prilavok_catalog_repository import PrilavokCatalogRepository, PrilavokOfferInput
from app.platform.photo_storage import PrilavokPhotoStorage
from app.platform.photo_upload import PhotoUploadError, read_validated_photo

MAX_BODY_BYTES = 32 * 1024 * 1024
MAX_MANIFEST_BYTES = 64 * 1024
PROCESSING_SECONDS = 55

router = APIRouter(prefix="/api/v1/prilavok/sellers/{seller_id}", tags=["prilavok"], route_class=PrilavokRoute)
SellerScope = Annotated[PrilavokSeller, Depends(require_prilavok_seller)]
Database = Annotated[Session, Depends(get_session)]


def private_photo_storage() -> PrilavokPhotoStorage:
    return PrilavokPhotoStorage(
        bucket=settings.prilavok_s3_bucket, region=settings.s3_region, endpoint_url=settings.s3_endpoint_url,
    )


@router.get("/offers", response_model=OfferPage)
def list_offers(
    seller: SellerScope, session: Database, response: Response, limit: PageLimit = 50, after_id: Cursor | None = None,
) -> OfferPage:
    rows = PrilavokCatalogRepository(session).list_offers(seller.seller_id, after_id=after_id, limit=limit + 1)
    rows_on_page = rows[:limit]
    try:
        storage = private_photo_storage() if any(row.photo_key for row in rows_on_page) else None
        items = [OfferItem(
            offer_id=row.offer_id, product_id=row.product_id, name=row.name,
            price=str(row.price) if row.price is not None else None, currency=row.currency,
            stock=str(row.stock) if row.stock is not None else None,
            unit=row.unit, variety=row.variety, category_label=row.category_label,
            photo_url=storage.signed_url(row.photo_key) if storage and row.photo_key else None,
        ) for row in rows_on_page]
    except (BotoCoreError, ClientError, ValueError) as exc:
        raise temporary_failure() from exc
    response.headers["Cache-Control"] = "private, no-store"
    return OfferPage(items=items, next_after=rows_on_page[-1].offer_id if len(rows) > limit else None)


@router.patch("/offers/{offer_id}/price", response_model=OfferPrice)
def patch_offer_price(
    offer_id: RouteId, body: OfferPricePatch, seller: SellerScope, session: Database, response: Response,
) -> OfferPrice:
    offer = PrilavokCatalogRepository(session).lock_offer(seller.seller_id, offer_id)
    if offer is None:
        raise not_found()

    currency = None
    if body.price is not None:
        currency = offer.currency or body.currency
        if currency is None:
            raise PrilavokAccessError(422, "VALIDATION_ERROR", "Укажите валюту для ранее неизвестной цены")
        if body.currency is not None and body.currency != currency:
            raise PrilavokAccessError(422, "VALIDATION_ERROR", "Валюта должна совпадать с валютой позиции")

    offer.price = body.price
    offer.currency = currency
    result = OfferPrice(offer_id=offer_id, price=str(body.price) if body.price is not None else None, currency=currency)
    session.commit()
    response.headers["Cache-Control"] = "private, no-store"
    return result


@router.get("/product-suggestions", response_model=ProductSuggestions)
def suggest_products(
    seller: SellerScope, session: Database, q: Annotated[str, Query()], limit: Annotated[int, Query(ge=1, le=30)] = 20,
) -> ProductSuggestions:
    search = q.strip()
    if not 2 <= len(search) <= 80:
        raise invalid_submission()
    return ProductSuggestions(items=[
        ProductSuggestion(product_id=product.id, name=product.name, product_group_id=group.id,
                          product_group_name=group.name)
        for product, group in PrilavokCatalogRepository(session).suggest_products(search, limit)
    ])


@router.post(
    "/submissions", status_code=201, response_model=SubmissionResult,
    responses={200: {"model": SubmissionResult, "description": "Previously saved submission"}},
)
async def submit(
    request: Request, response: Response, seller: SellerScope, actor: PrilavokActor, session: Database,
) -> SubmissionResult:
    # The dependency authorized the seller. Return its connection to the pool during upload.
    await run_in_threadpool(session.rollback)
    parts = await read_multipart(request)
    deadline = monotonic() + PROCESSING_SECONDS
    try:
        with fail_after(deadline - monotonic()):
            created, result = await to_thread.run_sync(
                persist_submission, seller.seller_id, actor, parts, deadline, abandon_on_cancel=True,
            )
    except TimeoutError as exc:
        raise temporary_failure() from exc
    response.status_code = 201 if created else 200
    return result


@dataclass(frozen=True)
class Part:
    content_type: str
    data: bytes


def persist_submission(
    seller_id: int, actor: int, parts: dict[str, Part], deadline: float,
) -> tuple[bool, SubmissionResult]:
    manifest, items = validate_parts(parts)
    # A timed-out HTTP request can release its dependencies while the worker
    # finishes an in-flight call and rolls back or observes a completed commit.
    with SessionLocal() as session:
        result = PrilavokSubmissionService(session, private_photo_storage).save(
            seller_id, manifest.submission_id, actor, items, deadline,
        )
    return result.created, SubmissionResult(
        submission_id=manifest.submission_id,
        items=[SavedItem(draft_item_id=draft_item_id, offer_id=offer_id) for draft_item_id, offer_id in result.items],
    )


class SubmissionMultipart:
    """Keep the raw bytes and MIME of each part, including a manifest without filename."""

    def __init__(self, boundary: bytes):
        self.parts: dict[str, Part] = {}
        self.complete = False
        self.parser = MultipartParser(boundary, {
            "on_part_begin": self.part_begin,
            "on_part_data": self.part_data,
            "on_header_field": self.header_field,
            "on_header_value": self.header_value,
            "on_header_end": self.header_end,
            "on_headers_finished": self.headers_finished,
            "on_part_end": self.part_end,
            "on_end": self.end,
        })

    def part_begin(self) -> None:
        self.headers: dict[bytes, bytes] = {}
        self.header_name = bytearray()
        self.header_data = bytearray()
        self.data = bytearray()

    def header_field(self, data: bytes, start: int, end: int) -> None:
        self.header_name.extend(data[start:end])

    def header_value(self, data: bytes, start: int, end: int) -> None:
        self.header_data.extend(data[start:end])

    def header_end(self) -> None:
        name = bytes(self.header_name).lower()
        if name in self.headers:
            raise invalid_submission()
        self.headers[name] = bytes(self.header_data)
        self.header_name.clear()
        self.header_data.clear()

    def headers_finished(self) -> None:
        disposition, options = parse_options_header(self.headers.get(b"content-disposition"))
        name = options.get(b"name", b"")
        if disposition.lower() != b"form-data" or not re.fullmatch(rb"manifest|photo_([1-9]|[1-4][0-9]|50)", name):
            raise invalid_submission()
        self.name = name.decode("ascii")
        if self.name in self.parts:
            raise invalid_submission()
        content_type, _params = parse_options_header(self.headers.get(b"content-type"))
        self.content_type = content_type.decode("latin-1").lower()

    def part_data(self, data: bytes, start: int, end: int) -> None:
        if self.name == "manifest" and len(self.data) + end - start > MAX_MANIFEST_BYTES:
            raise PrilavokAccessError(413, "PAYLOAD_TOO_LARGE", "Манифест превышает допустимый размер 64 КиБ")
        self.data.extend(data[start:end])

    def part_end(self) -> None:
        self.parts[self.name] = Part(self.content_type, bytes(self.data))
        self.data.clear()

    def end(self) -> None:
        self.complete = True


def body_too_large() -> PrilavokAccessError:
    return PrilavokAccessError(413, "PAYLOAD_TOO_LARGE", "Тело запроса превышает допустимый размер 32 МиБ")


async def read_multipart(request: Request) -> dict[str, Part]:
    length = request.headers.get("content-length")
    if length is not None:
        try:
            declared_size = int(length)
        except ValueError as exc:
            raise invalid_submission() from exc
        if declared_size > MAX_BODY_BYTES:
            raise body_too_large()
    content_type, options = parse_options_header(request.headers.get("content-type"))
    if content_type.lower() != b"multipart/form-data":
        raise PrilavokAccessError(415, "UNSUPPORTED_CONTENT_TYPE", "Ожидается multipart/form-data")
    boundary = options.get(b"boundary", b"")
    if not 1 <= len(boundary) <= 70:
        raise invalid_submission()
    form = SubmissionMultipart(boundary)
    size = 0
    try:
        async for chunk in request.stream():
            size += len(chunk)
            if size > MAX_BODY_BYTES:
                raise body_too_large()
            if not form.complete:
                form.parser.write(chunk)
        form.parser.finalize()
    except (MultipartParseError, ClientDisconnect) as exc:
        raise invalid_submission() from exc
    if not form.complete or "manifest" not in form.parts:
        raise invalid_submission()
    return form.parts


def unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def item_error(draft_item_id: str, field: str, code: str) -> dict[str, str]:
    return {"draft_item_id": draft_item_id, "field": field, "code": code}


def manifest_errors(data, exc: ValidationError) -> list[dict[str, str]]:
    errors = []
    for error in exc.errors():
        location = error["loc"]
        if len(location) < 3 or location[0] != "items" or not isinstance(location[1], int):
            continue
        item = data["items"][location[1]]
        draft_id = item.get("draft_item_id") if isinstance(item, dict) else None
        if not isinstance(draft_id, str) or re.fullmatch(r"[A-Za-z0-9_-]{1,64}", draft_id) is None:
            continue
        code = {"missing": "REQUIRED", "required": "REQUIRED", "invalid_decimal": "INVALID_DECIMAL"}.get(
            error["type"], "INVALID_VALUE",
        )
        field = str(location[2]).encode("utf-8", errors="replace").decode("utf-8")
        errors.append(item_error(draft_id, field, code))
    return errors


def validate_parts(parts: dict[str, Part]) -> tuple[SubmissionManifest, list[SubmissionItem]]:
    manifest_part = parts["manifest"]
    if manifest_part.content_type != "application/json":
        raise PrilavokAccessError(415, "UNSUPPORTED_CONTENT_TYPE", "Ожидается манифест application/json")
    try:
        data = json.loads(manifest_part.data.decode("utf-8"), object_pairs_hook=unique_keys)
    except (ValueError, RecursionError) as exc:
        raise invalid_submission() from exc
    try:
        manifest = SubmissionManifest.model_validate(data)
    except ValidationError as exc:
        raise invalid_submission(manifest_errors(data, exc)) from exc

    draft_ids: set[str] = set()
    photo_fields: set[str] = set()
    errors = []
    for item in manifest.items:
        if item.draft_item_id in draft_ids:
            errors.append(item_error(item.draft_item_id, "draft_item_id", "DUPLICATE"))
        draft_ids.add(item.draft_item_id)
        if item.photo_field:
            if item.photo_field in photo_fields:
                errors.append(item_error(item.draft_item_id, "photo_field", "DUPLICATE"))
            elif item.photo_field not in parts:
                errors.append(item_error(item.draft_item_id, "photo_field", "REQUIRED"))
            photo_fields.add(item.photo_field)
    if errors or set(parts) != photo_fields | {"manifest"}:
        raise invalid_submission(errors)

    items = []
    for item in manifest.items:
        photo = validate_photo(item.draft_item_id, parts[item.photo_field]) if item.photo_field else None
        offer = PrilavokOfferInput(**item.model_dump(exclude={"photo_field"}))
        items.append(SubmissionItem(offer, photo))
    return manifest, items


def validate_photo(draft_item_id: str, part: Part) -> SubmissionPhoto:
    file = UploadFile(BytesIO(part.data), headers=Headers({"content-type": part.content_type}))
    try:
        data = read_validated_photo(file)
    except PhotoUploadError as exc:
        errors = [item_error(draft_item_id, "photo_field", exc.code)]
        if exc.status_code == 422:
            raise invalid_submission(errors) from exc
        raise PrilavokAccessError(exc.status_code, exc.code, exc.message, items=errors) from exc
    return SubmissionPhoto(data, part.content_type, sha256(data).hexdigest())
