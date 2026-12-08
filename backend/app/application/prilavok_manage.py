"""Transactional management of offers and their catalog history."""

import json
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from uuid import uuid4

from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy.orm import Session

from app.application.prilavok_access import PrilavokAccess, PrilavokAccessError, not_found
from app.application.prilavok_submission import SubmissionPhoto, check_budget, ensure_private_photos, temporary_failure
from app.infrastructure.prilavok_models import PrilavokCatalogOperation, PrilavokOffer
from app.infrastructure.repositories.prilavok_catalog_repository import PrilavokCatalogRepository, PrilavokOfferInput
from app.platform.photo_storage import PrilavokPhotoStorage


def validation(message: str) -> PrilavokAccessError:
    return PrilavokAccessError(422, "VALIDATION_ERROR", message)


def resolve_offer_currency(price: Decimal | None, requested: str | None, current: str | None) -> str | None:
    if price is None:
        return None
    if current is None and requested is None:
        raise validation("Укажите валюту для ранее неизвестной цены")
    if current is not None and requested is not None and current != requested:
        raise validation("Валюта должна совпадать с валютой позиции")
    return current or requested


def utc_now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def utc_iso(value: datetime) -> str:
    return value.replace(tzinfo=UTC).isoformat()


def offer_availability(offer: PrilavokOffer) -> str:
    return offer.availability_status or ("OUT_OF_STOCK" if offer.stock == 0 else "AVAILABLE")


def offer_gallery(offer: PrilavokOffer, created_at: datetime) -> list[dict]:
    if offer.gallery is not None:
        return offer.gallery
    if not offer.photo_key:
        return []
    return [{"photo_id": "legacy", "key": offer.photo_key, "created_at": utc_iso(created_at), "is_primary": True}]


