from time import monotonic

from anyio import fail_after, to_thread
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, Request, Response
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from app.api.v1 import prilavok_catalog as catalog_api
from app.api.v1.prilavok_access import Cursor, PageLimit, PrilavokActor, PrilavokRoute, RouteId
from app.api.v1.prilavok_catalog import Database, SellerScope
from app.api.v1.prilavok_manage_schemas import (
    CatalogHistory,
    CatalogHistoryEvent,
    EditOffer,
    EditPhotos,
    ManagedCatalog,
    ManagedOffer,
    OfferCreate,
    OfferMutationResult,
    OfferPhoto,
    SetCatalogStatus,
    StatusMutationResult,
    VersionedMutation,
)
from app.application.prilavok_access import not_found
from app.application.prilavok_manage import (
    PrilavokCatalogManagement,
    offer_availability,
    offer_gallery,
    utc_iso,
    validation,
)
from app.application.prilavok_submission import temporary_failure
from app.core.config import settings
from app.infrastructure.database import SessionLocal
from app.infrastructure.repositories.prilavok_catalog_repository import PrilavokCatalogRepository

router = APIRouter(prefix="/api/v1/prilavok/sellers/{seller_id}/manage", tags=["prilavok"], route_class=PrilavokRoute)


@router.get("", response_model=ManagedCatalog)
def get_catalog(
    seller: SellerScope, session: Database, response: Response, limit: PageLimit = 50, after_id: Cursor | None = None,
) -> ManagedCatalog:
    repo = PrilavokCatalogRepository(session)
    state = repo.catalog_state(seller.seller_id)
    if state is None:
        raise not_found()
    rows = repo.list_managed_offers(seller.seller_id, after_id=after_id, limit=limit + 1)
    items = []
    try:
        storage = catalog_api.private_photo_storage() if any(offer.photo_key for offer, _ in rows[:limit]) else None
        for offer, created_at in rows[:limit]:
            photos = [
                OfferPhoto(
                    photo_id=photo["photo_id"], url=storage.signed_url(photo["key"]), sort_order=index,
                    is_primary=photo["is_primary"], created_at=photo["created_at"],
                )
                for index, photo in enumerate(offer_gallery(offer, created_at))
            ]
            primary_url = next((photo.url for photo in photos if photo.is_primary), None)
            item = catalog_api.offer_item(offer, primary_url)
            items.append(ManagedOffer(
                **item.model_dump(), version=offer.version, stock_unit=offer.stock_unit,
                availability_status=offer_availability(offer), photos=photos,
                created_at=utc_iso(created_at), updated_at=utc_iso(offer.edited_at or created_at),
            ))
    except (BotoCoreError, ClientError, ValueError) as exc:
        raise temporary_failure() from exc
    response.headers["Cache-Control"] = "private, no-store"
    return ManagedCatalog(
        seller_id=seller.seller_id, name=seller.name, market_name=seller.market_name,
        currency=settings.prilavok_market_currencies.get(seller.market_id),
        status=state.catalog_status, version=state.catalog_version, items=items,
        next_after=items[-1].offer_id if len(rows) > limit else None,
    )


@router.get("/history", response_model=CatalogHistory)
def get_history(
    seller: SellerScope, session: Database, response: Response, offer_id: Cursor | None = None,
) -> CatalogHistory:
    records = PrilavokCatalogRepository(session).list_operations(seller.seller_id, offer_id)
    items = []
    for record in records:
        for index, event in enumerate(reversed(record.events)):
            items.append(CatalogHistoryEvent(
                event_id=f"{record.id}:{len(record.events) - index}", idempotency_key=record.idempotency_key,
                offer_id=record.offer_id, timestamp=utc_iso(record.recorded_at), actor_id=record.actor_id,
                product_name_snapshot=record.product_name_snapshot, **event,
            ))
        if len(items) >= 100:
            break
    response.headers["Cache-Control"] = "private, no-store"
    return CatalogHistory(items=items[:100])


def mutate_json(
    seller_id: int, actor: int, session: Database, kind: str, body: VersionedMutation,
    offer_id: int | None = None,
) -> None:
    # SellerScope used this session for read-only preflight. Start the new
    # snapshot after taking the catalog lock so a concurrent commit is visible.
    session.rollback()
    changes = body.model_dump(exclude={"idempotency_key", "expected_version"}, exclude_unset=True)
    PrilavokCatalogManagement(session, catalog_api.private_photo_storage).mutate(
        seller_id, actor, kind, body.idempotency_key, changes, offer_id=offer_id, expected_version=body.expected_version,
    )