def _fingerprint(document: dict) -> str:
    return sha256(json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def _event(event_type: str, old_value, new_value) -> dict:
    return {"event_type": event_type, "old_value": old_value, "new_value": new_value}


def _offer_values(offer: PrilavokOffer) -> dict:
    return {
        "name": offer.name, "price": str(offer.price) if offer.price is not None else None, "currency": offer.currency,
        "stock": str(offer.stock) if offer.stock is not None else None, "stock_unit": offer.stock_unit,
        "availability_status": offer_availability(offer), "unit": offer.unit, "variety": offer.variety,
        "category_label": offer.category_label,
    }


def _update_events(before: dict, after: dict) -> list[dict]:
    events = []
    properties = ("name", "unit", "variety", "category_label")
    changed = [field for field in properties if before[field] != after[field]]
    if changed:
        events.append(_event(
            "PRODUCT_UPDATED", {field: before[field] for field in changed}, {field: after[field] for field in changed},
        ))
    for field, event_type in (("price", "PRICE_CHANGED"), ("availability_status", "AVAILABILITY_CHANGED")):
        if before[field] != after[field]:
            events.append(_event(event_type, before[field], after[field]))
    stock_fields = ("stock", "stock_unit")
    old_stock = {field: before[field] for field in stock_fields}
    new_stock = {field: after[field] for field in stock_fields}
    if old_stock != new_stock:
        events.append(_event("STOCK_CHANGED", old_stock, new_stock))
    return events


def _photo_history(photos: list[dict]) -> dict:
    return {
        "photo_ids": [photo["photo_id"] for photo in photos],
        "primary_photo_id": next((photo["photo_id"] for photo in photos if photo["is_primary"]), None),
        "photo_count": len(photos),
    }


def _set_gallery(offer: PrilavokOffer, photos: list[dict]) -> None:
    offer.gallery = photos
    offer.photo_key = next((photo["key"] for photo in photos if photo["is_primary"]), None)


def _edit_gallery(photos: list[dict], changes: dict) -> list[dict]:
    by_id = {photo["photo_id"]: photo for photo in photos}
    if "order" in changes:
        order = changes["order"]
        if len(order) != len(by_id) or set(order) != set(by_id):
            raise validation("Укажите все ID фотографий без повторов")
        return [by_id[photo_id] for photo_id in order]
    if "primary" in changes:
        primary = changes["primary"]
        if primary not in by_id:
            raise not_found()
        return [dict(photo, is_primary=photo["photo_id"] == primary) for photo in photos]

    removed = changes["remove"]
    if removed not in by_id:
        raise not_found()
    remaining = [photo for photo in photos if photo["photo_id"] != removed]
    if remaining and by_id[removed]["is_primary"]:
        remaining[0] = dict(remaining[0], is_primary=True)
    return remaining


class PrilavokCatalogManagement:
    def __init__(self, session: Session, storage: Callable[[], PrilavokPhotoStorage]):
        self.session = session
        self.repo = PrilavokCatalogRepository(session)
        self.storage = storage

    def mutate(
        self, seller_id: int, actor: int, kind: str, key: str, changes: dict, *,
        offer_id: int | None = None, expected_version: int | None = None,
        photos: Sequence[SubmissionPhoto] = (), deadline: float | None = None,
    ) -> tuple[bool, int | None]:
        fingerprint = _fingerprint({
            "kind": kind, "offer_id": offer_id,
            "changes": {field: str(value) if isinstance(value, Decimal) else value for field, value in changes.items()},
            "photos": [{"sha256": photo.sha256, "content_type": photo.content_type} for photo in photos],
        })
        # Keep a version precondition separate from the operation identity. A committed
        # replay succeeds after the client reads a newer version during recovery.
        state = self.repo.catalog_state(seller_id, lock=True)
        access = PrilavokAccess(self.session)
        access.require_seller(actor, seller_id)
        if state is None:
            raise not_found()
        existing = self.repo.get_operation(seller_id, key)
        if existing is not None:
            access.require_seller(actor, seller_id, lock=True)
            if existing.fingerprint != fingerprint:
                raise PrilavokAccessError(409, "IDEMPOTENCY_CONFLICT", "Ключ уже используется другой операцией")
            return False, existing.offer_id

        offer = self.repo.lock_offer(seller_id, offer_id) if offer_id is not None else None
        if offer_id is not None and offer is None:
            raise not_found()
        if expected_version is not None and expected_version != (offer.version if offer else state.catalog_version):
            raise PrilavokAccessError(409, "VERSION_CONFLICT", "Данные каталога изменились. Обновите список")

        now = utc_now()
        stored_photos = []
        if photos:
            photo_count = 0
            if offer:
                photo_count = len(offer.gallery) if offer.gallery is not None else int(bool(offer.photo_key))
            if photo_count + len(photos) > 50:
                raise validation("В одной позиции может быть до 50 фотографий")
            asset_prefix = _fingerprint({"key": key, "fingerprint": fingerprint})
            stored_photos = self._store_photos(seller_id, photos, asset_prefix, now, photo_count == 0, deadline)

        # A revoke can commit while photos are in flight. Lock the current
        # authorization only here so upload I/O never delays revocation.
        access.require_seller(actor, seller_id, lock=True)
        if kind == "status":
            events = (
                [_event("CATALOG_STATUS_CHANGED", state.catalog_status, changes["status"])]
                if state.catalog_status != changes["status"] else []
            )
            state.catalog_status = changes["status"]
        elif kind == "create":
            offer = self._create_offer(seller_id, actor, changes, stored_photos, fingerprint)
            events = [_event("PRODUCT_CREATED", None, _offer_values(offer))]
        else:
            events = self._change_offer(offer, kind, changes, stored_photos, now)
            offer.version += 1
            offer.edited_at = now
        state.catalog_version += 1
        self._record(seller_id, actor, key, fingerprint, offer, events, now)
        if deadline is not None:
            check_budget(deadline)
        result = offer.offer_id if offer else None
        self.session.commit()
        return True, result

    def set_compatible_price(
        self, seller_id: int, actor: int, offer_id: int, price: Decimal | None, currency: str | None,
    ) -> str | None:
        state = self.repo.catalog_state(seller_id, lock=True)
        offer = self.repo.lock_offer(seller_id, offer_id)
        if offer is None or state is None:
            raise not_found()
        PrilavokAccess(self.session).require_seller(actor, seller_id, lock=True)
        resolved = resolve_offer_currency(price, currency, offer.currency)
        if (offer.price, offer.currency) != (price, resolved):
            now = utc_now()
            old_price = str(offer.price) if offer.price is not None else None
            new_price = str(price) if price is not None else None
            offer.price = price
            offer.currency = resolved
            offer.version += 1
            offer.edited_at = now
            state.catalog_version += 1
            key = f"#price:{uuid4()}"
            self._record(
                seller_id, actor, key, _fingerprint({"key": key}), offer,
                [_event("PRICE_CHANGED", old_price, new_price)], now,
            )
        self.session.commit()
        return resolved

    def _record(
        self, seller_id: int, actor: int, key: str, fingerprint: str, offer: PrilavokOffer | None,
        events: list[dict], now: datetime,
    ) -> None:
        self.session.add(PrilavokCatalogOperation(
            seller_id=seller_id, offer_id=offer.offer_id if offer else None, idempotency_key=key,
            fingerprint=fingerprint, actor_id=actor, recorded_at=now,
            product_name_snapshot=offer.name if offer else None, events=events,
        ))

    def _create_offer(
        self, seller_id: int, actor: int, changes: dict, photos: list[dict], fingerprint: str,
    ) -> PrilavokOffer:
        with self.repo.short_lock_wait():
            submission = self.repo.reserve_submission(
                seller_id=seller_id, submission_id=str(uuid4()), telegram_user_id=actor, fingerprint=fingerprint,
            )
            offer_fields = {key: changes[key] for key in ("name", "price", "currency", "stock",
                                                          "unit", "variety", "category_label")}
            offer, = self.repo.save_offers(submission, [PrilavokOfferInput(draft_item_id="managed", **offer_fields)])
        offer.availability_status = changes["availability_status"]
        offer.stock_unit = changes["stock_unit"]
        if photos:
            _set_gallery(offer, photos)
        return offer

    def _change_offer(
        self, offer: PrilavokOffer, kind: str, changes: dict, photos: list[dict], now: datetime,
    ) -> list[dict]:
        before = _offer_values(offer)
        if kind == "delete":
            offer.archived_at = now
            return [_event("PRODUCT_DELETED", before, None)]
        if kind == "edit":
            if "price" in changes:
                offer.currency = resolve_offer_currency(changes["price"], changes.get("currency"), offer.currency)
            for field, value in changes.items():
                if field != "currency":
                    setattr(offer, field, value)
            return _update_events(before, _offer_values(offer))

        gallery = offer_gallery(offer, self.repo.offer_created_at(offer))
        next_gallery = gallery + photos if kind == "add_photos" else _edit_gallery(gallery, changes)
        _set_gallery(offer, next_gallery)
        return [_event("PRODUCT_UPDATED", _photo_history(gallery), _photo_history(next_gallery))] if gallery != next_gallery else []

    def _store_photos(
        self, seller_id: int, photos: Sequence[SubmissionPhoto], asset_prefix: str,
        now: datetime, first_primary: bool, deadline: float | None,
    ) -> list[dict]:
        expiry = deadline if deadline is not None else float("inf")
        try:
            storage = self.storage()
            keyed_photos = [
                (storage.key(seller_id, f"manage-{asset_prefix}", f"photo_{index}", photo.content_type), photo)
                for index, photo in enumerate(photos, start=1)
            ]
            ensure_private_photos(storage, keyed_photos, expiry, reserve=2)
        except (BotoCoreError, ClientError, ValueError) as exc:
            raise temporary_failure() from exc
        return [
            {
                "photo_id": _fingerprint({"batch": asset_prefix, "index": index}),
                "key": key, "created_at": utc_iso(now), "is_primary": first_primary and index == 1,
            }
            for index, (key, _) in enumerate(keyed_photos, start=1)
        ]