@router.patch("/status", response_model=StatusMutationResult)
def patch_status(body: SetCatalogStatus, seller: SellerScope, actor: PrilavokActor, session: Database):
    mutate_json(seller.seller_id, actor, session, "status", body)
    return StatusMutationResult()


@router.patch("/offers/{offer_id}", response_model=OfferMutationResult)
def patch_offer(offer_id: RouteId, body: EditOffer, seller: SellerScope, actor: PrilavokActor, session: Database):
    mutate_json(seller.seller_id, actor, session, "edit", body, offer_id)
    return OfferMutationResult(offer_id=offer_id)


@router.delete("/offers/{offer_id}", response_model=OfferMutationResult)
def delete_offer(
    offer_id: RouteId, body: VersionedMutation, seller: SellerScope, actor: PrilavokActor, session: Database,
):
    mutate_json(seller.seller_id, actor, session, "delete", body, offer_id)
    return OfferMutationResult(offer_id=offer_id)


@router.patch("/offers/{offer_id}/photos", response_model=OfferMutationResult)
def patch_photos(offer_id: RouteId, body: EditPhotos, seller: SellerScope, actor: PrilavokActor, session: Database):
    mutate_json(seller.seller_id, actor, session, "edit_photos", body, offer_id)
    return OfferMutationResult(offer_id=offer_id)


def mutate_multipart(
    seller_id: int, actor: int, parts: dict[str, catalog_api.Part], deadline: float, offer_id: int | None,
) -> tuple[bool, int]:
    data = catalog_api.read_manifest(parts["manifest"])
    photo_names = [f"photo_{index}" for index in range(1, len(parts))]
    if set(parts) != set(photo_names) | {"manifest"} or (offer_id is not None and not photo_names):
        raise validation("Передайте фотографии по порядку, начиная с photo_1")
    try:
        if offer_id is None:
            manifest = OfferCreate.model_validate(data)
            changes = manifest.model_dump(exclude={"idempotency_key"})
            expected_version = None
        else:
            manifest = VersionedMutation.model_validate(data)
            changes = {}
            expected_version = manifest.expected_version
    except ValidationError as exc:
        raise validation("Проверьте поля манифеста") from exc
    photos = [catalog_api.validate_photo(name, parts[name]) for name in photo_names]
    with SessionLocal() as session:
        created, result = PrilavokCatalogManagement(session, catalog_api.private_photo_storage).mutate(
            seller_id, actor, "create" if offer_id is None else "add_photos", manifest.idempotency_key,
            changes, offer_id=offer_id, expected_version=expected_version, photos=photos, deadline=deadline,
        )
    return created, result


async def receive_photos(
    request: Request, session: Database, seller_id: int, actor: int, offer_id: int | None = None,
) -> tuple[bool, int]:
    # The streaming body must not occupy a DB connection or hold a lock.
    await run_in_threadpool(session.rollback)
    parts = await catalog_api.read_multipart(request)
    deadline = monotonic() + catalog_api.PROCESSING_SECONDS
    try:
        with fail_after(deadline - monotonic()):
            return await to_thread.run_sync(
                mutate_multipart, seller_id, actor, parts, deadline, offer_id, abandon_on_cancel=True,
            )
    except TimeoutError as exc:
        raise temporary_failure() from exc


@router.post(
    "/offers", status_code=201, response_model=OfferMutationResult,
    responses={200: {"model": OfferMutationResult, "description": "Previously created offer"}},
)
async def create_offer(request: Request, response: Response, seller: SellerScope, actor: PrilavokActor, session: Database):
    created, offer_id = await receive_photos(request, session, seller.seller_id, actor)
    response.status_code = 201 if created else 200
    return OfferMutationResult(offer_id=offer_id)


@router.post("/offers/{offer_id}/photos", response_model=OfferMutationResult)
async def add_photos(offer_id: RouteId, request: Request, seller: SellerScope, actor: PrilavokActor, session: Database):
    await receive_photos(request, session, seller.seller_id, actor, offer_id)
    return OfferMutationResult(offer_id=offer_id)
